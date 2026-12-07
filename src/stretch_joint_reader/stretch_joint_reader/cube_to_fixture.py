#!/usr/bin/env python3
"""Pick the cube up wherever it is and put it on the fixture, aimed by the fixture's ArUco tag.

Usage (Stretch driver running, run-stop released; regular terminal):
    python3 cube_to_fixture.py
    python3 cube_to_fixture.py --rotate 90    # turn the cube 90 deg (seen from above) first
    python3 cube_to_fixture.py --place-offset 0.012   # tag-position bias along base x (m)

Sequence (only lift, arm, wrist, gripper move; never the base):
  1. PICK: search along the arm for the cube, approach, grip it from above, lift 10 cm.
  2. RETRACT the arm.
  3. FIND THE TAG: step the arm back out, looking straight down for the fixture's tag
     (ArUco 4x4, ID 957; see fixture_tag.py). The held cube hides the middle of the
     view, so the tag shows up beside it.
  3b. ROTATE (--rotate DEG): wrist-roll the held cube DEG degrees, counter-clockwise seen
     from above (a multiple of 90 keeps it square to the fixture).
  4. PLACE: turn the cube so its faces line up with the tag's edges, aim the cube (not
     the grasp point) at the tag's center, lower it onto the tag, release, back off.
     The tag's height is the floor: the gripper is never sent below it.
"""
import math
import sys
import time

import numpy as np
import rclpy

import fixture_tag
import held_cube
import position_cache
from cube_map import HALF_M
from cube_tumble import CubeTumble, parse_args


class CubeToFixture(CubeTumble):
    def measure_held(self, tries=3):
        """Where the held cube's bottom really is relative to the gripper, from the wrist
        camera's depth of its top face (it can hang tilted or off-center in the fingers).
        Sets self.held_off (bottom xy - grasp center xy, m) and self.held_dz (lowest corner
        z - grasp center z). Falls back to TF (zero offset) if the face isn't measurable."""
        log = self.get_logger()
        T = self.held_cube()
        G = self.tf('link_grasp_center')[:3, 3]
        self.held_off = T[:2, 3] - G[:2]                      # TF fallback
        self.held_dz = (T[2, 3] - HALF_M) - G[2]
        axes = [T[:2, i] for i in range(3) if abs(T[2, i]) < 0.7][:2]
        for _ in range(tries):
            shot = self.fresh_wrist_shot()
            if shot.get('depth') is None or shot.get('depth_info') is None:
                continue
            dm = shot['depth']
            depth = np.frombuffer(dm.data, np.uint16).reshape(dm.height, dm.width)
            Kd = np.array(shot['depth_info'].k).reshape(3, 3)
            m = held_cube.measure(depth, Kd, shot['T'], T[:3, 3] + [0, 0, HALF_M], axes)
            if 'error' in m:
                log.warn(f'held cube not measured: {m["error"]}')
                continue
            off = m['bottom'][:2] - G[:2]
            if m['tilt_deg'] > 25 or np.linalg.norm(off) > 0.04:
                log.warn(f'held cube measurement implausible (tilt {m["tilt_deg"]:.0f} deg, '
                         f'offset {np.linalg.norm(off) * 1000:.0f} mm); using TF')
                continue
            self.held_off = off
            # height from the grip geometry + measured tilt (the depth image's absolute
            # height of the face read ~1 cm high at this range; its shape/tilt is fine)
            nrm = m['normal']
            below = (2 * HALF_M - self.args.grasp_depth) * nrm[2]
            self.held_dz = -(below + HALF_M * (abs(nrm[0]) + abs(nrm[1])) / max(nrm[2], 0.5))
            tf_off = (T[:2, 3] - G[:2]) * 1000
            log.info(f'held cube: tilted {m["tilt_deg"]:.1f} deg; its bottom is '
                     f'({off[0] * 1000:+.0f}, {off[1] * 1000:+.0f}) mm from the gripper '
                     f'(TF assumed ({tf_off[0]:+.0f}, {tf_off[1]:+.0f}) mm); lowest corner '
                     f'{-self.held_dz * 1000:.0f} mm below the grasp point; {m["n"]} points')
            return m
        log.warn('held cube not measured; assuming it hangs straight (TF)')
        return None

    def held_off_after(self, turn):
        """held_off after the wrist rolls by `turn` (rad, CCW from above): the roll turns
        about the grasp center, so the offset turns with it."""
        c_, s_ = math.cos(turn), math.sin(turn)
        return np.array([[c_, -s_], [s_, c_]]) @ self.held_off

    def servo_on_table_tag(self, c, off, tol=0.003, tries=4):
        """At the hover over the fixture (cube in hand, fixture tag hidden), use the table
        tag (ID 75, beside the fixture, never moves) as the reference: fixture = table tag
        + the vector tag_calib.py measured from this same hover view. Correct along the arm
        (extension) and across it (drive base) until the cube's measured bottom is within
        `tol` of it, re-measuring the table tag after every move. Returns the target."""
        a, log = self.args, self.get_logger()
        vec = position_cache.get('table_to_fixture') if a.use_cache else None
        if vec is None:
            log.info('no table-tag calibration (run tag_calib.py); aiming from the fixture tag')
            return c
        vec = np.asarray(vec, float)
        for _ in range(tries):
            q = fixture_tag.find_fixture(self, timeout=2.5, shots=3,
                                         tag_id=fixture_tag.TABLE_TAG_ID)
            if q is None:
                log.warn('table tag 75 not visible from the hover; aiming from the fixture tag')
                return c
            fix = q[0][:2] + vec
            G = self.tf('link_grasp_center')[:3, 3]
            err = fix - (G[:2] + off)
            d = self.arm_geometry()[2]
            n = np.array([-d[1], d[0]])
            along, across = float(err @ d), float(err @ n)
            log.info(f'table tag: cube bottom is {along * 1000:+.0f} mm along / '
                     f'{across * 1000:+.0f} mm across the arm from the fixture center')
            c = np.r_[fix, c[2]]
            if np.hypot(along, across) < tol:
                break
            if abs(along) >= tol:
                self.move_arm({'wrist_extension': self.joint('wrist_extension') + along})
            if abs(across) >= tol:
                self.shift_base(across / n[0] if abs(n[0]) > 0.5 else across,
                                'center the cube on the fixture (table tag)')
            self.settle(0.4)
        return c

    def debias(self, c):
        """Place-view tag reading + the bias measured by tag_calib.py (straight-down minus
        place-view reading, base_link x/y). Zero if never calibrated or --no-cache."""
        bias = position_cache.get('tag_bias') if self.args.use_cache else None
        if bias is None:
            return np.asarray(c, float)
        if not getattr(self, '_bias_logged', False):
            self.get_logger().info(f'applying tag bias ({bias[0] * 1000:+.1f}, '
                                   f'{bias[1] * 1000:+.1f}) mm from tag_calib.py')
            self._bias_logged = True
        return np.asarray(c, float) + [bias[0], bias[1], 0.0]

    def center_base_on_tag(self, turn_total=0.0, tol=0.003, tries=4):
        """Drive the base forward/back until the gripper (grasp center) is lined up with
        the tag across the arm's line. The cube is gripped at its middle (top-middle
        stickers), so the gripper's line is the cube's line; the wrist roll turns about
        that same point, so the turn does not shift it. Closed loop on the live wrist
        camera: the tag is re-measured after every base move (before the roll, while it
        is still in view); odometry is only used if the tag drops out of view."""
        log = self.get_logger()
        for _ in range(tries):
            G = self.tf('link_grasp_center')[:2, 3] + self.held_off_after(turn_total)
            dx = float(self.tag_c[0] + self.args.place_offset - G[0])
            if abs(dx) < tol:
                log.info(f'cube bottom {dx * 1000:+.0f} mm from the tag across the arm; ok')
                return
            if not self.shift_base(dx, 'drive to the tag'):
                return
            again = fixture_tag.find_fixture(self, timeout=2.5)
            if again is None:
                log.warn('tag lost after the base move; using odometry for this step')
                self.tag_c = self.tag_c - [dx, 0.0, 0.0]
            else:
                self.tag_c = self.debias(again[0])
                self.table_z = float(again[0][2])

    def square_to_tag(self, tag_yaw, turn=0.0, tol_deg=1.5, tries=2, apply=True):
        """Turn the held cube by `turn` (rad, counter-clockwise seen from above) and make its
        faces run along the tag's edges, in one wrist roll.

        The yaw error is measured BEFORE turning, while the tag is still in the wrist view
        (the camera turns with the roll): the tag and the fingers (the cube sits flat between
        the finger pads; the fingertip marker refines the finger direction) in one image,
        so the wrist roll's zero error cancels. Falls back to the TF estimate of the held
        cube when the tag is not in view."""
        log = self.get_logger()
        for k in range(tries):
            m = fixture_tag.cube_vs_tag_yaw(self)
            if m is None:
                if k > 0:
                    return
                log.warn('tag not in the wrist view for the yaw check; aligning from TF')
                R = self.held_cube()[:3, :3]
                i = int(np.argmax(np.abs(R[2, :])))
                j = (i + 1) % 3
                d = (tag_yaw - math.atan2(R[1, j], R[0, j]) + math.pi / 4) % (math.pi / 2) \
                    - math.pi / 4
            else:
                d = m['delta']
                corr = m['marker_corr']
                note = (f'fingertip marker {m["markers"]}, finger correction '
                        f'{math.degrees(corr):+.1f} deg' if corr is not None else
                        f'fingertip marker not used: {fixture_tag.last_marker_note}')
                log.info(f'yaw check: cube {math.degrees(d):+.1f} deg off the tag ({note})')
                if abs(d) < math.radians(tol_deg) and not turn:
                    if k == 0:
                        self.turn_total = 0.0
                        self.center_base_on_tag(0.0)
                    return 0.0
            total = d + turn
            self.turn_total = total
            roll = self.joint('joint_wrist_roll') + self.roll_sense() * total
            roll = next((x for x in (roll, roll - 2 * math.pi, roll + 2 * math.pi)
                         if -3.135 <= x <= 3.135), None)
            if roll is None:
                raise RuntimeError(f'no wrist roll left to turn the cube '
                                   f'{math.degrees(total):+.0f} deg')
            if k == 0:
                self.center_base_on_tag(total)     # before the roll: tag still in view
            if not apply:
                return total
            if turn:
                log.info(f'rotating the cube {math.degrees(turn):+.0f} deg '
                         f'(+{math.degrees(d):+.1f} deg yaw correction) in one roll')
            self.move_arm({'joint_wrist_roll': roll})
            self.settle(0.4)
            if m is None or turn:          # after a turn the tag is usually out of view
                return

    def show_and_classify(self, samples, axes, points, T_grip_cube, roll_g, out_dir):
        a, log = self.args, self.get_logger()
        self.T_gc = T_grip_cube
        self.move_arm({'joint_lift': a.show_lift})

        # 3. find the tag: where it was last time first, else step outward until in view
        self.ui.step('show', 'looking for the fixture tag')
        pose = None
        cached = position_cache.get('tag_ext') if a.use_cache else None
        scan = [float(e) for e in np.arange(0.05, 0.501, 0.07)]
        if cached is not None:
            scan = [float(cached)] + [e for e in scan if abs(e - cached) > 0.03]
            log.info(f'looking first where the tag was last time (arm extension {cached:.2f} m)')
        for ext in scan:
            self.move_arm({'wrist_extension': ext})
            self.settle(0.5)
            pose = fixture_tag.find_fixture(self, timeout=2.5)
            if pose is not None:
                position_cache.update(tag_ext=ext, tag_xyz=pose[0])
                break
            log.info(f'fixture tag not in view at extension {ext:.2f} m')
        if pose is None:
            # A deep fixture hides its tag from the angled views; the one straight-down view
            # is blocked by the held cube. If the cube came out of the fixture (picked near
            # where the tag was last seen), the pick spot IS the seat: use it.
            pick = np.asarray(self.T_bc0[:3, 3], float)            # cube center at the pick
            last = position_cache.get('tag_xyz')
            near = last is not None and np.linalg.norm(pick[:2] - np.asarray(last[:2])) < 0.05
            if not near:
                raise RuntimeError('fixture tag not found anywhere along the arm')
            log.warn('fixture tag hidden while holding the cube; placing back where it was '
                     'picked (it came out of the fixture)')
            c = np.r_[pick[:2], pick[2] - HALF_M]
            tag_yaw = math.atan2(self.T_bc0[1, 0], self.T_bc0[0, 0])
            side = 0.0
            self.move_arm({'wrist_extension': float(self.grasp_pose['wrist_extension'])})
            self.settle(0.5)
        else:
            c, tag_yaw, side = pose
            c = self.debias(c)
        self.table_z = float(c[2])
        log.info(f'fixture tag at ({c[0]:+.3f}, {c[1]:+.3f}, {c[2]:+.3f}) m, '
                 f'yaw {math.degrees(tag_yaw):+.1f} deg, side {side * 1000:.0f} mm')

        # 4. place: faces along the tag edges, cube center over the tag center
        if a.rotate:
            self.ui.step('place', f'rotating the cube {a.rotate:+.0f} deg')
        self.tag_c = np.asarray(c, float)
        self.turn_total = 0.0
        self.measure_held()                       # how the cube really hangs in the fingers
        roll0 = self.joint('joint_wrist_roll')
        total = self.square_to_tag(tag_yaw, turn=math.radians(a.rotate), apply=False)
        if total is None:                         # TF fallback already rolled
            total = 0.0
            roll0 = self.joint('joint_wrist_roll')
        self.turn_total = total
        c = self.tag_c + [a.place_offset, 0.0, 0.0]
        self.ui.step('place', 'placing the cube on the fixture tag')
        # hover with the wrist roll as in tag_calib (so the table tag is in the same view),
        # aiming where the cube's bottom WILL be after the roll
        off = self.held_off_after(total)
        seat_top = np.r_[c[:2] - off, self.table_z + 2 * HALF_M]
        self.execute(self.plan(seat_top, a.clearance), 'over the fixture tag')
        self.settle(0.4)
        c = self.servo_on_table_tag(c, off)
        # now turn the cube in place (the roll turns about the grasp center)
        if abs(total) > math.radians(0.5):
            roll = roll0 + self.roll_sense() * total
            roll = next((x for x in (roll, roll - 2 * math.pi, roll + 2 * math.pi)
                         if -3.135 <= x <= 3.135), None)
            if roll is None:
                raise RuntimeError('no wrist roll left for the turn')
            log.info(f'turning the cube {math.degrees(total):+.1f} deg over the fixture')
            self.move_arm({'joint_wrist_roll': roll})
            self.settle(0.5)
        G = self.tf('link_grasp_center')[:3, 3]
        err_xy = 1000 * np.linalg.norm(G[:2] + off - c[:2])
        if err_xy > 25:
            log.warn(f'cube is {err_xy:.0f} mm off the tag center')
        # lower until the cube's lowest corner is drop_gap above the tag
        self.move_arm({'joint_lift': self.joint('joint_lift')
                       + (self.table_z + a.drop_gap - (G[2] + self.held_dz))})
        self.settle(0.5)
        G = self.tf('link_grasp_center')[:3, 3]
        err_xy = 1000 * np.linalg.norm(G[:2] + off - c[:2])
        self.move_arm({'joint_gripper_finger_left': a.open})
        self.settle(0.8)
        self.move_arm({'joint_lift': self.joint('joint_lift') + a.clearance})
        log.info(f'cube placed on the fixture tag ({err_xy:.0f} mm from its center)')
        self.ui.step('done', f'cube on the fixture ({err_xy:.0f} mm from the tag center)')
        self.placed = True


def main():
    own = {'--rotate': 0.0, '--place-offset': 0.0}
    for k in own:
        if k in sys.argv:
            i = sys.argv.index(k)
            own[k] = float(sys.argv[i + 1])
            del sys.argv[i:i + 2]
    args = parse_args()
    args.rotate = own['--rotate']
    # Optional bias added to the tag position (m, base_link x). Default 0: a +10 mm offset
    # was tried on 2026-12-05 and overshot by about as much as it was meant to fix.
    args.place_offset = own['--place-offset']
    node = CubeToFixture(args)
    try:
        node.run()
    except KeyboardInterrupt:
        pass
    finally:
        node.stop_camera()
        if node.ui is not None:
            node.ui.close()
        if rclpy.ok():
            rclpy.shutdown()
        if hasattr(node, 'new_thread'):
            node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

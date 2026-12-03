#!/usr/bin/env python3
"""Map the cube by tumbling it on the table and reading every face from above (wrist camera).

Usage (Stretch driver running, run-stop released, cube on its fixture):
    python3 cube_tumble.py                   # map all six faces, put the cube back

Why: the wrist camera reads a top face reliably from straight above; the head camera
does not. So instead of showing faces to the head, the cube is tipped over on the table
so each face in turn ends up on top.

Sequence (only lift, arm, wrist, gripper move; never the base):
  1. Pick the cube from the fixture (cube_map.py's approach). Its top face is read.
  2. TIP: the wrist pitches from straight down to level - the cube rolls 90 deg about
     the axis through the fingertips - the arm retracts by the swing (the gripper is
     long) so the cube is back over the fixture, it is lowered onto the fixture and
     released. The gripper is never sent below the fixture's top.
  3. READ: raise, point the wrist down, find the cube with the wrist camera (a detection
     not where the cube was set down is rejected), read the new top face, regrip it with
     the fingers flat on two faces.
  4. Tips 1-4 cycle one ring of faces and bring the cube back to its starting
     orientation. Then the wrist rolls it 90 deg (still held) and tips 5-8 read the other
     ring and bring it back again.
  5. Classify all six faces (all seen by the same camera, so the colors are consistent)
     and check that they form a valid cube; then roll the cube back to its starting
     orientation and put it in the fixture.

The cube's orientation is tracked the whole time: while held it turns with the gripper
(TF); when set down it is snapped flat and its yaw refined by the wrist camera. So each
top-face read is known to belong to a specific face, the right way round.
Results (images, state) go to ~/ament_ws/cube_dataset/map_<time>/, live view on
http://localhost:8765.
"""
import math
import os
import sys
import time

import cv2
import numpy as np
import rclpy

import fixture_tag
from cube_approach import LIMITS, WRIST
from cube_map import (FACE_ORDER, HALF_M, OPPOSITE_COLOR, PALETTE, CubeMap, count_problems,
                      cube_is_valid, facelet_string, parse_args as map_args)


# ---------- orientation bookkeeping (pure functions) ----------
def rot_axis(axis, ang):
    return cv2.Rodrigues(np.asarray(axis, float) * ang)[0]


def snap_upright(R):
    """Nearest rotation with one cube axis exactly vertical (cube resting flat)."""
    k = int(np.argmax(np.abs(R[2, :])))
    j = (k + 1) % 3
    i = (k + 2) % 3
    out = np.zeros((3, 3))
    out[:, k] = [0, 0, np.sign(R[2, k])]
    v = R[:, j].copy()
    v[2] = 0
    out[:, j] = v / np.linalg.norm(v)
    out[:, i] = np.cross(out[:, k], out[:, j])
    return out


def refine_yaw(R, det_yaw):
    """Turn R about vertical so its horizontal cube axes match a detected grid row
    direction (known only modulo 90 deg; R supplies which 90-degree step)."""
    k = int(np.argmax(np.abs(R[2, :])))
    j = (k + 1) % 3
    az = math.atan2(R[1, j], R[0, j])
    d = (det_yaw - az + math.pi / 4) % (math.pi / 2) - math.pi / 4
    return rot_axis([0, 0, 1], d) @ R


def face_up(R, axes):
    """Letter of the (original-frame) face whose normal now points up."""
    return max(axes, key=lambda f: (R @ axes[f][0])[2])


def classify_all(samples):
    """Label all six faces from one camera's samples (BGR) by color name.

    Same naming as cube_map.classify_five (white by saturation, blue/green by hue,
    red/orange/yellow by clustering this camera's warm hues), then face letters from the
    six centers, which must be three opposite pairs (white-yellow, blue-green,
    red-orange). Faces never read are '?'.
    """
    hsv = {f: [None if s is None else
               cv2.cvtColor(np.uint8([[np.clip(s, 0, 255)]]), cv2.COLOR_BGR2HSV)[0, 0].astype(float)
               for s in samples[f]] for f in FACE_ORDER}
    names = {f: [None] * 9 for f in FACE_ORDER}
    warm = []
    for f in FACE_ORDER:
        for i, x in enumerate(hsv[f]):
            if x is None:
                continue
            h, sat, val = x
            if sat < 60 and val > 90:
                names[f][i] = 'white'
            elif 38 <= h < 88:
                names[f][i] = 'green'
            elif 88 <= h < 140:
                names[f][i] = 'blue'
            else:
                warm.append((f, i, h if h < 140 else h - 180))
    hs = np.array([h for _, _, h in warm])
    if len(warm) >= 12 and len(set(np.round(hs))) >= 3:
        c = np.percentile(hs, [15, 50, 85])
        for _ in range(20):
            lab = np.argmin(np.abs(hs[:, None] - c[None]), axis=1)
            c = np.array([hs[lab == k].mean() if np.any(lab == k) else c[k] for k in range(3)])
        order = np.argsort(c)
        lab = np.argmin(np.abs(hs[:, None] - c[None]), axis=1)
        name_of = {order[0]: 'red', order[1]: 'orange', order[2]: 'yellow'}
        for (f, i, _), k in zip(warm, lab):
            names[f][i] = name_of[k]
    else:
        for f, i, h in warm:
            names[f][i] = 'red' if h < 7 else ('orange' if h < 20 else 'yellow')
    centers = {f: names[f][4] for f in FACE_ORDER if names[f][4] is not None}
    for a_, b_ in (('U', 'D'), ('F', 'B'), ('R', 'L')):
        if a_ in centers and b_ in centers and OPPOSITE_COLOR[centers[a_]] != centers[b_]:
            return None, f'centers {a_}={centers[a_]} and {b_}={centers[b_]} are not opposite colors'
        if a_ in centers and b_ not in centers:
            centers[b_] = OPPOSITE_COLOR[centers[a_]]
        if b_ in centers and a_ not in centers:
            centers[a_] = OPPOSITE_COLOR[centers[b_]]
    if len(set(centers.values())) != 6:
        return None, f'center colors are not six distinct colors: {centers}'
    to_face = {c: f for f, c in centers.items()}
    labels = {f: [('?' if n is None else to_face[n]) for n in names[f]] for f in FACE_ORDER}
    for f in FACE_ORDER:
        labels[f][4] = f
    return labels, 'all faces read by the wrist camera'


# ---------- node ----------
def parse_args():
    p_args = sys.argv[1:]
    extra = {'--spot-back': 0.20, '--drop-gap': 0.006}
    for k in list(extra):
        if k in p_args:
            i = p_args.index(k)
            extra[k] = float(p_args[i + 1])
            del p_args[i:i + 2]
    sys.argv = [sys.argv[0]] + p_args
    a = map_args()
    a.spot_back, a.drop_gap = extra['--spot-back'], extra['--drop-gap']
    return a


class CubeTumble(CubeMap):
    # ---------- small helpers ----------
    def held_cube(self):
        """Cube pose in base_link while held (center origin), from the gripper TF."""
        return self.tf('link_grasp_center') @ self.T_gc

    def measure_table_z(self, xy, shot, z_guess):
        """Table height at a base_link xy point, from the wrist depth image of `shot`."""
        dmsg, dinfo = shot.get('depth'), shot.get('depth_info')
        if dmsg is None or dinfo is None:
            return None
        depth = np.frombuffer(dmsg.data, np.uint16).reshape(dmsg.height, dmsg.width)
        K, Kd, T = shot['K'], np.array(dinfo.k).reshape(3, 3), shot['T']
        Tinv = np.linalg.inv(T)
        z = z_guess
        for _ in range(3):
            p = Tinv @ [xy[0], xy[1], z, 1.0]
            if p[2] <= 0.05:
                return None
            u, v = K[0, 0] * p[0] / p[2] + K[0, 2], K[1, 1] * p[1] / p[2] + K[1, 2]
            du = Kd[0, 2] + (u - K[0, 2]) * Kd[0, 0] / K[0, 0]
            dv = Kd[1, 2] + (v - K[1, 2]) * Kd[1, 1] / K[1, 1]
            if not (5 <= du < depth.shape[1] - 5 and 5 <= dv < depth.shape[0] - 5):
                return None
            patch = depth[int(dv) - 4:int(dv) + 5, int(du) - 4:int(du) + 5]
            patch = patch[patch > 0]
            if not patch.size:
                return None
            zc = float(np.median(patch)) / 1000.0
            q = T @ [(u - K[0, 2]) * zc / K[0, 0], (v - K[1, 2]) * zc / K[1, 1], zc, 1.0]
            z = q[2]
        return z

    def lift_to_grasp_center_z(self, z):
        """Like CubeTwist's, but never below the table (+5 mm) once the table is known."""
        floor = getattr(self, 'table_z', None)
        if floor is not None and z < floor + 0.005:
            raise RuntimeError(f'refusing to move the gripper to z {z:.3f} m, below the table '
                               f'({floor:.3f} m)')
        super().lift_to_grasp_center_z(z)

    def fresh_wrist_shot(self, timeout=15.0):
        """One new wrist-camera frame (color + depth) with its camera pose."""
        self.start_camera(WRIST)
        with self.lock:
            seq = self.seq
        msgs, _ = self.next_frame(seq, timeout=timeout)
        if msgs is None:
            raise RuntimeError('no wrist camera frames')
        info = msgs['info']
        return dict(frame=self.to_bgr(msgs['color']), K=np.array(info.k).reshape(3, 3),
                    T=self.tf(info.header.frame_id), depth=msgs.get('depth'),
                    depth_info=msgs.get('depth_info'))

    def measure_table_height(self, shot, top_z):
        """Height of the flat table around the fixture, from the wrist depth image.

        Every depth pixel is turned into a base_link height; pixels well below the
        fixture's top (so not the cube or the fixture) are histogrammed and the most
        common height is the table. Returns (z, number of table pixels) or (None, 0).
        """
        dmsg, dinfo = shot.get('depth'), shot.get('depth_info')
        if dmsg is None or dinfo is None:
            return None, 0
        depth = np.frombuffer(dmsg.data, np.uint16).reshape(dmsg.height, dmsg.width)
        Kd = np.array(dinfo.k).reshape(3, 3)
        v, u = np.nonzero(depth[::2, ::2])
        u, v = u * 2, v * 2
        zc = depth[v, u].astype(float) / 1000.0
        ok = (zc > 0.08) & (zc < 1.5)
        u, v, zc = u[ok], v[ok], zc[ok]
        pts = np.stack([(u - Kd[0, 2]) * zc / Kd[0, 0], (v - Kd[1, 2]) * zc / Kd[1, 1], zc,
                        np.ones_like(zc)])
        z = (shot['T'] @ pts)[2]                 # depth and color frames coincide (D405)
        z = z[(z < top_z - 2 * HALF_M - 0.008) & (z > top_z - 0.45)]
        if len(z) < 300:
            return None, len(z)
        hist, edges = np.histogram(z, bins=np.arange(z.min(), z.max() + 0.004, 0.004))
        k = int(np.argmax(hist))
        near = z[(z >= edges[k] - 0.006) & (z <= edges[k + 1] + 0.006)]
        return float(np.median(near)), int(len(near))

    def locate_fixture(self, expected_xy):
        """Fixture seat from its ArUco tag (cube held, so the fixture is empty):
        (seat xy, top surface z) or None."""
        log = self.get_logger()
        pose = fixture_tag.look_for_fixture(self, expected_xy, log)
        if pose is None:
            log.warn('fixture tag not found; keeping the previous fixture position')
            return None
        c, yaw, side = pose
        log.info(f'fixture tag at ({c[0]:+.3f}, {c[1]:+.3f}, {c[2]:+.3f}) m, '
                 f'side {side * 1000:.0f} mm')
        return c[:2].copy(), float(c[2])

    def put_down(self, spot_xy, table_z):
        """Lower the held cube onto the table over spot_xy (arm only), release, back off.
        Returns the cube's resting pose (center origin, flat)."""
        a = self.args
        d = self.arm_geometry()[2]                         # extension direction (xy)
        T = self.held_cube()
        delta = float((np.asarray(spot_xy) - T[:2, 3]) @ d)
        ext = self.joint('wrist_extension') + delta
        if not LIMITS['wrist_extension'][0] <= ext <= LIMITS['wrist_extension'][1]:
            raise RuntimeError(f'drop spot needs arm extension {ext:.2f} m (out of range)')
        self.move_arm({'wrist_extension': ext})            # retract by the swing
        self.settle(0.4)
        T = self.held_cube()
        R = snap_upright(T[:3, :3])
        bottom = T[2, 3] - HALF_M
        self.move_arm({'joint_lift': self.joint('joint_lift') + (table_z + a.drop_gap - bottom)})
        self.settle(0.5)
        T = self.held_cube()
        rest = np.eye(4)
        rest[:3, :3] = R
        rest[:3, 3] = [T[0, 3], T[1, 3], table_z + HALF_M]
        self.move_arm({'joint_gripper_finger_left': a.open})
        self.settle(0.8)
        return rest

    def read_and_regrip(self, rest, axes, points, samples, label):
        """From above: find the cube, read its top face, regrip it. Returns its pose."""
        a, log = self.args, self.get_logger()
        self.move_arm({'joint_lift': a.show_lift})        # clear before pointing down
        self.move_arm({'joint_wrist_pitch': -1.57, 'joint_wrist_yaw': 0.0})
        self.settle(0.4)
        top = rest[:3, 3] + [0, 0, HALF_M]
        self.execute(self.plan(top, a.clearance), f'{label}: over the cube')
        self.settle(0.4)
        cube = self.find_cube(WRIST, stop=False, timeout=15.0)
        if cube is None:
            raise RuntimeError(f'{label}: lost the cube on the table')
        expect = rest[:3, 3] + [0, 0, HALF_M]
        off_xy = float(np.linalg.norm(cube[:2] - expect[:2]))
        off_z = float(cube[2] - expect[2])
        if off_xy > 0.05 or abs(off_z) > 0.02:
            raise RuntimeError(f'{label}: detection is {off_xy * 100:.0f} cm / {off_z * 100:+.0f} '
                               f'cm from where the cube was put down; not grasping it')
        rest = rest.copy()
        rest[:3, :3] = refine_yaw(rest[:3, :3], self.cube_yaw)
        rest[:3, 3] = cube - [0, 0, HALF_M]
        f_up = face_up(rest[:3, :3], axes)
        shot = self.last_shot
        got, view = self.sample_view(shot['frame'], shot['K'], shot['T'], rest, axes,
                                     {f_up: points[f_up]}, ())
        for key, (smp, w) in got.items():
            if key not in samples or w > samples[key][1]:
                samples[key] = (smp, w)
        n = sum(1 for k in got if k[0] == f_up)
        log.info(f'{label}: face {f_up} is on top, read {n}/9 stickers')
        self.update_ui(view, f'{label}: read face {f_up} from above')
        cv2.imwrite(os.path.join(self.out_dir, f'{label.replace(" ", "_")}_{f_up}.png'), view)
        # regrip: fingers flat on two faces, grip the upper part
        self.cube = cube
        self.execute(self.plan(cube, a.clearance), f'{label}: regrip')
        self.settle(0.3)
        roll, _ = self.aligned_roll(0.0)
        self.move_arm({'joint_wrist_roll': roll, 'joint_gripper_finger_left': a.open})
        self.settle(0.3)
        self.lift_to_grasp_center_z(cube[2] - a.grasp_depth)
        self.move_arm({'joint_gripper_finger_left': a.close})
        self.settle(1.0)
        self.T_gc = np.linalg.inv(self.tf('link_grasp_center')) @ rest
        self.move_arm({'joint_lift': self.joint('joint_lift') + 0.10})
        return rest

    def tip(self, yaw):
        """Held cube, wrist down: yaw, then pitch to level - the cube rolls 90 deg."""
        self.move_arm({'joint_wrist_yaw': yaw})
        self.settle(0.3)
        self.move_arm({'joint_wrist_pitch': 0.0})
        self.settle(0.5)

    # ---------- procedure ----------
    def show_and_classify(self, samples, axes, points, T_grip_cube, roll_g, out_dir):
        a, log = self.args, self.get_logger()
        self.out_dir = out_dir
        self.T_gc = T_grip_cube
        R0 = self.T_bc0[:3, :3].copy()
        shot0 = self.last_shot                            # approach image, has depth
        top0 = self.T_bc0[:3, 3] + [0, 0, HALF_M]

        # Every tip puts the cube back on the fixture: the arm can always reach it from
        # above (a spot beside it could not be regripped without the base). The seat is
        # the fixture's ArUco tag (the cube sits centered on it), read now while the
        # fixture is empty; the cube's starting pose is the fallback.
        spot, table_z = top0[:2].copy(), top0[2] - 2 * HALF_M
        found = self.locate_fixture(top0[:2])
        if found is not None:
            spot, table_z = found
        self.table_z = table_z                            # floor for every move below
        log.info(f'setting the cube back on the fixture after every tip '
                 f'(seat ({spot[0]:+.3f}, {spot[1]:+.3f}), top at {table_z:.3f} m)')
        self.tip(0.0)

        # tips 1-4 (one ring), roll 90, tips 5-8 (the other ring)
        for k in range(1, 9):
            if k > 1:
                found = self.locate_fixture(spot)         # fixture empty again: re-aim
                if found is not None:
                    spot, table_z = found
                    self.table_z = table_z
                self.tip(0.0)                             # cube swings outward; put_down retracts
            rest = self.put_down(spot, table_z)
            label = f'tip {k}'
            self.ui.step('show', f'{label}: reading the new top face')
            rest = self.read_and_regrip(rest, axes, points, samples, label)
            if k == 4:                                    # turn to the other ring
                r = self.joint('joint_wrist_roll')
                r2 = r + math.pi / 2 if r + math.pi / 2 <= 3.135 else r - math.pi / 2
                self.move_arm({'joint_wrist_roll': r2})
                self.settle(0.5)

        # classify all six faces
        self.ui.step('classify', 'matching colors to faces')
        per_face = {f: [samples.get((f, i), (None, 0))[0] for i in range(9)] for f in FACE_ORDER}
        labels, note = classify_all(per_face)
        if labels is not None:
            state = facelet_string(labels)
            valid = '?' not in state and cube_is_valid(labels)
            note = f'{note}; {"valid cube" if valid else "NOT a valid cube - check the reads"}'
            log.info(f'facelets (URFDLB): {state}')
            log.info(note)
            for f in FACE_ORDER:
                g = labels[f]
                log.info(f'{f}: {"".join(g[0:3])} {"".join(g[3:6])} {"".join(g[6:9])}')
            problems = count_problems(state.replace('?', ''))
            self.ui.set(facelets=state, note=note, counts={f: state.count(f) for f in FACE_ORDER})
            with open(os.path.join(out_dir, 'state.txt'), 'w') as fh:
                fh.write(state + '\n')
        else:
            log.error(f'could not classify: {note}')
            self.ui.set(note=f'mapping incomplete: {note}')
        final = self.update_ui(None, 'mapped' if labels else 'mapping incomplete', labels=labels)
        cv2.imwrite(os.path.join(out_dir, 'net.png'), final)

        # turn the held cube back to its starting orientation for the fixture
        R_now = self.held_cube()[:3, :3]
        if face_up(R_now, axes) != 'U':
            log.warn(f'face {face_up(R_now, axes)} is up instead of U; placing as is')
        dpsi = math.atan2(R0[1, 0], R0[0, 0]) - math.atan2(R_now[1, 0], R_now[0, 0])
        dpsi = (dpsi + math.pi) % (2 * math.pi) - math.pi
        target = self.joint('joint_wrist_roll') + self.roll_sense() * dpsi
        for cand in (target, target - 2 * math.pi, target + 2 * math.pi):
            if -3.135 <= cand <= 3.135:
                target = cand
                break
        self.move_arm({'joint_lift': a.show_lift})       # clear of everything before moving over
        self.move_arm({'joint_wrist_roll': float(np.clip(target, -3.135, 3.135))})
        self.settle(0.4)
        found = self.locate_fixture(spot)
        if found is not None:
            spot, table_z = found
            self.table_z = table_z
        self.ui.step('place', 'placing the cube on the fixture tag')
        # aim the held cube (not the grasp point) at the tag's center
        T = self.held_cube()
        off = T[:2, 3] - self.tf('link_grasp_center')[:2, 3]
        seat_top = np.r_[spot - off, table_z + 2 * HALF_M]
        self.execute(self.plan(seat_top, a.clearance), 'over the fixture tag')
        self.settle(0.4)
        T = self.held_cube()
        self.move_arm({'joint_lift': self.joint('joint_lift')
                       + (table_z + a.drop_gap - (T[2, 3] - HALF_M))})
        self.settle(0.5)
        err = 1000 * np.linalg.norm(self.held_cube()[:2, 3] - spot)   # before letting go
        self.move_arm({'joint_gripper_finger_left': a.open})
        self.settle(0.8)
        self.move_arm({'joint_lift': self.joint('joint_lift') + a.clearance})
        log.info(f'cube placed on the fixture tag (aim error {err:.0f} mm)')
        self.placed = True                                # done here; skip the joint replay
        log.info(f'images and state saved in {out_dir}')


def main():
    args = parse_args()
    node = CubeTumble(args)
    try:
        node.run()
        node.stop_camera()
        if node.ui is not None:
            print(f'\n  Run finished. Results stay on {node.ui.url} - press Ctrl+C to exit.\n',
                  flush=True)
            while True:
                time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        node.stop_camera()
        cv2.destroyAllWindows()
        if node.ui is not None:
            node.ui.close()
        if rclpy.ok():
            rclpy.shutdown()
        if hasattr(node, 'new_thread'):
            node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

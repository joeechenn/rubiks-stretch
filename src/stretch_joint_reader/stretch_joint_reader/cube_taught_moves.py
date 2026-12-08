#!/usr/bin/env python3
"""Cube moves built from the hand-taught TIP section (pose_teach.py, section 'tip').

Usage (driver running, run-stop released, cube in the fixture):
    python3 cube_taught_moves.py --moves "F" --dry-run     # print the plan, nothing moves
    python3 cube_taught_moves.py --moves "F R' U2"
    python3 cube_taught_moves.py --moves "F" --state <54> --start-colors "white,blue"
    python3 cube_taught_moves.py --moves "F" --find-clearance 0.04   # re-find even closer
    python3 cube_taught_moves.py --nudge front 5     # move fixture placements 5 mm toward the
                                                     # robot's front (also: back / out / in)
    python3 cube_taught_moves.py --place-offset 0,0  # set / reset the saved offset (mm)

Placing into the fixture: the held cube is aimed at the fixture plus the saved offset;
pointing down the wrist yaw barely moves it sideways, so a sideways error over 4 mm is
taken out with a small base move (forward/back, capped, measured by odometry).

The 'tip' section was taught by hand: its first step 'start' holds the cube above the
fixture, gripper down, at a fixed wrist roll (camera on top); its later steps pitch the
wrist up and bring the cube down to just above the table. Every move that needs a tip
reuses it:

  1. GRAB    find the cube in the fixture (wrist camera) and grip it at the taught roll
             minus the spin, so that rolling to the taught 'start' pose IS the spin:
                 B: no spin   F: 180 deg   R: +90 deg   L: -90 deg
  2. TIP     replay the taught 'tip' steps ('start' = the spin, then the pitch-up and
             descent to just above the table).
  3. RELEASE open, lift clear, point the wrist down.
  4. BACK    re-find the cube on the table with the wrist camera held close (grasp center
             --find-clearance, 4.5 cm, above it; depth if the colours fail, e.g. a white
             face on the white table), pick it up, carry it into the fixture (no tip).
  5. TWIST   grip the top layer, push the cube --twist-press (10 mm) down so the fixture
             holds both lower layers (closing the fingers can lift it a little), turn it,
             lift back to the grip height, then open (clear of the fixture walls).
Placing into the fixture goes straight to its known position (no tag search, no
head-camera check).
U is only the TWIST. D is two plain tips (B, then B again) before the TWIST.

Positions are named from the robot (U top, F facing the robot, B facing out along the arm,
R / L across); the cube's orientation is tracked and the remaining moves are relabeled
after each one, so every move is one of these fixed programs. Taught poses assume the
fixture has not moved since teaching.
"""
import math
import os
import sys
import time

import cv2
import numpy as np
import rclpy

import pose_teach
import position_cache
from cube_approach import LIMITS, WRIST, CubeApproach
from cube_map import HALF_M, cube_pose, face_axes, load_head_correction, pick_front
from cube_move_programs import (CubeMovePrograms, ideal_tip, position_of, spin_rot)
from cube_moves import apply_moves, move_name, parse_args as moves_args
from cube_tumble import face_up, snap_upright

# position -> the spin before each tip (one entry per tip). D = two plain tips: the first
# rolls the bottom face out to B, the second rolls it up.
SPINS = {'U': (), 'B': (0,), 'F': (2,), 'R': (1,), 'L': (-1,), 'D': (0, 0)}
SECTION = 'tip'


def plan_taught(moves, R, axes, d_out, R_tip):
    """[((face, q), position)] with relabeling."""
    out = []
    for f, q in moves:
        pos = position_of(f, R, axes, d_out)
        for sp in SPINS[pos]:
            R = R_tip @ spin_rot(sp) @ R
        out.append(((f, q), pos))
    return out, R


def text(pos, q):
    parts = []
    for sp in SPINS[pos]:
        parts.append(f'GRAB (roll {"taught" if not sp else f"taught {-sp * 90:+d} deg"}), '
                     f'TIP (taught{", spins " + format(sp * 90, "+d") if sp else ""}), '
                     f'RELEASE, BACK to fixture')
    return ', '.join(parts + [f'TWIST {q * 90:+d}'])


def cube_from_points(P, table_z, expect_xy, radius=0.06):
    """Cube top center (base xyz) and yaw from depth points P (N, 3, base frame): the
    points standing 4.5-7 cm above the table within `radius` of the expected spot are the
    cube's top face. Returns (xyz, yaw) or None. Colour-blind: works for a white face."""
    P = np.asarray(P, float)
    near = np.linalg.norm(P[:, :2] - np.asarray(expect_xy)[None], axis=1) < radius
    h = P[:, 2] - table_z
    top = P[near & (h > 0.045) & (h < 0.075)]
    if len(top) < 150:
        return None
    c = top[:, :2].mean(axis=0)
    rect = cv2.minAreaRect((top[:, :2] * 1000).astype(np.float32))   # mm
    side = max(rect[1])
    if not 40 < side < 80:                        # not cube-sized
        return None
    yaw = math.radians(rect[2]) % (math.pi / 2)
    if yaw > math.pi / 4:
        yaw -= math.pi / 2
    return np.array([c[0], c[1], float(np.median(top[:, 2]))]), yaw


def place_offset():
    """Saved hand-tuned placement offset for the fixture, metres: (out along the arm,
    toward the robot's front). Set with --place-offset or --nudge."""
    v = position_cache.get('place_offset_mm', [0.0, 0.0])
    return float(v[0]) / 1000.0, float(v[1]) / 1000.0


class CubeTaughtMoves(CubeMovePrograms):
    def base_x(self):
        """Odometry x (m) of the base, along its forward axis, or None."""
        if not hasattr(self, '_odom'):
            from nav_msgs.msg import Odometry
            self._odom = None
            self.create_subscription(Odometry, '/odom',
                                     lambda m: setattr(self, '_odom', m), 10)
            end = time.time() + 2.0
            while self._odom is None and time.time() < end:
                time.sleep(0.05)
        return None if self._odom is None else float(self._odom.pose.pose.position.x)

    def move_base(self, dx, why):
        """Base forward by dx (capped, see shift_base); returns the distance it really moved
        (odometry). World-fixed points kept in base_link (the fixture) are shifted to match."""
        x0 = self.base_x()
        cmd = self.shift_base(dx, why)
        if not cmd:
            return 0.0
        x1 = self.base_x()
        moved = (x1 - x0) if (x0 is not None and x1 is not None) else cmd
        self.fixture_xy = self.fixture_xy - np.array([moved, 0.0])
        if getattr(self, 'seat_tag_id', None) is None:
            self.spot = self.fixture_xy.copy()
        return moved

    def center_over_cube(self, label):
        """Pointing down, the wrist can't move the gripper sideways: line it up over the cube
        with the base (as the first approach does) so the fingers grip it centred. Otherwise
        they slide the cube sideways while closing and the held-cube estimate is ~2 cm off."""
        a = self.args
        cube = np.asarray(self.cube, float)
        for _ in range(3):
            G = self.tf('link_grasp_center')[:3, 3]
            err = cube[:2] - G[:2]
            if abs(err[0]) < 0.0045:
                break
            moved = self.move_base(float(err[0]), 'center the gripper over the cube')
            if not moved:
                break
            cube = cube - [moved, 0.0, 0.0]
            self.rest[:3, 3] = self.rest[:3, 3] - [moved, 0.0, 0.0]
            self.execute(self.plan(cube, a.clearance), f'{label}: center over the cube')
            time.sleep(0.3)
            again = self.recheck_cube(cube)
            if again is not None:
                cube = np.asarray(again, float)
                self.rest[:3, 3] = cube - [0, 0, HALF_M]
            self.cube = cube
        G = self.tf('link_grasp_center')[:3, 3]
        self.get_logger().info(f'{label}: gripper vs cube across the arm '
                               f'{(cube[0] - G[0]) * 1000:+.0f} mm')

    def aim_held(self, spot_xy, label):
        """Aim the held cube at spot_xy plus the saved offset (fixture only). Pointing down,
        the wrist yaw can barely move the cube sideways, so a sideways error is taken out
        with a small base move (forward/back = across the arm), measured by odometry."""
        spot = np.asarray(spot_xy, float)
        fixture = np.linalg.norm(spot - self.fixture_xy) < 0.002   # not a head-check re-aim
        G, P, d, s = self.arm_geometry()
        fwd = np.array([1.0, 0.0])                       # base forward, in base_link
        if fixture:
            o_along, o_fwd = place_offset()
            spot = spot + o_along * d + o_fwd * fwd
        along, across = super().aim_held(spot, label)
        down = self.joint('joint_wrist_pitch') < -1.2
        n = np.array([-d[1], d[0]])
        if not (fixture and down and getattr(self.args, 'use_base', True)) \
                or abs(across) < 4.0 or abs(n @ fwd) < 0.5:
            return along, across
        for _ in range(2):                               # base moves undershoot: re-measure
            want = -(across / 1000.0) / float(n @ fwd)
            moved = self.move_base(want, 'line the cube up with the fixture')
            spot = spot - moved * fwd
            along, across = super().aim_held(spot, f'{label} (base {moved * 1000:+.0f} mm)')
            if abs(across) < 4.0:
                break
        return along, across

    def refresh_fixture(self):
        """Holding the cube, the base class searches for the fixture tag by pulling the arm
        in and out 12 cm. That tag is hidden in the box and never found, so the taught moves
        go straight to the known fixture position (where the cube was picked at the start,
        kept up to date with every base move)."""
        if getattr(self, 'seat_tag_id', None) is None and hasattr(self, 'fixture_xy'):
            self.spot, self.table_z = self.fixture_xy.copy(), self.fixture_z
            return
        super().refresh_fixture()

    def find_cube(self, cam, stop=True, timeout=None):
        """Colour detector first, then depth near where the cube should be (an all-white
        face on the white table is invisible to the colour detector, and the detector
        sometimes misses a mixed face it saw a second before)."""
        expect = getattr(self, 'depth_expect', None)
        if expect is None and getattr(self, 'rest', None) is not None and hasattr(self, 'axes'):
            expect = self.rest[:3, 3] + [0, 0, HALF_M]           # its top, wherever it rests
        if expect is None or cam is not WRIST:
            return super().find_cube(cam, stop=stop, timeout=timeout)
        got = super().find_cube(cam, stop=False, timeout=min(timeout or 6.0, 6.0))
        if got is not None:
            return got
        for _ in range(3):
            shot = self.fresh_wrist_shot()
            out = self.cube_by_depth(shot, expect)
            if out is not None:
                xyz, yaw = out
                self.cube_yaw = yaw
                self.get_logger().info(f'wrist depth: cube at ({xyz[0]:+.3f}, {xyz[1]:+.3f}, '
                                       f'{xyz[2]:+.3f}) m, yaw {math.degrees(yaw):+.1f} deg '
                                       f'(colour detector saw nothing)')
                return xyz
        return None

    def cube_by_depth(self, shot, expect):
        d, info = shot['depth'], shot['depth_info']
        if d is None or info is None or d.encoding not in ('16UC1', 'mono16'):
            return None
        z = np.frombuffer(d.data, np.uint16).reshape(d.height, d.width)[::2, ::2] / 1000.0
        Kd = np.array(info.k).reshape(3, 3)
        v, u = np.nonzero((z > 0.07) & (z < 0.6))
        zz = z[v, u]
        x = (u * 2 - Kd[0, 2]) * zz / Kd[0, 0]
        y = (v * 2 - Kd[1, 2]) * zz / Kd[1, 1]
        P = (shot['T'] @ np.c_[x, y, zz, np.ones_like(zz)].T).T[:, :3]
        return cube_from_points(P, self.table_z, expect[:2])

    def replay(self, steps, label):
        """Move through taught steps (pose_teach order rules), refusing on run-stop."""
        prev = {j: v for j, v in zip(self.joint_state.name, self.joint_state.position)}
        for s in steps:
            for g in pose_teach.order_step(prev, s['joints']):
                self.get_logger().info(f'{label}: taught step "{s["name"]}"')
                self.move_arm(g)
            prev = {**prev, **s['joints']}

    def taught_roll(self):
        return float(self.tip_steps[0]['joints']['joint_wrist_roll'])

    def grab_for(self, spin_q, label):
        """Grip at the taught roll minus the spin (the 'start' step then spins it)."""
        lo, hi = LIMITS['joint_wrist_roll']
        r_tip, s = self.taught_roll(), self.roll_sense()
        qs = (-2, 2) if abs(spin_q) == 2 else (spin_q,)   # 180: the other way first (user pref)
        for q in qs:
            r = r_tip - s * q * math.pi / 2
            shift = float(np.clip(r, lo, hi)) - r              # roll stops just short of pi
            if abs(shift) <= 0.06:
                self.grip_at(r + shift, label)
                return
        raise RuntimeError(f'{label}: no wrist roll for a {spin_q * 90:+d} deg spin')

    def taught_tip(self, label):
        """Replay the taught tip, set the cube on the table, release, clear. Returns the
        cube's resting pose."""
        a, log = self.args, self.get_logger()
        self.replay(self.tip_steps[:1], label)                 # 'start': the spin
        self.check_camera_ready(label)
        predicted = face_up(self.tip_rotation() @ self.held_cube()[:3, :3], self.axes)
        self.replay(self.tip_steps[1:], label)                 # pitch up, down to the table
        self.check_camera_up(label)
        T = self.held_cube()
        rest = np.eye(4)
        rest[:3, :3] = snap_upright(T[:3, :3])
        rest[:3, 3] = [T[0, 3], T[1, 3], T[2, 3]]
        self.move_arm({'joint_gripper_finger_left': a.open})
        self.settle(0.8)
        self.holding = False
        # the gripper is level just above the table: pointing it down here would swing the
        # fingertips ~31 cm lower, into the table. Go all the way up first.
        self.move_arm({'joint_lift': a.show_lift})
        if self.tf('link_grasp_center')[2, 3] - 0.33 < rest[2, 3] - HALF_M + 0.02:
            raise RuntimeError(f'{label}: not enough height to point the wrist down here')
        self.move_arm({'joint_wrist_pitch': -1.57, 'joint_wrist_yaw': 0.0})
        got = face_up(rest[:3, :3], self.axes)
        if got != predicted:
            log.warn(f'{label}: expected {predicted} on top after the tip, got {got}')
        return rest

    def check_camera_ready(self, label):
        """At the taught 'start' the fingers must lie along the pitch axis (else a finger
        ends up under the cube) - true when the roll matches the taught one."""
        d = abs(self.joint('joint_wrist_roll') - self.taught_roll())
        if d > 0.1:
            raise RuntimeError(f'{label}: wrist roll is {d:.2f} rad off the taught start')

    def back_to_fixture(self, rest, label):
        """Find the cube on the table, pick it up, carry it into the fixture."""
        self.rest = rest
        self.spot = rest[:2, 3].copy()
        self.table_z = float(rest[2, 3] - HALF_M)
        self.depth_expect = rest[:3, 3].copy()                 # depth fallback near here
        clearance = self.args.clearance
        self.args.clearance = self.args.find_clearance         # camera closer for the re-find
        try:
            self.look(label, reseat=False)                     # re-find it on the table
            self.center_over_cube(label)                       # base: grip it centred
        finally:
            self.depth_expect = None
            self.args.clearance = clearance
        self.pick(label)
        self.seat('fixture')
        self.place_held(label)

    def run_taught(self, pos, q, label):
        self.get_logger().info(f'{label}: program {pos}: {text(pos, q)}')
        for sp in SPINS[pos]:
            self.grab_for(sp, label)
            rest = self.taught_tip(label)
            self.back_to_fixture(rest, label)
        self.seat('fixture')
        self.twist(q, label)

    def run(self):
        a = self.args
        if not a.moves:
            raise SystemExit('give the moves, e.g. --moves "F R\' U2"')
        self.tip_steps = pose_teach.load().get(SECTION, [])
        if len(self.tip_steps) < 2 or self.tip_steps[0]['name'] != 'start':
            raise SystemExit(f'teach the "{SECTION}" section first (start, then the tip steps)')
        CubeApproach.run(self)                                 # find the cube, 8 cm above it
        log = self.get_logger()
        if getattr(self, 'cube', None) is None:
            log.error('no cube pose from the approach; stopping')
            return
        self.T_bc0 = cube_pose(self.cube, self.cube_yaw)
        self.axes = face_axes(pick_front(self.T_bc0))
        self.rest = self.T_bc0.copy()
        self.fixture_xy = self.cube[:2].copy()
        self.fixture_z = float(self.cube[2] - 2 * HALF_M)
        self.tag_yaw = float(self.cube_yaw)
        self.head_corr, _ = load_head_correction()
        self.out_dir = os.path.expanduser(
            time.strftime('~/ament_ws/cube_dataset/taught_%Y%m%d_%H%M%S'))
        self.holding = False
        self.layout = 'taught'
        self.seat('fixture')
        d_out = self.arm_geometry()[2]
        steps, _ = plan_taught(a.moves, self.rest[:3, :3], self.axes, d_out, ideal_tip(d_out))
        log.info(f'moves: {" ".join(move_name(f, q) for f, q in a.moves)} '
                 f'(taught tip: {len(self.tip_steps)} steps, roll {self.taught_roll():+.3f})')
        for k, ((f, q), pos) in enumerate(steps, 1):
            log.info(f'  {k:2d}. {move_name(f, q):3s} -> {pos}: {text(pos, q)}')
        if a.state:
            log.info(f'state after (predicted): {apply_moves(a.state, a.moves)}')
        if a.dry_run:
            log.info('[dry-run] nothing moved')
            return
        state = a.state
        try:
            # the approach has just found and centred on the cube: no second look
            for k, ((f, q), pos) in enumerate(steps, 1):
                label = f'move {k}/{len(steps)} {move_name(f, q)}'
                log.info(f'--- {label} (program {pos}) ---')
                now = position_of(f, self.rest[:3, :3], self.axes, d_out)
                if now != pos:
                    log.warn(f'{label}: {f} is at {now}, not {pos}; using program {now}')
                    pos = now
                self.run_taught(pos, q, label)
                if state:
                    state = apply_moves(state, [(f, q)])
                    log.info(f'{label}: state {state}')
                if a.start_colors and state:
                    self.validate(state, label, f)
            log.info('done. Now ' + self.describe(self.rest[:3, :3]))
        except Exception:
            if self.holding and getattr(getattr(self, 'mode', None), 'data', '') != 'runstopped':
                self.safe_abort()
            raise
        self.move_arm({'joint_lift': a.show_lift})


def main():
    if '--place-offset' in sys.argv or '--nudge' in sys.argv:
        cur = position_cache.get('place_offset_mm', [0.0, 0.0])
        if '--place-offset' in sys.argv:
            i = sys.argv.index('--place-offset')
            cur = [float(x) for x in sys.argv[i + 1].split(',')]
        else:
            i = sys.argv.index('--nudge')
            way, mm = sys.argv[i + 1], float(sys.argv[i + 2])
            k, sgn = {'out': (0, 1), 'in': (0, -1), 'front': (1, 1), 'back': (1, -1)}[way]
            cur[k] += sgn * mm
        position_cache.update(place_offset_mm=cur)
        print(f'fixture placement offset now {cur[0]:+.1f} mm out along the arm, '
              f'{cur[1]:+.1f} mm toward the robot\'s front')
        return 0
    own = {'--find-clearance': 0.045, '--twist-press': 0.010}
    for k in own:
        if k in sys.argv:
            i = sys.argv.index(k)
            own[k] = float(sys.argv[i + 1])
            del sys.argv[i:i + 2]
    args = moves_args()
    args.find_clearance = own['--find-clearance']  # grasp center above the cube when re-finding
    args.twist_press = own['--twist-press']        # push the gripped cube down before a twist
    args.head_check = False                         # no head-camera check when placing
    for k in ('check_layout', 'calib_head', 'grab_only'):
        setattr(args, k, False)
    node = CubeTaughtMoves(args)
    try:
        node.run()
    except KeyboardInterrupt:
        pass
    except RuntimeError as e:
        node.get_logger().error(f'stopped: {e}')
    finally:
        node.stop_camera()
        if rclpy.ok():
            rclpy.shutdown()
        if hasattr(node, 'new_thread'):
            node.new_thread.join()
    return 0


if __name__ == '__main__':
    sys.exit(main())

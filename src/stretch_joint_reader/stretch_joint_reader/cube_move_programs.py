#!/usr/bin/env python3
"""Pre-planned cube moves: one fixed program per face position, tipping between the
fixture and the table station (tag 957).

Usage (driver running, run-stop released, cube in the fixture, tag 957 on the table):
    python3 cube_move_programs.py --moves "R U R' U'" --dry-run      # print the programs
    python3 cube_move_programs.py --moves "F" --state <54> --start-colors "white,blue"
    python3 cube_move_programs.py --list                             # the 24 programs
    python3 cube_move_programs.py --check-layout     # find both tags, report the layout, stop
    python3 cube_move_programs.py --calib-head       # calibrate the fixture's side tag (once)
    python3 cube_move_programs.py --grab             # grip the cube, lift 10 cm, keep holding

Positions are named from the robot, with the cube in the fixture:
    U top, D bottom, F facing the robot (toward the mast), B facing out along the arm,
    R / L across the arm (R = right of F, seen from F with U up).

A TIP pitches the wrist from pointing down to level: the cube rolls so its OUTWARD face (B)
comes to the top, and it moves ~31 cm further out along the arm. So the place it is tipped
onto must be ~31 cm (0.30-0.50 m of arm) further out than where it was gripped. Two layouts
work, and the script picks the one the two tags are in:
  station-in  (fixture ~31 cm beyond tag 957): every tip goes FROM the station INTO the
              fixture. Each tip: PICK at the fixture, CARRY (gripper down) to the station,
              PICK there (+ SPIN), TIP into the fixture.
  station-out (tag 957 ~31 cm beyond the fixture): every tip goes FROM the fixture ONTO the
              station. Each tip: PICK at the fixture (+ SPIN), TIP onto the station, PICK
              there, CARRY back into the fixture.
Per position, the tips and spins (q quarter turns counter-clockwise seen from above):
    U: none                    B: tip (no spin)        F: spin 2, tip
    R: spin +1, tip            L: spin -1, tip         D: tip, then tip again
then TWIST q: the top layer is turned (fixture holds the rest). X, X2, X', X2' differ
only in that twist.

Crash safety:
  * The D405 sits on one side of the gripper; with the wrist rolled ~180 deg it is UNDER
    the gripper once the wrist is level, and hits the table/fixture on the way down. The
    grip before a spin is chosen so that AFTER the spin the roll is near 0 (camera on top),
    and before any tipped cube is lowered the camera height is checked by TF: if the camera
    is lower than the gripper, nothing is lowered and the tip is undone.
  * A grip for a +-90 spin starts 90 deg rolled (fingers on F/B), so after the spin the
    fingers are back along the pitch axis (never under the cube after the tip).
  * Every arm command stops the script if the robot is run-stopped.
  * Reach is checked for both tags before anything is picked.

The cube is not turned back after a move: the script tracks its orientation and, for each
move of the list (cube-fixed face letters, as at the start), runs the program of the position
that face is in now, so every move is one of the 24 fixed programs.
"""
import math
import os
import sys
import time

import numpy as np
import rclpy

import fixture_tag
import head_align
import position_cache
from cube_approach import LIMITS, WRIST_OPTICAL, CubeApproach
from cube_map import HALF_M, cube_pose, face_axes, load_head_correction, pick_front
from cube_moves import CubeMoves, apply_moves, move_name, parse_args as moves_args
from cube_tumble import face_up, rot_axis

STATION_TAG = fixture_tag.SCAN_TAG_ID              # 957, flat on the table
TIP_LEVER_M = 0.31          # a tip moves the held cube this far out along the arm
TIP_EXT = (TIP_LEVER_M, LIMITS['wrist_extension'][1])   # where a tip can land (arm >= 0 after it)

# position -> spins before each tip (one entry per tip)
PROGRAMS = {'U': [], 'B': [0], 'F': [2], 'R': [1], 'L': [-1], 'D': [0, 0]}
TURNS = {'': 1, '2': 2, "'": -1, "2'": -2}


def program_text(pos, q, layout='station-in'):
    out = []
    for sp in PROGRAMS[pos]:
        spin = [f'SPIN {sp * 90:+d}'] if sp else []
        if layout == 'station-in':
            out += ['PICK', 'CARRY to 957', 'PICK' + (' (rolled)' if sp else '')] + spin \
                + ['TIP into fixture']
        else:
            out += ['PICK' + (' (rolled)' if sp else '')] + spin + ['TIP onto 957', 'PICK',
                                                                      'CARRY to fixture']
    return ', '.join(out + [f'TWIST {q * 90:+d}'])


# ---------- pure geometry (robot-independent, tested offline) ----------
def position_of(face, R, axes, d_out):
    """Position (U D F B R L, robot-relative) of cube face `face` with orientation R
    (base <- cube). d_out: horizontal unit vector out along the arm."""
    n = R @ np.asarray(axes[face][0], float)
    if n[2] > 0.7:
        return 'U'
    if n[2] < -0.7:
        return 'D'
    d = np.array([d_out[0], d_out[1], 0.0])
    r_pos = np.array([d_out[1], -d_out[0], 0.0])  # = up x (inward), right of F
    if n @ d > 0.7:
        return 'B'
    if n @ d < -0.7:
        return 'F'
    return 'R' if n @ r_pos > 0 else 'L'


def ideal_tip(d_out):
    """Rotation of an ideal tip: the outward face rolls to the top."""
    d = np.array([d_out[0], d_out[1], 0.0])
    return rot_axis(np.cross(d, [0, 0, 1.0]), math.pi / 2)


def spin_rot(q):
    a = q * math.pi / 2
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1.0]])


def simulate(pos, R, R_tip):
    """Orientation after running program `pos` (no twist) from orientation R."""
    for sp in PROGRAMS[pos]:
        R = R_tip @ (spin_rot(sp) @ R)
    return R


def plan(moves, R, axes, d_out, R_tip):
    """[((face, q), position)] for cube-fixed moves, relabeling as the cube turns, and the
    final orientation."""
    out = []
    for f, q in moves:
        pos = position_of(f, R, axes, d_out)
        R = simulate(pos, R, R_tip)
        if face_up(R, axes) != f:
            raise RuntimeError(f'program {pos} did not bring {f} up (model error)')
        out.append(((f, q), pos))
    return out, R


def camera_safe_rolls(r_ready, spin_q, roll_sense, lo, hi):
    """(pick roll, roll after the spin) so the fingers end along the pitch axis and the roll
    after the spin is the one nearest 0 (camera on top once level). r_ready: any roll with
    the fingers along the pitch axis (the fingers are symmetric, so r_ready + k*pi too).
    Returns None if no such pair is inside the joint limits."""
    best = None
    qs = (2, -2) if abs(spin_q) == 2 else (spin_q,)    # a half turn can go either way
    for q in qs:
        for k in range(-3, 4):
            r_f = r_ready + k * math.pi
            r_p = r_f - roll_sense * q * math.pi / 2
            # the roll joint stops just short of +-pi: shift the grip up to 3 deg to fit
            shift = float(np.clip(r_p, lo, hi)) - r_p
            if abs(shift) <= 0.055:
                r_p, r_f = r_p + shift, r_f + shift
            if lo <= r_f <= hi and lo <= r_p <= hi:
                if best is None or abs(r_f) < abs(best[1]):
                    best = (r_p, r_f)
    if best is None or abs(best[1]) > math.pi / 2:
        return None
    return best


def choose_layout(ext_fixture, ext_station):
    """'station-in' / 'station-out' from the gripper-down extensions of the two tags, or
    raise with what to move."""
    lo, hi = TIP_EXT
    gap = TIP_LEVER_M
    if lo <= ext_fixture <= hi and abs((ext_fixture - ext_station) - gap) < 0.12:
        return 'station-in'
    if lo <= ext_station <= hi and abs((ext_station - ext_fixture) - gap) < 0.12:
        return 'station-out'
    raise RuntimeError(
        f'fixture at arm extension {ext_fixture:.2f} m, tag {STATION_TAG} at '
        f'{ext_station:.2f} m: a tip needs one of them about {gap * 100:.0f} cm (+-12) further '
        f'out along the arm than the other, and the outer one at {lo:.2f}-{hi:.2f} m')


# ---------- robot ----------
class CubeMovePrograms(CubeMoves):
    def seat(self, which):
        """Where set-downs go: 'fixture' (its tag, cached ID) or 'station' (tag 957)."""
        if which == 'station':
            self.spot, self.table_z = self.station_xy.copy(), self.station_z
            self.seat_tag_id = STATION_TAG
        else:
            self.spot, self.table_z = self.fixture_xy.copy(), self.fixture_z
            self.seat_tag_id = None

    def ext_for(self, xy):
        """Arm extension that puts the (pointing-down) grasp center over xy."""
        G, P, d, s = self.arm_geometry()
        return self.joint('wrist_extension') + float((np.asarray(xy) - G[:2]) @ d)

    def find_station(self):
        """Find tag 957 with the empty gripper pointing down, then pick the layout."""
        log = self.get_logger()
        cached = position_cache.get('station_ext')
        exts = ([cached] if cached else []) + list(np.arange(0.0, 0.501, 0.06))
        self.move_arm({'joint_lift': self.args.show_lift})
        self.move_arm({'joint_wrist_pitch': -1.57, 'joint_wrist_yaw': 0.0})
        pose = None
        for ext in exts:
            self.move_arm({'wrist_extension': float(np.clip(ext, *LIMITS['wrist_extension']))})
            self.settle(0.5)
            pose = fixture_tag.find_fixture(self, timeout=2.5, tag_id=STATION_TAG)
            if pose is not None:
                break
        if pose is None:
            raise RuntimeError(f'station tag {STATION_TAG} not found along the arm')
        c, self.station_yaw, _ = pose
        self.station_xy, self.station_z = c[:2].copy(), float(c[2])
        e_s, e_f = self.ext_for(self.station_xy), self.ext_for(self.fixture_xy)
        position_cache.update(station_ext=float(e_s), station_xyz=[float(x) for x in c])
        log.info(f'station tag {STATION_TAG}: arm extension {e_s:.2f} m; fixture {e_f:.2f} m')
        self.layout = choose_layout(e_f, e_s)
        log.info(f'layout: {self.layout} (tips go '
                 + ('from tag 957 into the fixture)' if self.layout == 'station-in'
                    else 'from the fixture onto tag 957)'))

    # --- primitives ---
    def grip_at(self, roll, label, raise_m=0.10):
        """Grip the cube from above at this wrist roll and lift it."""
        a = self.args
        self.move_arm({'joint_wrist_roll': roll, 'joint_gripper_finger_left': a.open})
        self.settle(0.3)
        self.lift_to_grasp_center_z(self.cube[2] - a.grasp_depth)
        self.move_arm({'joint_gripper_finger_left': a.close})
        self.settle(1.0)
        self.T_gc = np.linalg.inv(self.tf('link_grasp_center')) @ self.rest
        self.holding = True
        self.move_arm({'joint_lift': self.joint('joint_lift') + raise_m})
        self.settle(0.3)
        self.get_logger().info(f'{label}: cube picked up (roll {roll:+.2f})')

    def pick_for_tip(self, spin_q, label):
        """Grip so that after SPIN spin_q the fingers lie along the pitch axis and the
        camera is on top; spin. The cube must already be centered under the gripper."""
        lo, hi = LIMITS['joint_wrist_roll']
        rolls = camera_safe_rolls(self.tip_ready_roll(), spin_q, self.roll_sense(), lo, hi)
        if rolls is None:
            raise RuntimeError(f'{label}: no wrist roll keeps the camera on top for this spin')
        r_pick, r_tip = rolls
        self.grip_at(r_pick, label)
        if spin_q:
            self.move_arm({'joint_wrist_roll': r_tip})
            self.settle(0.5)
            self.get_logger().info(f'{label}: spun the cube {spin_q * 90:+d} deg')

    def check_camera_up(self, label):
        """Tipped cube about to be lowered: refuse if the wrist camera is below the gripper."""
        cam = self.tf(WRIST_OPTICAL)[2, 3]
        grip = self.tf('link_grasp_center')[2, 3]
        self.get_logger().info(f'{label}: wrist camera {1000 * (cam - grip):+.0f} mm above '
                               f'the grasp center')
        if cam < grip:
            raise RuntimeError(f'{label}: wrist camera is under the gripper; not lowering')

    def tip_onto(self, which, label):
        """TIP the held cube (gripper down) onto `which` seat, check, set down, LOOK."""
        log = self.get_logger()
        predicted = face_up(self.tip_rotation() @ self.held_cube()[:3, :3], self.axes)
        self.seat(which)
        self.refresh_fixture()                  # the seat is uncovered while we hold the cube
        hc = self.args.head_check
        if which == 'station':
            self.args.head_check = False         # head check knows the fixture tag only
        try:
            self.tip(0.0)
            self.check_camera_up(label)
            self.rest = self.put_down(self.spot, self.table_z, label)
        finally:
            self.args.head_check = hc
        self.holding = False
        got = face_up(self.rest[:3, :3], self.axes)
        if got != predicted:
            log.warn(f'{label}: expected {predicted} on top after the tip, got {got}')
        self.look(label, reseat=(which == 'fixture'))

    def carry_to(self, which, label):
        """Carry the held cube (gripper down, no tip) to `which` seat, LOOK."""
        self.seat(which)
        hc = self.args.head_check
        if which == 'station':
            self.args.head_check = False         # the head check is for the fixture only
        try:
            self.place_held(label, reseat=(which == 'fixture'))
        finally:
            self.args.head_check = hc

    def do_tip(self, spin_q, label):
        """One tip of a program, in the current layout. Cube starts and ends in the fixture."""
        if self.layout == 'station-in':
            self.pick(label)
            self.carry_to('station', label)
            self.pick_for_tip(spin_q, label)
            self.tip_onto('fixture', label)
        else:
            self.pick_for_tip(spin_q, label)
            self.tip_onto('station', label)
            self.pick(label)
            self.carry_to('fixture', label)

    def run_program(self, pos, q, label):
        self.get_logger().info(f'{label}: program {pos}: {program_text(pos, q, self.layout)}')
        for spin_q in PROGRAMS[pos]:
            self.do_tip(spin_q, label)
        self.seat('fixture')
        self.twist(q, label)

    def calibrate_head(self):
        """Grip the seated cube, raise it straight up to the head-check hover height (so the
        gripper is lined up with the seat by definition), calibrate the fixture's side tag
        with the head camera, lower the cube back and release."""
        a, log = self.args, self.get_logger()
        seat = np.r_[self.fixture_xy, self.fixture_z]
        self.grip_at(self.tip_ready_roll(), 'head calibration', raise_m=0.0)
        lift0 = self.joint('joint_lift')
        try:
            self.move_arm({'joint_lift': lift0 + 0.06})          # = put_down's hover
            self.settle(0.5)
            os.makedirs(self.out_dir, exist_ok=True)
            path = os.path.join(self.out_dir, 'head_calib.png')
            cal = head_align.calibrate_side(self, seat, save=path)
            e = 1000 * np.asarray(cal['offset'])
            log.info(f'side tag {cal["tag_id"]} calibrated at ({cal["tag_xyz"][0]:+.3f}, '
                     f'{cal["tag_xyz"][1]:+.3f}, {cal["tag_xyz"][2]:+.3f}) m; head offset at '
                     f'calibration ({e[0]:+.0f}, {e[1]:+.0f}) mm from {cal["n"]} markers. '
                     f'Image: {path}')
        finally:
            self.move_arm({'joint_lift': lift0 + a.drop_gap})
            self.settle(0.4)
            self.move_arm({'joint_gripper_finger_left': a.open})
            self.settle(0.8)
            self.holding = False
            self.move_arm({'joint_lift': a.show_lift})

    def safe_abort(self):
        """Holding the cube after an error: undo any tip, put it in the fixture."""
        log = self.get_logger()
        log.error('stopping while holding the cube; putting it back in the fixture')
        self.move_arm({'joint_lift': self.args.show_lift})
        if self.joint('joint_wrist_pitch') > -1.2:      # tipped: pitch back down first
            self.move_arm({'joint_wrist_yaw': 0.0})
            self.move_arm({'joint_wrist_pitch': -1.57})
            self.settle(0.5)
        self.seat('fixture')
        hc, self.args.head_check = self.args.head_check, False
        try:
            self.put_down(self.spot, self.table_z, 'abort')
        finally:
            self.args.head_check = hc
        self.holding = False
        self.move_arm({'joint_lift': self.args.show_lift})

    def run(self):
        a = self.args
        if not a.moves:
            raise SystemExit('give the moves, e.g. --moves "U R\' F2"')
        CubeApproach.run(self)                          # find the cube, 8 cm above it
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
            time.strftime('~/ament_ws/cube_dataset/programs_%Y%m%d_%H%M%S'))
        self.layout = position_cache.get('layout', 'station-in')
        self.holding = False
        self.seat('fixture')

        d_out = self.arm_geometry()[2]
        steps, _ = plan(a.moves, self.rest[:3, :3], self.axes, d_out, ideal_tip(d_out))
        if np.linalg.norm(self.tip_rotation() - ideal_tip(d_out)) > 0.3:
            log.warn('the TF tip rotation differs from the model (outward face up); '
                     'check the programs on the robot with one move first')
        tips = sum(len(PROGRAMS[pos]) for _, pos in steps)
        if a.grab_only:                                 # grip, lift, stop holding the cube
            if a.dry_run:
                log.info('[dry-run] would grip the cube and lift it 10 cm')
                return
            lo, hi = LIMITS['joint_wrist_roll']
            rolls = camera_safe_rolls(self.tip_ready_roll(), 0, self.roll_sense(), lo, hi)
            if rolls is None:
                raise RuntimeError('no wrist roll keeps the camera on top')
            self.grip_at(rolls[0], 'grab', raise_m=0.10)
            log.info('holding the cube 10 cm above the fixture, wrist roll '
                     f'{self.joint("joint_wrist_roll"):+.3f} (camera on top); not releasing')
            return
        if a.calib_head:
            if a.dry_run:
                log.info('[dry-run] would grip the seated cube and calibrate the side tag')
                return
            self.calibrate_head()
            return
        if a.check_layout:                              # find both tags, report, stop
            try:
                self.find_station()
            except RuntimeError as e:
                log.error(str(e))
            self.move_arm({'joint_lift': a.show_lift})
            return
        if tips and not a.dry_run:
            self.find_station()
            position_cache.update(layout=self.layout)
        log.info(f'moves: {" ".join(move_name(f, q) for f, q in a.moves)}  (layout {self.layout})')
        for k, ((f, q), pos) in enumerate(steps, 1):
            log.info(f'  {k:2d}. {move_name(f, q):3s} -> program {pos}: '
                     f'{program_text(pos, q, self.layout)}')
        log.info(f'  {tips} tips in total')
        if a.state:
            log.info(f'state after (predicted): {apply_moves(a.state, a.moves)}')
        if a.dry_run:
            log.info('[dry-run] nothing moved (the layout is checked on the real run)')
            return

        state = a.state
        try:
            self.seat('fixture')
            self.move_arm({'joint_lift': a.show_lift})
            self.look('start')
            for k, ((f, q), pos) in enumerate(steps, 1):
                label = f'move {k}/{len(steps)} {move_name(f, q)}'
                log.info(f'--- {label} (program {pos}) ---')
                now = position_of(f, self.rest[:3, :3], self.axes, d_out)
                if now != pos:                          # the cube did not turn as modeled
                    log.warn(f'{label}: {f} is at {now}, not {pos}; using program {now}')
                    pos = now
                self.run_program(pos, q, label)
                if state:
                    state = apply_moves(state, [(f, q)])
                    log.info(f'{label}: state {state}')
                if a.start_colors and state:
                    self.validate(state, label, f)
            log.info('done. Now ' + self.describe(self.rest[:3, :3]))
        except Exception:
            if self.holding and getattr(getattr(self, 'mode', None), 'data', '') != 'runstopped':
                self.safe_abort()
            elif self.holding:
                log.error('run-stopped while holding the cube: nothing more is sent. Hold the '
                          'cube, release the run-stop, then open the gripper.')
            raise
        self.move_arm({'joint_lift': a.show_lift})


def main():
    if '--list' in sys.argv:
        for layout in ('station-in', 'station-out'):
            print(f'[{layout}]')
            for pos in 'URFDLB':
                for suf, q in TURNS.items():
                    print(f'  {pos + suf:4s}: {program_text(pos, q, layout)}')
        return 0
    flags = {f: f in sys.argv for f in ('--check-layout', '--calib-head', '--grab')}
    for f, on in flags.items():
        if on:
            sys.argv.remove(f)
    if any(flags.values()) and '--moves' not in sys.argv:
        sys.argv += ['--moves', 'U']
    args = moves_args()
    args.check_layout = flags['--check-layout']
    args.calib_head = flags['--calib-head']
    args.grab_only = flags['--grab']
    node = CubeMovePrograms(args)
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

#!/usr/bin/env python3
"""Perform Rubik's cube moves (U, U', U2, F, F', R2, ...) with the arm and the fixture.

Usage (Stretch driver running, run-stop released, cube on its fixture):
    python3 cube_moves.py --moves "U R' F2"              # do the moves
    python3 cube_moves.py --moves "U R' F2" --restore    # then put U back up, F toward the robot
    python3 cube_moves.py --moves "R U R' U'" --state <54 facelets from cube_tumble.py>
    python3 cube_moves.py --moves "F" --dry-run          # print the plan only; nothing moves

Face letters are the cube's own faces as cube_map/cube_tumble name them: at the start U is
the face on top and F the side facing the robot. A move turns that face's layer 90 deg
clockwise as seen looking at that face (X), counter-clockwise (X'), or 180 deg (X2).

The robot can only turn the TOP layer: it grips the top layer while the fixture holds the
lower two (cube_twist.py). So every move is a sequence of these primitives:
  TWIST(q)   cube on the fixture: grip the top layer, wrist-roll it q quarter turns,
             release.                                               -> turns the top face
  PICK       grip the whole cube from above, lift it 10 cm.
  SPIN(q)    while held: wrist roll q quarter turns (counter-clockwise seen from above).
             The whole cube turns about the vertical; it decides which side face a TIP
             brings up. After +-90 the cube is set down and regripped (see below).
  TIP        while held: wrist pitch from straight down to level - the cube rolls 90 deg
             (the side face pointing where the gripper will point ends up on top) - then
             retract by the swing and set it down on the fixture (cube_tumble.py).
  LOOK       from above: re-find the cube with the wrist camera, check it is where it was
             set down, refine its yaw.

Move X, then, is:
  X already on top:  LOOK, TWIST                                     (e.g. U, U', U2)
  X on a side:       PICK, SPIN (0-2), TIP, LOOK, TWIST              (e.g. F, R', L2)
  X at the bottom:   PICK, SPIN, TIP, LOOK, PICK, SPIN, TIP, LOOK, TWIST   (D, D', D2)
The cube is NOT turned back after each move (that would double the tips); its orientation
is tracked through every primitive (TF while held, camera when set down), so the next move
starts from wherever it is. --restore puts U back on top and F toward the robot at the end.

Setting down: the fixture holds the lower two layers, so the cube must drop in square and
centered or it sits on the rim. The held cube is aimed at the tag's center (extension along
the arm; wrist yaw across it once the gripper is level), released 3 mm above the seat
(--drop-gap), and if LOOK finds it more than --seat-tol (10 mm) high it is regripped from
above, squared to the tag with the wrist roll and lowered in again. --tip-pitch (rad,
default 0 = level) tips past level to make up for the cube sagging in the fingers.
Before lowering, the cube hovers 6 cm over the seat and the HEAD camera checks the line-up:
it sees the fixture tag and the gripper's ArUco markers in one image, so its own
calibration error cancels (head_align.py); the aim is corrected by what it measures.
--no-head-check skips this.
Every PICK puts the fingertip line along the wrist pitch axis, so after a tip the fingers
are on the side faces; a +-90 SPIN breaks that, so it is followed by a set-down and regrip.

The planner predicts each TIP from the wrist's pitch axis (TF); after the real tip the face
that actually came up is checked and the rest is re-planned from it.
Only lift, arm, wrist and gripper move; never the base.
"""
import math
import os
import re
import sys
import time

import cv2
import numpy as np
import rclpy

import fixture_tag
import head_align
from cube_approach import LIMITS, WRIST, CubeApproach
from cube_map import HALF_M, cube_pose, face_axes, load_head_correction, pick_front, rot_z
from cube_tumble import (CubeTumble, face_up, parse_args as tumble_args, refine_yaw, rot_axis,
                         snap_upright)

FACES = 'URFDLB'


# ---------- move notation (pure) ----------
def parse_moves(text):
    """"U R' F2" -> [('U', 1), ('R', -1), ('F', 2)]. Quarter turns: 1 = clockwise
    looking at the face, -1 = counter-clockwise, 2 = half turn."""
    out = []
    for tok in re.findall(r"[URFDLB][2']?2?'?", text.upper().replace('’', "'")):
        f, mod = tok[0], tok[1:]
        q = 2 if '2' in mod else (-1 if "'" in mod else 1)
        out.append((f, q))
    rest = re.sub(r"[URFDLB][2']?2?'?|\s|,", '', text.upper().replace('’', "'"))
    if rest:
        raise ValueError(f'not a move: {rest!r} (use U R F D L B with optional \' or 2)')
    return out


def move_name(face, q):
    return face + {1: '', -1: "'", 2: '2'}[q]


def invert(moves):
    return [(f, q if q == 2 else -q) for f, q in reversed(moves)]


# ---------- facelet bookkeeping (pure) ----------
def _sticker_frame():
    """Cube-frame position (x2, integer) of each of the 54 facelets in URFDLB order."""
    axes = face_axes([1.0, 0.0, 0.0])
    pos = []
    for f in FACES:
        n, right, down = axes[f]
        for r in range(3):
            for c in range(3):
                pos.append(np.rint(2 * (1.5 * n + right * (c - 1) + down * (r - 1))))
    return axes, np.array(pos)


def _move_perms():
    axes, pos = _sticker_frame()
    key = {tuple(p): i for i, p in enumerate(pos.astype(int))}
    perms = {}
    for f in FACES:
        n = np.asarray(axes[f][0])
        Rm = np.rint(rot_axis(n, -math.pi / 2))          # clockwise looking at the face
        perm = np.arange(54)
        for i, p in enumerate(pos):
            if p @ n > 1.5:                              # the layer: 2 * 1 sticker unit
                perm[i] = key[tuple((Rm @ p).astype(int))]
        perms[f] = perm
    return perms


MOVE_PERMS = _move_perms()


def apply_moves(state, moves):
    """Facelet string (URFDLB, 54 letters) after the moves."""
    s = list(state)
    for f, q in moves:
        for _ in range(q % 4):
            t = [None] * 54
            for i, j in enumerate(MOVE_PERMS[f]):
                t[j] = s[i]
            s = t
    return ''.join(s)


# ---------- colors and expected views (pure) ----------
# Western color scheme as directions (face_axes convention: R = U x F)
_COLOR_DIR = {'white': (0, 0, 1), 'yellow': (0, 0, -1), 'green': (0, 1, 0),
              'blue': (0, -1, 0), 'red': (-1, 0, 0), 'orange': (1, 0, 0)}


def face_colors(up, front):
    """{face letter: color} for a standard (Western) cube held with `up` on top and
    `front` facing the robot. E.g. blue up, orange front -> R white, L yellow."""
    U, F = np.array(_COLOR_DIR[up], float), np.array(_COLOR_DIR[front], float)
    if abs(U @ F) > 0.5:
        raise ValueError(f'{up} and {front} are not adjacent faces')
    Rv = np.cross(U, F)
    by_dir = {tuple(np.rint(v).astype(int)): c for c, v in _COLOR_DIR.items()}
    col = lambda v: by_dir[tuple(np.rint(v).astype(int))]
    return {'U': up, 'F': front, 'R': col(Rv), 'D': col(-U), 'B': col(-F), 'L': col(-Rv)}


def expected_top(state, colors, R, axes, ref_yaw):
    """Colors the camera should see on the face that is up: {(i, j): color} laid out
    like CubeTopMoves.read_top (i/j along base x/y rotated by -ref_yaw)."""
    f = face_up(R, axes)
    n, right, down = (np.asarray(v, float) for v in axes[f])
    cr, sr = math.cos(-ref_yaw), math.sin(-ref_yaw)
    out = {}
    for r in range(3):
        for c in range(3):
            p = R @ (right * (c - 1) + down * (r - 1))
            x, y = p[0] * cr - p[1] * sr, p[0] * sr + p[1] * cr
            out[(int(round(x)), int(round(y)))] = colors[state[9 * FACES.index(f) + 3 * r + c]]
    return f, out


# ---------- reorientation planning (pure) ----------
TIP_COST = 10
SPIN_COST = {1: 6, -1: 6, 2: 2}          # +-90 also needs a set-down and regrip


def spin_rot(q):
    return rot_z(q * math.pi / 2)                        # counter-clockwise from above


def plan_reorient(R, axes, face, R_tip, max_tips=2):
    """Cheapest steps that bring `face` (a cube-frame face of `axes`) to the top.

    R: cube orientation (base_link <- cube) now; R_tip: the rotation one TIP applies
    (base_link). Steps are ('spin', q) and ('tip',). Returns (steps, predicted R).
    """
    def up(Rx):
        return face_up(Rx, axes)

    if up(R) == face:
        return [], R
    best = None
    frontier = [([], R, 0)]
    for _ in range(max_tips):
        nxt = []
        for steps, Rc, cost in frontier:
            for q in (0, 1, -1, 2):
                Rn = R_tip @ spin_rot(q) @ Rc
                s = steps + ([('spin', q)] if q else []) + [('tip',)]
                c = cost + TIP_COST + SPIN_COST.get(q, 0)
                if up(Rn) == face:
                    if best is None or c < best[2]:
                        best = (s, Rn, c)
                else:
                    nxt.append((s, Rn, c))
        if best is not None:
            return best[0], best[1]
        frontier = nxt
    raise RuntimeError(f'cannot bring face {face} up within {max_tips} tips')


def tip_quality(R, R_tip):
    """How squarely a tip lands (1 = a face exactly on top)."""
    return float(np.max(np.abs((R_tip @ R)[2, :])))


# ---------- node ----------
def parse_args():
    argv = sys.argv[1:]
    extra = {'--moves': '', '--state': '', '--start-colors': ''}
    flags = {'--restore': False, '--no-head-check': False, '--setup-only': False}
    own = {'--tip-pitch': 0.0, '--seat-tol': 0.010}
    gap_given = '--drop-gap' in argv
    for k in list(own):
        if k in argv:
            i = argv.index(k)
            own[k] = float(argv[i + 1])
            del argv[i:i + 2]
    for k in list(extra):
        if k in argv:
            i = argv.index(k)
            extra[k] = argv[i + 1]
            del argv[i:i + 2]
    for k in flags:
        if k in argv:
            flags[k] = True
            argv.remove(k)
    sys.argv = [sys.argv[0]] + argv
    a = tumble_args()
    a.moves = parse_moves(extra['--moves'])
    a.state = extra['--state'].strip()
    a.start_colors = None
    if extra['--start-colors']:                    # e.g. "blue,orange" = up,front
        up, front = (x.strip().lower() for x in extra['--start-colors'].split(','))
        a.start_colors = face_colors(up, front)
        if not a.state:
            a.state = ''.join(f * 9 for f in FACES)  # a solved cube
    if a.state and (len(a.state) != 54 or set(a.state) - set(FACES)):
        raise SystemExit('--state must be 54 letters of URFDLB (cube_tumble.py output)')
    a.restore = flags['--restore']
    a.head_check = not flags['--no-head-check']
    a.setup_only = flags['--setup-only']   # bring each face up, do not turn it
    a.twist_depth = 0.009                                # middle of the 19 mm top layer
    a.tip_pitch = own['--tip-pitch']
    a.seat_tol = own['--seat-tol']
    if not gap_given:
        a.drop_gap = 0.003           # the fixture holds the lower layers: release close to it
    return a


class CubeMoves(CubeTumble):
    ui = None
    holding = False

    # ---------- state ----------
    def tip_rotation(self):
        """Rotation a TIP (pitch from straight down to level, wrist yaw 0) applies to the
        held cube, from the pitch joint axis (URDF: -z of link_wrist_pitch)."""
        axis = self.tf('link_wrist_pitch')[:3, :3] @ [0.0, 0.0, -1.0]
        dp = self.args.tip_pitch - self.joint('joint_wrist_pitch')
        if abs(dp) < 1.0:                                # not pointing down (dry run)
            dp = self.args.tip_pitch + math.pi / 2
        return rot_axis(axis, dp)

    def describe(self, R):
        out = []
        for f in FACES:
            n = R @ self.axes[f][0]
            if n[2] > 0.7:
                out.append(f'{f} up')
            elif -n[:2] @ (self.rest[:2, 3] / np.linalg.norm(self.rest[:2, 3])) > 0.7:
                out.append(f'{f} toward the robot')
        return ', '.join(out)

    # ---------- primitives ----------
    def look(self, label, reseat=True):
        """LOOK: from above, re-find the cube where it was set down; refine its pose. A cube
        sitting high (on the fixture's rim, not down between its walls) is re-seated."""
        a, log = self.args, self.get_logger()
        self.move_arm({'joint_lift': a.show_lift})
        self.move_arm({'joint_wrist_pitch': -1.57, 'joint_wrist_yaw': 0.0,
                       'joint_gripper_finger_left': a.open})
        self.settle(0.4)
        expect = self.rest[:3, 3] + [0, 0, HALF_M]
        self.execute(self.plan(expect, a.clearance), f'{label}: over the cube')
        self.settle(0.4)
        cube = self.find_cube(WRIST, stop=False, timeout=15.0)
        if cube is None:
            raise RuntimeError(f'{label}: lost the cube')
        off_xy = float(np.linalg.norm(cube[:2] - expect[:2]))
        off_z = float(cube[2] - expect[2])
        if off_xy > 0.05 or abs(off_z) > 0.02:
            raise RuntimeError(f'{label}: detection is {off_xy * 100:.0f} cm / {off_z * 100:+.0f} '
                               f'cm from where the cube should be; stopping')
        self.rest[:3, :3] = refine_yaw(self.rest[:3, :3], self.cube_yaw)
        self.rest[:3, 3] = cube - [0, 0, HALF_M]
        self.cube = cube
        self.execute(self.plan(cube, a.clearance), f'{label}: centered over the cube')
        self.settle(0.3)
        seated_top = self.table_z + 2 * HALF_M
        high = float(cube[2] - seated_top)
        if high > a.seat_tol:
            if not reseat:
                raise RuntimeError(f'{label}: cube still {high * 1000:.0f} mm above its seat '
                                   f'after re-seating; stopping')
            log.warn(f'{label}: cube is {high * 1000:.0f} mm above its seat (on the rim, '
                     f'yaw {math.degrees(self.cube_yaw):+.0f} deg vs tag '
                     f'{math.degrees(self.tag_yaw):+.0f}); re-seating it')
            self.pick(f'{label} re-seat', raise_m=0.03)
            self.place_held(f'{label} re-seat', reseat=False)

    def align_to_tag(self):
        """Held cube, wrist down: roll so its faces run along the tag's edges."""
        R = self.held_cube()[:3, :3]
        k = int(np.argmax(np.abs(R[2, :])))
        j = (k + 1) % 3
        cube_yaw = math.atan2(R[1, j], R[0, j])
        d = (self.tag_yaw - cube_yaw + math.pi / 4) % (math.pi / 2) - math.pi / 4
        roll = self.joint('joint_wrist_roll') + self.roll_sense() * d
        if -3.135 <= roll <= 3.135 and abs(d) > math.radians(1):
            self.move_arm({'joint_wrist_roll': roll})
            self.settle(0.4)

    def aim_held(self, spot_xy, label):
        """Put the held cube's center over spot_xy. Along the arm: extension. Across it:
        wrist yaw, which swings the cube about the yaw axis - a long lever once the gripper
        is level after a tip (a ~2 deg yaw moves the cube ~1 cm sideways). Pointing down the
        lever is ~2 cm, so then only the extension is used."""
        log = self.get_logger()
        spot = np.asarray(spot_xy, float)
        for _ in range(2):
            G, P, d, s = self.arm_geometry()
            n = np.array([-d[1], d[0]])
            C = self.held_cube()[:2, 3]
            v = C - P[:2]
            rv = float(np.linalg.norm(v))
            delta = 0.0
            if rv > 0.10:
                phi = math.atan2(v @ n, v @ d)
                delta = math.asin(float(np.clip((spot - P[:2]) @ n / rv, -1, 1))) - phi
                delta = float(np.clip(delta, -0.15, 0.15))
            c_, s_ = math.cos(delta), math.sin(delta)
            C2 = P[:2] + np.array([[c_, -s_], [s_, c_]]) @ v
            ext = self.joint('wrist_extension') + float((spot - C2) @ d)
            yaw = self.joint('joint_wrist_yaw') + s * delta
            lo, hi = LIMITS['wrist_extension']
            if not lo - 0.02 <= ext <= hi + 0.02:
                raise RuntimeError(f'{label}: the fixture needs arm extension {ext:.2f} m')
            if not lo <= ext <= hi:                       # just out of reach: use the limit
                log.warn(f'{label}: fixture is {abs(ext - np.clip(ext, lo, hi)) * 1000:.0f} mm '
                         f'beyond the arm\'s reach; placing at the limit')
                ext = float(np.clip(ext, lo, hi))
            self.move_arm({'wrist_extension': ext,
                           'joint_wrist_yaw': float(np.clip(yaw, *LIMITS['joint_wrist_yaw']))})
            self.settle(0.4)
        e = self.held_cube()[:2, 3] - spot
        G, P, d, s = self.arm_geometry()
        along, across = 1000 * float(e @ d), 1000 * float(e @ np.array([-d[1], d[0]]))
        log.info(f'{label}: cube over the fixture: {along:+.0f} mm along the arm, '
                 f'{across:+.0f} mm across')
        return along, across

    def put_down(self, spot_xy, table_z, label=''):
        """Aim the held cube at the seat, lower it into the fixture, release, back off.
        Returns its resting pose (center origin, flat)."""
        a, log = self.args, self.get_logger()
        self.aim_held(spot_xy, label)
        if a.head_check:
            # hover 6 cm above the seat (the head can see the tag under the cube), check the
            # line-up with the head camera, correct before going down
            T = self.held_cube()
            self.move_arm({'joint_lift': self.joint('joint_lift')
                           + (table_z + 0.06 - (T[2, 3] - HALF_M))})
            self.settle(0.4)
            os.makedirs(self.out_dir, exist_ok=True)
            path = os.path.join(self.out_dir, f'head_{time.strftime("%H%M%S")}.png')
            out = head_align.head_check(self, np.r_[spot_xy, table_z], save=path)
            log.info(f'{label}: head camera view saved: {path}')
            log.info(f'{label}: {head_align.report(out)}')
            if 'offset' in out:
                e = np.asarray(out['offset'], float)
                if np.linalg.norm(e) > 0.03:
                    log.warn(f'{label}: head camera offset {np.linalg.norm(e) * 1000:.0f} mm '
                             f'is implausible; not correcting')
                elif np.linalg.norm(e) > 0.003:
                    self.aim_held(np.asarray(spot_xy, float) - e, f'{label} (head-corrected)')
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

    def tip(self, yaw):
        """Held cube, wrist down: yaw, then pitch to --tip-pitch (0 = level)."""
        self.move_arm({'joint_wrist_yaw': yaw})
        self.settle(0.3)
        self.move_arm({'joint_wrist_pitch': self.args.tip_pitch})
        self.settle(0.5)

    def twist(self, q, label):
        """TWIST: grip the top layer (fixture holds the rest), turn it q quarter turns
        clockwise seen from above, release. Cube stays on the fixture."""
        a, log = self.args, self.get_logger()
        slack = math.radians(getattr(a, 'twist_slack', 0.0))    # loose fixture: over-turn
        turns = ([q * math.pi / 2 + math.copysign(slack, q)] if q != 2
                 else [-(math.pi + slack), math.pi + slack])   # 180: the other way first
        for t in turns:
            try:
                roll0, twist = self.aligned_roll(t)
                break
            except RuntimeError:
                continue
        else:
            if q != 2:
                raise RuntimeError(f'{label}: no wrist-roll room for the twist')
            self.twist(1, label)                          # no room for 180: two quarters
            self.look(label)
            self.twist(1, label)
            return
        top = self.cube[2]
        self.move_arm({'joint_wrist_roll': roll0, 'joint_gripper_finger_left': a.open})
        self.settle(0.3)
        self.lift_to_grasp_center_z(top - a.twist_depth)
        self.move_arm({'joint_gripper_finger_left': a.close})
        self.settle(1.0)
        press = getattr(a, 'twist_press', 0.0)
        if press > 0:
            # closing on the top layer can lift the cube a little out of the fixture, so the
            # fixture no longer holds both lower layers: push it back down before turning
            self.move_arm({'joint_lift': self.joint('joint_lift') - press})
            self.settle(0.4)
        log.info(f'{label}: turning the top layer {math.degrees(t):+.0f} deg (seen from above)')
        self.move_arm({'joint_wrist_roll': roll0 + twist})
        self.settle(0.5)
        if press > 0:
            # back up to the grip height before opening: pressed down, the opening fingers
            # would hit the fixture's walls
            self.move_arm({'joint_lift': self.joint('joint_lift') + press})
            self.settle(0.3)
        self.move_arm({'joint_gripper_finger_left': a.open})
        self.settle(0.8)
        self.lift_to_grasp_center_z(top + a.clearance)
        self.move_arm({'joint_wrist_roll': roll0})
        self.settle(0.3)

    def tip_ready_roll(self):
        """Aligned wrist roll whose fingertip line runs along the pitch axis: after a tip
        the fingers are then on the cube's left and right faces, not under it."""
        lo, hi = LIMITS['joint_wrist_roll']
        s, roll, cd = self.roll_sense(), self.joint('joint_wrist_roll'), self.closing_dir()
        ax = self.tf('link_wrist_pitch')[:3, :3] @ [0.0, 0.0, -1.0]
        ax_ang = math.atan2(ax[1], ax[0])
        delta = (self.cube_yaw - cd + math.pi / 4) % (math.pi / 2) - math.pi / 4
        best = None
        for k in range(-4, 5):
            x = delta + k * math.pi / 2                   # CCW turn of the fingertip line
            r = roll + s * x
            off = (cd + x - ax_ang + math.pi / 2) % math.pi - math.pi / 2
            if lo <= r <= hi and abs(off) < math.pi / 4:
                if best is None or abs(r - roll) < abs(best - roll):
                    best = r
        if best is None:
            raise RuntimeError('no wrist roll puts the fingers along the pitch axis')
        return best

    def pick(self, label, raise_m=0.10):
        """PICK: grip the whole cube from above (upper part), fingers along the wrist
        pitch axis, and lift it."""
        a = self.args
        roll = self.tip_ready_roll()
        self.move_arm({'joint_wrist_roll': roll, 'joint_gripper_finger_left': a.open})
        self.settle(0.3)
        self.lift_to_grasp_center_z(self.cube[2] - a.grasp_depth)
        self.move_arm({'joint_gripper_finger_left': a.close})
        self.settle(1.0)
        self.T_gc = np.linalg.inv(self.tf('link_grasp_center')) @ self.rest
        self.holding = True
        self.move_arm({'joint_lift': self.joint('joint_lift') + raise_m})
        self.settle(0.3)
        self.get_logger().info(f'{label}: cube picked up')

    def spin(self, q, label):
        """SPIN: turn the held cube q quarter turns counter-clockwise seen from above."""
        d = self.roll_sense() * q * math.pi / 2
        r = self.joint('joint_wrist_roll') + d
        for cand in (r, r - 2 * math.pi, r + 2 * math.pi):
            if -3.135 <= cand <= 3.135:
                self.move_arm({'joint_wrist_roll': cand})
                self.settle(0.5)
                self.get_logger().info(f'{label}: spun the cube {q * 90:+d} deg')
                return
        raise RuntimeError(f'{label}: no wrist roll left for a {q * 90:+d} deg spin')

    def refresh_fixture(self):
        """Re-find the tag (the cube is held, so it is uncovered): seat xy, height, yaw."""
        pose = fixture_tag.look_for_fixture(self, self.spot, self.get_logger(),
                                            tag_id=getattr(self, 'seat_tag_id', None))
        if pose is None:
            self.get_logger().warn('seat tag not found; keeping the previous seat')
            return
        c, self.tag_yaw, _ = pose
        self.spot, self.table_z = c[:2].copy(), float(c[2])

    def tip_and_set_down(self, label):
        """TIP: roll the held cube 90 deg onto a side, set it on the fixture, LOOK."""
        predicted = face_up(self.tip_rotation() @ self.held_cube()[:3, :3], self.axes)
        self.refresh_fixture()
        self.tip(0.0)
        self.rest = self.put_down(self.spot, self.table_z, label)
        self.holding = False
        got = face_up(self.rest[:3, :3], self.axes)
        if got != predicted:
            self.get_logger().warn(f'{label}: expected face {predicted} on top after the tip, '
                                   f'got {got}; re-planning from {got}')
        self.look(label)

    def place_held(self, label, reseat=True):
        """Set the held cube (wrist down) into the fixture without tipping it."""
        self.refresh_fixture()
        self.align_to_tag()
        self.move_arm({'joint_lift': self.joint('joint_lift') + 0.03})
        self.rest = self.put_down(self.spot, self.table_z, label)
        self.holding = False
        self.look(label, reseat=reseat)

    # ---------- moves ----------
    def bring_up(self, face, label):
        """Tip/spin until `face` is on top (re-planning after every tip)."""
        log = self.get_logger()
        for _ in range(4):
            R = self.rest[:3, :3]
            if face_up(R, self.axes) == face:
                return
            steps, _ = plan_reorient(R, self.axes, face, self.tip_rotation())
            log.info(f'{label}: {face} is not on top ({face_up(R, self.axes)} is); plan: '
                     + ', '.join('TIP' if s[0] == 'tip' else f'SPIN {s[1] * 90:+d}' for s in steps))
            self.pick(label)
            for s in steps:                               # execute up to the first tip
                if s[0] == 'spin':
                    self.spin(s[1], label)
                    if abs(s[1]) == 1:                    # fingers now across the pitch axis:
                        self.place_held(label)            # set down, regrip, re-plan
                        break
                else:
                    self.tip_and_set_down(label)
                    break
        raise RuntimeError(f'{label}: could not get face {face} on top')

    def validate(self, state, label, moved):
        """Compare the top face the camera sees with what the cube state predicts."""
        from cube_top_moves import CubeTopMoves
        log = self.get_logger()
        ref = float(getattr(self, 'cube_yaw', 0.0) or 0.0)
        up, exp = expected_top(state, self.args.start_colors, self.rest[:3, :3], self.axes, ref)
        seen = CubeTopMoves.read_top(self, since=time.time() - 20.0, ref_yaw=ref)
        log.info(f'{label}: CHECK expected {up} ({self.args.start_colors[up]}) on top: '
                 f'{CubeTopMoves.fmt_layout(exp)}  seen: {CubeTopMoves.fmt_layout(seen)}')
        if not seen:
            log.warn(f'{label}: CHECK could not read the top face')
            return
        ok = sum(seen.get(k) == v for k, v in exp.items())
        center_ok = seen.get((0, 0)) == exp[(0, 0)]
        verdict = ('CORRECT' if center_ok and ok >= 8 else
                   'WRONG FACE on top' if not center_ok else 'face right, pattern off')
        log.info(f'{label}: CHECK {verdict}: {moved} move -> {self.args.start_colors[up]} '
                 f'center {"ok" if center_ok else "NOT seen"}, {ok}/9 stickers match')

    def do_move(self, face, q, label):
        from cube_top_moves import CubeTopMoves, match, turn_layout
        log = self.get_logger()
        self.bring_up(face, label)
        if self.args.setup_only:                          # set-up only: no turn
            self.look(label)
            log.info(f'{label}: set-up done, face {face} should be on top (not turned)')
            return
        # read the (now top) face, turn it, read it again: its colors must have rotated
        ref = float(getattr(self, 'cube_yaw', 0.0) or 0.0)
        before = CubeTopMoves.read_top(self, since=time.time() - 30.0, ref_yaw=ref)
        log.info(f'{label}: {face} face (on top) before  {CubeTopMoves.fmt_layout(before)}')
        self.twist(q, label)
        t1 = time.time()
        self.look(label)                                  # did the whole cube shift?
        after = CubeTopMoves.read_top(self, since=t1, ref_yaw=ref)
        log.info(f'{label}: {face} face (on top) after   {CubeTopMoves.fmt_layout(after)}')
        if before and after:
            ok, n = match(turn_layout(before, q), after)
            same, _ = match(before, after)
            verdict = ('turn verified' if n >= 5 and ok >= n - 1 and ok > same else
                       'face UNCHANGED - the layer did not turn' if same >= n - 1 else
                       'unclear') + f' ({ok}/{n} as expected, {same}/{n} unchanged)'
        else:
            verdict = 'could not read the face to check'
        log.info(f'{label}: {verdict}')

    def restore(self):
        """U on top, F toward the robot (the starting orientation)."""
        log = self.get_logger()
        self.bring_up('U', 'restore')
        R0, R = self.T_bc0[:3, :3], self.rest[:3, :3]
        F0, F = R0 @ self.axes['F'][0], R @ self.axes['F'][0]
        dpsi = math.atan2(F0[1], F0[0]) - math.atan2(F[1], F[0])
        q = int(round(((dpsi + math.pi) % (2 * math.pi) - math.pi) / (math.pi / 2)))
        if q:
            self.pick('restore')
            self.spin(q, 'restore')
            self.place_held('restore')
        log.info('cube back in its starting orientation (U up, F toward the robot)')

    # ---------- sequence ----------
    def run(self):
        a = self.args
        if not a.moves:
            raise SystemExit('give the moves, e.g. --moves "U R\' F2"')
        names = ' '.join(move_name(f, q) for f, q in a.moves)
        CubeApproach.run(self)                           # find the cube, 8 cm above it
        log = self.get_logger()
        if getattr(self, 'cube', None) is None or getattr(self, 'cube_yaw', None) is None:
            log.error('no cube pose from the approach; stopping')
            return
        self.T_bc0 = cube_pose(self.cube, self.cube_yaw)
        self.axes = face_axes(pick_front(self.T_bc0))
        self.rest = self.T_bc0.copy()
        self.spot = self.cube[:2].copy()                  # cube sits centered on the tag
        self.table_z = float(self.cube[2] - 2 * HALF_M)    # floor for every move below
        self.tag_yaw = float(self.cube_yaw)               # until the tag is seen
        self.head_corr, _ = load_head_correction()
        self.out_dir = os.path.expanduser(time.strftime('~/ament_ws/cube_dataset/moves_%Y%m%d_%H%M%S'))
        log.info(f'moves: {names}  ({len(a.moves)} moves)')

        # print the whole plan (with predicted tips) before moving
        R, R_tip, tips = self.rest[:3, :3], self.tip_rotation(), 0
        q_land = tip_quality(R, R_tip)
        if q_land < 0.9:
            log.warn(f'the cube is {math.degrees(math.acos(q_land)):.0f} deg off square to the '
                     f'wrist pitch axis; tips may land on an edge (turn the fixture)')
        for f, q in a.moves:
            steps, R = plan_reorient(R, self.axes, f, R_tip)
            tips += sum(1 for s in steps if s[0] == 'tip')
            seq = ['PICK'] if steps else []
            seq += ['TIP, LOOK' if s[0] == 'tip' else
                    f'SPIN {s[1] * 90:+d}' + (', SET DOWN, LOOK, PICK' if abs(s[1]) == 1 else '')
                    for s in steps]
            log.info(f'  {move_name(f, q):3s}: {", ".join(seq + [f"TWIST {q * 90:+d}"])}')
        log.info(f'  {tips} tips in total')
        if a.state:
            log.info(f'state before: {a.state}')
            log.info(f'state after (predicted): {apply_moves(a.state, a.moves)}')
        if a.dry_run:
            log.info('[dry-run] nothing moved')
            return

        state = a.state
        try:
            self.look('start')
            for k, (f, q) in enumerate(a.moves, 1):
                label = f'move {k}/{len(a.moves)} {move_name(f, q)}'
                log.info(f'--- {label} ---')
                self.do_move(f, q, label)
                if state and not a.setup_only:
                    state = apply_moves(state, [(f, q)])
                    log.info(f'{label}: state {state}')
                if a.start_colors and state:
                    self.validate(state, label, f)
            log.info(f'done: {names}. Now ' + self.describe(self.rest[:3, :3]))
            if a.restore:
                self.restore()
        except Exception:
            if self.holding:                              # never leave the cube hanging
                log.error('stopping while holding the cube; setting it on the fixture')
                self.move_arm({'joint_lift': a.show_lift})
                self.put_down(self.spot, self.table_z)
                self.holding = False
            raise
        self.move_arm({'joint_lift': a.show_lift})


def main():
    args = parse_args()
    node = CubeMoves(args)
    try:
        node.run()
    except KeyboardInterrupt:
        pass
    except RuntimeError as e:
        node.get_logger().error(f'stopped: {e}')
    finally:
        node.stop_camera()
        cv2.destroyAllWindows()
        if rclpy.ok():
            rclpy.shutdown()
        if hasattr(node, 'new_thread'):
            node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

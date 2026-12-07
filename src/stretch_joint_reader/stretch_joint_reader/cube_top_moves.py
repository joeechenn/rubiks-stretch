#!/usr/bin/env python3
"""Turn the cube's top layer: U, U' and U2 moves (and sequences of them).

Usage (Stretch driver running, run-stop released, cube in its fixture):
    python3 cube_top_moves.py --moves "U"
    python3 cube_top_moves.py --moves "U U' U2"
    python3 cube_top_moves.py --moves "U" --dry-run       # find + plan, nothing moves

U = top layer 90 deg clockwise seen from above, U' = counter-clockwise, U2 = 180 deg.
Only top-layer moves: the robot grips the top layer while the fixture holds the two
lower layers (if nothing holds them, the whole cube just spins).

Per move:
  1. LOOK: find the cube from above (wrist camera, calibrated), center the gripper over
     it, turn the fingers square to its faces.
  2. READ: the 9 top stickers' colors, each placed in base_link coordinates (so the
     layout does not depend on how the camera happens to be turned).
  3. TURN: lower to the middle of the top layer, close, wrist-roll +-90 / 180, open,
     rise.
  4. CHECK: read the top face again; its colors must have moved the way the move moves
     them. "Unchanged" means the layer did not turn (slipped).
     Seen from above, a top-layer turn and a whole-cube spin look the same - the
     fixture must hold the lower layers.

Only lift, arm, wrist, gripper move, plus the small forward/back base corrections of the
approach (--no-base to disable).
"""
import math
import re
import sys
import time

import cv2
import numpy as np
import rclpy

from cube_approach import CubeApproach
from cube_map import nearest_cube_color
from cube_twist import CubeTwist, parse_args as twist_args

STICKER_M = 0.019


def parse_top_moves(text):
    """'U U' U2' -> [1, -1, 2] (quarter turns, + = clockwise from above)."""
    toks = text.replace('’', "'").split()
    out = []
    for t in toks:
        m = re.fullmatch(r"U(2'?|'2?|')?", t.upper())
        if not m:
            raise SystemExit(f'only top-layer moves (U, U\', U2) are supported, got {t!r}')
        mod = m.group(1) or ''
        out.append(2 if '2' in mod else (-1 if "'" in mod else 1))
    if not out:
        raise SystemExit('give the moves, e.g. --moves "U U\'"')
    return out


def turn_layout(layout, q):
    """Expected top-face layout after q quarter turns clockwise seen from above.
    layout: {(i, j): color}, i/j = -1..1 along base x / base y."""
    out = {}
    for (i, j), c in layout.items():
        for _ in range(q % 4):
            i, j = j, -i                      # (x, y) -> (y, -x): clockwise from above
        out[(i, j)] = c
    return out


def match(a, b):
    keys = [k for k in a if k in b and k != (0, 0)]
    return sum(a[k] == b[k] for k in keys), len(keys)


class CubeTopMoves(CubeTwist):
    # ---------- vision ----------
    def look(self, label):
        """Find the cube again from above, center over it, square the fingers."""
        a = self.args
        cube = self.find_cube(self.cam_wrist, stop=False, timeout=8.0) if self.cube is None \
            else self.recheck_cube(self.cube, timeout=8.0)
        if cube is not None:
            self.cube = cube
        self.execute(self.plan(self.cube, a.clearance), f'{label}: over the cube')
        time.sleep(0.4)
        again = self.recheck_cube(self.cube, timeout=5.0)
        if again is not None:
            self.cube = again

    def read_top(self, since=0.0, ref_yaw=0.0):
        """Top face colors from the last wrist shot (taken after `since`): {(i, j): color}
        with i/j = -1..1 along base x / y (the sticker's real position), or None."""
        shot = getattr(self, 'last_shot', None)
        if not shot or shot.get('grid') is None or shot.get('t', 0.0) < since:
            return None
        centers = np.asarray(shot['grid'][0], float).reshape(-1, 2)
        K, T, bgr = shot['K'], shot['T'], shot['frame']
        ztop = float(self.cube[2])
        pts, names = [], []
        for u, v in centers:
            if not np.isfinite(u):
                continue
            d = T[:3, :3] @ np.array([(u - K[0, 2]) / K[0, 0], (v - K[1, 2]) / K[1, 1], 1.0])
            if abs(d[2]) < 1e-6:
                continue
            p = T[:3, 3] + (ztop - T[2, 3]) / d[2] * d
            r = max(3, int(shot.get('pitch_px', 30) * 0.15))
            patch = bgr[max(int(v) - r, 0):int(v) + r + 1, max(int(u) - r, 0):int(u) + r + 1]
            if patch.size == 0:
                continue
            pts.append(p[:2])
            names.append(nearest_cube_color(np.median(patch.reshape(-1, 3), axis=0)))
        if len(pts) < 7:
            return None
        pts = np.array(pts)
        c = pts.mean(axis=0)
        # lay the face out along the cube's own edges (ref_yaw; same for before / after)
        cr, sr = math.cos(-ref_yaw), math.sin(-ref_yaw)
        Rm = np.array([[cr, -sr], [sr, cr]])
        out = {}
        for p, n in zip(pts, names):
            i, j = (int(round(x)) for x in (Rm @ (p - c)) / STICKER_M)
            if abs(i) <= 1 and abs(j) <= 1:
                out[(i, j)] = n
        return out if len(out) >= 7 else None

    @staticmethod
    def fmt_layout(layout):
        if not layout:
            return '(not read)'
        ab = {'white': 'W', 'yellow': 'Y', 'red': 'R', 'orange': 'O', 'green': 'G',
              'blue': 'B'}
        rows = []
        for j in (1, 0, -1):                       # print with base +y up, +x right
            rows.append(''.join(ab.get(layout.get((i, j)), '.') for i in (-1, 0, 1)))
        return ' / '.join(rows)

    # ---------- the move ----------
    def turn_top(self, q, label):
        """Grip the top layer and roll it q quarter turns clockwise seen from above."""
        a, log = self.args, self.get_logger()
        slack = math.radians(getattr(a, 'twist_slack', 0.0))   # loose fixture: over-turn
        turns = ([q * math.pi / 2 + math.copysign(slack, q)] if q != 2
                 else [math.pi + slack, -(math.pi + slack)])
        for t in turns:
            try:
                roll0, twist = self.aligned_roll(t)
                break
            except RuntimeError:
                continue
        else:                                       # no room for 180 in one go
            self.turn_top(1, label + ' (1/2)')
            self.look(label)
            self.turn_top(1, label + ' (2/2)')
            return
        top = float(self.cube[2])
        self.move_arm({'joint_wrist_roll': roll0, 'joint_gripper_finger_left': a.open})
        time.sleep(0.3)
        self.lift_to_grasp_center_z(top - a.twist_depth)
        self.move_arm({'joint_gripper_finger_left': a.close})
        time.sleep(1.0)
        log.info(f'{label}: turning the top layer {math.degrees(t):+.0f} deg (seen from above)')
        self.move_arm({'joint_wrist_roll': roll0 + twist})
        time.sleep(0.5)
        self.move_arm({'joint_gripper_finger_left': a.open})
        time.sleep(0.8)
        self.lift_to_grasp_center_z(top + a.clearance)

    # ---------- sequence ----------
    def run(self):
        a = self.args
        from cube_approach import WRIST
        self.cam_wrist = WRIST
        CubeApproach.run(self)                      # find, center over the cube
        log = self.get_logger()
        if getattr(self, 'cube', None) is None:
            log.error('no cube found; stopping')
            return
        names = ' '.join({1: 'U', -1: "U'", 2: 'U2'}[q] for q in a.top_moves)
        log.info(f'top-layer moves: {names}')
        if a.dry_run:
            log.info('[dry-run] would grip the top layer and turn it for each move')
            return
        results = []
        for k, q in enumerate(a.top_moves, 1):
            label = f'move {k}/{len(a.top_moves)} {({1: "U", -1: "Uprime", 2: "U2"}[q])}'
            self.look(label)
            roll, _ = self.aligned_roll(0.0)            # fingers flat on the faces
            self.move_arm({'joint_wrist_roll': roll, 'joint_gripper_finger_left': a.open})
            time.sleep(0.3)
            t0 = time.time()
            self.look(label + ' read')                  # fresh view at the aligned roll
            ref = float(getattr(self, 'cube_yaw', 0.0) or 0.0)
            before = self.read_top(since=t0, ref_yaw=ref)
            log.info(f'{label}: top face before  {self.fmt_layout(before)}')
            self.turn_top(q, label)
            t1 = time.time()
            self.look(label)
            after = self.read_top(since=t1, ref_yaw=ref)
            log.info(f'{label}: top face after   {self.fmt_layout(after)}')
            if before and after:
                ok, n = match(turn_layout(before, q), after)
                same, _ = match(before, after)
                if n >= 5 and ok >= n - 1 and ok > same:
                    verdict = f'turn verified ({ok}/{n} stickers where expected)'
                elif same >= n - 1 and q % 4:
                    verdict = f'top face UNCHANGED ({same}/{n}): the layer did not turn'
                else:
                    verdict = f'unclear ({ok}/{n} as expected, {same}/{n} unchanged)'
            else:
                verdict = 'could not read the top face to check'
            log.info(f'{label}: {verdict}')
            results.append(verdict)
        self.move_arm({'joint_lift': self.joint('joint_lift') + 0.05})
        log.info('done: ' + '; '.join(f'{m}: {r}' for m, r in
                                      zip(names.split(), results)))


def parse_args():
    argv = sys.argv[1:]
    moves = ''
    if '--moves' in argv:
        i = argv.index('--moves')
        moves = argv[i + 1]
        del argv[i:i + 2]
    sys.argv = [sys.argv[0]] + argv
    a = twist_args()
    a.top_moves = parse_top_moves(moves)
    a.twist_depth = 0.0095                          # middle of the 19 mm top layer
    a.gui = False
    return a


def main():
    args = parse_args()
    node = CubeTopMoves(args)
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

#!/usr/bin/env python3
"""Scan the cube: read 5 faces from above and infer the 6th, giving the full cube state.

Usage (Stretch driver running, run-stop released, cube on its fixture):
    python3 cube_scan5.py
    python3 cube_scan5.py --dry-run          # find the cube and print the plan only

Uses the set-ups tested with cube_moves.py (pick, spin, tip, set down, look): each face
is brought to the top and read by the wrist camera from straight above (the reliable
view). The face on top at the start is U and the side facing the robot is F (the same
convention as cube_moves / cube_map). U, R, F, L, B are read; D - the face that costs
two tips to bring up - is never read: cube_map.infer_bottom works it out from the other
five (every piece exists once, flips / twists / parity), and the result must be a valid
cube. Faces are visited cheapest-next-first.

Live page: http://localhost:8765 (camera view, the unfolded cube filling in face by face,
the inferred D face, the final state with a copy button, log). It stays up after the scan
until Ctrl+C.
Scan station: by default the cube is first carried from the fixture onto tag 957 (flat on
the table in front of the fixture); all tips / set-downs / reads happen there, and at the end
it goes back into the fixture. --no-scan-tag scans in the fixture instead.
Output: the 54-letter URFDLB facelet string (log, and cube_dataset/scan_<time>/state.txt).
The cube is left wherever the last set-up put it (its orientation is logged).
Only lift, arm, wrist, gripper move, plus the small forward/back base corrections.
"""
import math
import os
import sys
import time

import cv2
import numpy as np
import rclpy

import fixture_tag
from cube_approach import CubeApproach
from cube_map import (HALF_M, OPPOSITE_COLOR, cube_is_valid, cube_pose, face_axes,
                      facelet_string, infer_bottom, load_head_correction, pick_front)
from cube_moves import (FACES, face_up, SPIN_COST, TIP_COST, CubeMoves, parse_args as moves_args,
                        plan_reorient)
from cube_map_ui import MapUI
from cube_top_moves import CubeTopMoves

HEX = {'white': '#f4f4f0', 'yellow': '#f2d500', 'red': '#c8102e', 'orange': '#ff6a13',
       'green': '#009a44', 'blue': '#0051ba'}


def facelets_from_view(seen, face, R, axes, ref_yaw):
    """Map a top-face read ({(i, j): color}, see CubeTopMoves.read_top) onto the face's
    9 facelets in Kociemba reading order (row-major, as face_axes defines). None = unread."""
    n, right, down = (np.asarray(v, float) for v in axes[face])
    cr, sr = math.cos(-ref_yaw), math.sin(-ref_yaw)
    out = []
    for r in range(3):
        for c in range(3):
            p = R @ (right * (c - 1) + down * (r - 1))
            x, y = p[0] * cr - p[1] * sr, p[0] * sr + p[1] * cr
            out.append(seen.get((int(round(x)), int(round(y)))))
    return out


def labels_from_colors(colors):
    """{face: 9 colors} for U R F L B (+ D center implied) -> ({face: 9 letters}, note).
    Face letters come from the centers; D's center is the color opposite U's."""
    centers = {f: colors[f][4] for f in 'URFLB'}
    if None in centers.values():
        return None, f'a center was not read: {centers}'
    centers['D'] = OPPOSITE_COLOR[centers['U']]
    for a, b in (('R', 'L'), ('F', 'B')):
        if OPPOSITE_COLOR[centers[a]] != centers[b]:
            return None, f'centers {a}={centers[a]} and {b}={centers[b]} are not opposite'
    if len(set(centers.values())) != 6:
        return None, f'center colors are not six different colors: {centers}'
    to_face = {c: f for f, c in centers.items()}
    labels = {f: [to_face.get(c, '?') if c else '?' for c in colors[f]] for f in 'URFLB'}
    return labels, centers


class CubeScan5(CubeMoves):
    def look(self, label, reseat=True):
        """cube_moves' LOOK, plus a fallback: an all-white face on the white table cannot be
        detected (solved cube), so if the cube is not found right after the robot set it
        down, trust where it was set down (aimed to ~0 mm) and sample the stickers at their
        predicted positions in a fresh wrist image."""
        try:
            return super().look(label, reseat)
        except RuntimeError as e:
            if 'lost the cube' not in str(e):
                raise
        a, log = self.args, self.get_logger()
        log.warn(f'{label}: cube not detected (all-white face on the white table?); '
                 f'using where it was set down')
        R, top = self.rest[:3, :3], self.rest[:3, 3] + [0, 0, HALF_M]
        self.cube = top.copy()
        self.execute(self.plan(top, a.clearance), f'{label}: over where the cube was set down')
        time.sleep(0.5)
        shot = self.fresh_wrist_shot()
        n, right, down = (np.asarray(v, float) for v in self.axes[face_up(R, self.axes)])
        K, Tinv = shot['K'], np.linalg.inv(shot['T'])
        px = []
        for r in range(3):
            for c in range(3):
                p = top + R @ (right * (c - 1) + down * (r - 1)) * (2 * HALF_M / 3)
                q = Tinv @ np.r_[p, 1.0]
                px.append([K[0, 0] * q[0] / q[2] + K[0, 2], K[1, 1] * q[1] / q[2] + K[1, 2]])
        px = np.array(px)
        pitch = float(np.linalg.norm(px[1] - px[0]))
        self.last_shot = dict(shot, grid=(px.reshape(3, 3, 2), pitch, 9), pitch_px=pitch,
                              t=time.time())
        k = int(np.argmax(np.abs(R[2, :])))
        j = (k + 1) % 3
        self.cube_yaw = math.atan2(R[1, j], R[0, j])

    def find_tag_along_arm(self, tag_id, label):
        """Holding the cube: step the arm out until the wrist camera sees tag `tag_id`."""
        log = self.get_logger()
        self.move_arm({'joint_lift': self.args.show_lift})
        for ext in np.arange(0.05, 0.501, 0.07):
            self.move_arm({'wrist_extension': float(ext)})
            self.settle(0.5)
            pose = fixture_tag.find_fixture(self, timeout=2.5, tag_id=tag_id)
            if pose is not None:
                log.info(f'{label}: tag {tag_id} at ({pose[0][0]:+.3f}, {pose[0][1]:+.3f}, '
                         f'{pose[0][2]:+.3f}) m (arm {ext:.2f} m)')
                return pose
        return None

    def go_to_station(self):
        """Move the cube from the fixture onto the scan tag (957, flat on the table): every
        tip and set-down then happens on the open table, not down in the fixture."""
        log = self.get_logger()
        self.fixture_spot, self.fixture_z = self.spot.copy(), self.table_z
        self.pick('to the scan tag')
        pose = self.find_tag_along_arm(fixture_tag.SCAN_TAG_ID, 'scan station')
        if pose is None:
            log.warn('scan tag 957 not found; scanning in the fixture instead')
            self.place_held('back in the fixture')
            self.fixture_spot = None
            return
        c, self.tag_yaw, _ = pose
        self.spot, self.table_z = c[:2].copy(), float(c[2])
        self.seat_tag_id = fixture_tag.SCAN_TAG_ID
        self.ui.log('scanning on tag 957 beside the fixture')
        self.place_held('onto the scan tag')

    def back_to_fixture(self):
        """Carry the cube from the scan tag back into the fixture (where it was picked)."""
        log = self.get_logger()
        self.ui.step('place', 'putting the cube back in the fixture')
        self.look('back to fixture')
        self.pick('back to fixture')
        self.seat_tag_id = None                    # fixture tag (hidden under the cube)
        self.spot, self.table_z = self.fixture_spot.copy(), self.fixture_z
        self.place_held('into the fixture')
        log.info('cube is back in the fixture: ' + self.describe(self.rest[:3, :3]))

    def plan_cost(self, face):
        steps, _ = plan_reorient(self.rest[:3, :3], self.axes, face, self.tip_rotation())
        return sum(TIP_COST if s[0] == 'tip' else SPIN_COST.get(s[1], 0) for s in steps)

    def read_face(self, face, label, tries=3):
        """Read the face that is up (must be `face`): 9 colors in facelet order."""
        log = self.get_logger()
        best = None
        for k in range(tries):
            t0 = time.time()
            self.look(f'{label} read')
            ref = float(getattr(self, 'cube_yaw', 0.0) or 0.0)
            seen = CubeTopMoves.read_top(self, since=t0, ref_yaw=ref)
            if not seen:
                log.warn(f'{label}: could not read the top face (try {k + 1})')
                continue
            cols = facelets_from_view(seen, face, self.rest[:3, :3], self.axes, ref)
            n = sum(c is not None for c in cols)
            if best is None or n > best[0]:
                best = (n, cols)
            if n == 9:
                break
        if best is None:
            return [None] * 9
        cols = best[1]
        self.ui_stickers.update({f'{face}{i}': HEX[c] for i, c in enumerate(cols) if c})
        self.ui.set(stickers=dict(self.ui_stickers), status=f'read face {face}')
        shot = getattr(self, 'last_shot', None)
        if shot is not None:
            self.ui.frame(shot['frame'])
        ab = {'white': 'W', 'yellow': 'Y', 'red': 'R', 'orange': 'O', 'green': 'G',
              'blue': 'B', None: '.'}
        g = ''.join(ab[c] for c in cols)
        log.info(f'{label}: face {face} = {g[0:3]} / {g[3:6]} / {g[6:9]}  ({best[0]}/9 read)')
        return cols

    def run(self):
        a = self.args
        self.ui = MapUI(a.ui_host, a.ui_port)
        self.ui_stickers = {}
        print(f'\n  Cube scan live view: {self.ui.url}\n', flush=True)
        self.ui.step('find', 'searching for the cube')
        CubeApproach.run(self)                           # find the cube, center over it
        log = self.get_logger()
        if getattr(self, 'cube', None) is None or getattr(self, 'cube_yaw', None) is None:
            log.error('no cube pose from the approach; stopping')
            return
        self.T_bc0 = cube_pose(self.cube, self.cube_yaw)
        self.axes = face_axes(pick_front(self.T_bc0))
        self.rest = self.T_bc0.copy()
        self.spot = self.cube[:2].copy()
        self.table_z = float(self.cube[2] - 2 * HALF_M)
        self.tag_yaw = float(self.cube_yaw)
        self.head_corr, _ = load_head_correction()
        stamp = time.strftime('%Y%m%d_%H%M%S')
        self.out_dir = os.path.expanduser(f'~/ament_ws/cube_dataset/scan_{stamp}')
        os.makedirs(self.out_dir, exist_ok=True)
        log.info('scanning faces U R F L B from above; D (two tips away) will be inferred')
        if a.dry_run:
            log.info('[dry-run] nothing moved')
            return
        colors = {}
        self.ui.step('show', 'reading faces from above (U R F L B)')
        try:
            self.look('start')
            if a.scan_tag:
                self.go_to_station()
            colors['U'] = self.read_face('U', 'face 1/5')
            while len(colors) < 5:
                todo = [f for f in 'RFLB' if f not in colors]
                f = min(todo, key=self.plan_cost)
                label = f'face {len(colors) + 1}/5'
                log.info(f'--- {label}: bringing {f} up ---')
                self.bring_up(f, label)
                colors[f] = self.read_face(f, label)
        except Exception as e:
            if self.holding:
                log.error('stopping while holding the cube; setting it on the fixture')
                self.move_arm({'joint_lift': a.show_lift})
                self.put_down(self.spot, self.table_z)
                self.holding = False
            log.error(f'scan stopped: {e}')
            self.ui.set(error=f'scan stopped: {e}')
            return
        self.move_arm({'joint_lift': a.show_lift})
        if a.scan_tag and getattr(self, 'fixture_spot', None) is not None:
            try:
                self.back_to_fixture()
            except Exception as e:
                log.error(f'could not put the cube back in the fixture: {e}')
                if self.holding:
                    self.move_arm({'joint_lift': a.show_lift})
                    self.put_down(self.spot, self.table_z)
                    self.holding = False

        self.ui.step('classify', 'naming faces from the centers, inferring D')
        labels, centers = labels_from_colors(colors)
        if labels is None:
            log.error(f'cannot name the faces: {centers}')
            self.ui.set(error=f'cannot name the faces: {centers}')
            return
        log.info('centers: ' + ', '.join(f'{f}={c}' for f, c in centers.items()))
        full, note = infer_bottom(labels)
        if full is None:
            log.error(f'could not infer D: {note}')
            for f in 'URFLB':
                log.info(f'  {f}: {"".join(labels[f])}')
            self.ui.set(labels=labels, note=f'could not infer D: {note}', error='D not inferred')
            return
        state = facelet_string(full)
        valid = cube_is_valid(full)
        log.info(f'{note}; {"VALID cube" if valid else "NOT a valid cube"}')
        for f in FACES:
            g = ''.join(full[f])
            log.info(f'  {f} ({centers[f]}): {g[0:3]} {g[3:6]} {g[6:9]}')
        log.info(f'STATE (URFDLB): {state}')
        face_col = {f: HEX[c] for f, c in centers.items()}
        self.ui_stickers.update({f'D{i}': face_col[full['D'][i]] for i in range(9)})
        self.ui.set(stickers=dict(self.ui_stickers), labels=full, facelets=state,
                    counts={f: state.count(f) for f in FACES},
                    note=f'{note}; {"valid cube" if valid else "NOT a valid cube - check"}')
        self.ui.step('done', 'scan complete' if valid else 'scan complete - NOT valid')
        with open(os.path.join(self.out_dir, 'state.txt'), 'w') as fh:
            fh.write(state + '\n')
        log.info(f'saved {self.out_dir}/state.txt. Cube now: ' +
                 self.describe(self.rest[:3, :3]))


def parse_args():
    scan_tag = '--no-scan-tag' not in sys.argv
    if not scan_tag:
        sys.argv.remove('--no-scan-tag')
    if '--moves' not in sys.argv:
        sys.argv += ['--moves', 'U']                     # unused; satisfies cube_moves' parser
    a = moves_args()
    a.head_check = False
    a.scan_tag = scan_tag        # scan on tag 957 beside the fixture (--no-scan-tag: in it)
    return a


def main():
    args = parse_args()
    node = CubeScan5(args)
    try:
        node.run()
        node.stop_camera()
        if node.ui is not None and not args.dry_run:
            print(f'\n  Scan finished. Results stay on {node.ui.url} - press Ctrl+C to exit.\n',
                  flush=True)
            while True:
                time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        if node.ui is not None:
            node.ui.close()
        node.stop_camera()
        cv2.destroyAllWindows()
        if rclpy.ok():
            rclpy.shutdown()
        if hasattr(node, 'new_thread'):
            node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

#!/usr/bin/env python3
"""Hybrid cube scan: wrist camera for the top, head camera for the sides, Claude reads colors.

Usage (driver running, run-stop released, cube in its fixture with the scan orientation:
white on top, red on the left = blue facing the robot; regular terminal so
ANTHROPIC_API_KEY / ANTHROPIC_WORKSPACE_ID from ~/.bashrc are set):
    python3 cube_scan_vlm.py                      # full scan, live page on :8765
    python3 cube_scan_vlm.py --regrip always      # always regrip to see the finger-covered stickers
    python3 cube_scan_vlm.py --orient none        # don't assume the white-up / red-left orientation
    python3 cube_scan_vlm.py --bottom-ext 0.40,0.48  # extension(s) to try for the bottom view (default 0.48)
    python3 cube_scan_vlm.py --no-bottom          # infer the bottom face only (don't show it)
    python3 cube_scan_vlm.py --dry-run            # only the top face (nothing moves after the look)

Sequence:
  1. Find the cube (wrist camera). Its top face (U) is warped out of the last wrist frame
     and sent to Claude.
  2. Pick it, level the wrist, and roll F, R, B, L in turn toward the head camera. Each face
     is warped to a square crop in Kociemba order and sent to Claude in the background while
     the arm moves on. Stickers under the finger pads come back as unknown (from the fingertip
     positions and from Claude's own 'covered' answer).
  3. Solve: face letters from the centers (the known orientation, if given), then every fill
     of the unknown stickers whose bottom face (D) completes a valid cube. Usually exactly one.
     If the reads contain no valid cube, one misread sticker is searched for.
  4. Still ambiguous (or --regrip always): put the cube back, regrip it 90 deg rolled so the
     fingers sit on the other pair of faces, and re-read the faces that had covered stickers.
  5. Still ambiguous: show the bottom face to the head camera and keep the candidate it fits.
  6. Put the cube back. The 54-letter URFDLB state goes to the live page and
     cube_dataset/vlm_scan_<time>/state.txt with all crops and reads.
"""
import itertools
import json
import math
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import rclpy

import vlm_face
from cube_approach import HEAD, LIMITS, WRIST
from cube_map import (FACE_ORDER, OPPOSITE_COLOR, OUT_ROOT, PITCH_M, CubeMap,
                      bottom_candidates, cube_pose, face_axes, parse_args as map_args,
                      pick_front, project, sticker_points)
from head_face_test import HEX, face_corners_px, face_crop

# Western scheme, with white up and blue toward the robot (so red is on the left)
DEFAULT_ORIENT = ('white', 'blue')


# ---------- pure solver ----------
def scheme(up, front):
    """{face: color} of a Western-scheme cube held with `up` on top, `front` to the robot."""
    from cube_moves import face_colors
    return face_colors(up, front)


def center_colors(reads, expected=None):
    """{face: color} for all six faces, from the read centers or the known orientation.
    Returns (centers, note) or (None, reason)."""
    seen = {f: reads[f][4] for f in 'URFLB' if reads.get(f) and reads[f][4]}
    if expected:
        bad = {f: c for f, c in seen.items() if c != expected[f]}
        note = ('' if not bad else 'centers read differently from the set orientation '
                f'({", ".join(f"{f}={c}" for f, c in bad.items())}); using the orientation')
        return dict(expected), note
    if len(seen) < 5:
        return None, f'face centers not all read: {seen}'
    cols = list(seen.values())
    if len(set(cols)) != 5 or any(OPPOSITE_COLOR[c] in cols for c in (seen['U'],)) \
            or OPPOSITE_COLOR[seen['R']] != seen['L'] or OPPOSITE_COLOR[seen['F']] != seen['B']:
        return None, f'center colors are not a valid cube: {seen}'
    return dict(seen, D=OPPOSITE_COLOR[seen['U']]), ''


def to_labels(reads, centers):
    """Color reads -> face letters ('?' unknown), centers forced, D all '?'."""
    to_face = {c: f for f, c in centers.items()}
    labels = {}
    for f in 'URFLB':
        r = reads.get(f) or [None] * 9
        labels[f] = [to_face.get(c, '?') if c else '?' for c in r]
        labels[f][4] = f
    labels['D'] = ['?'] * 9
    labels['D'][4] = 'D'
    return labels


def _fills(labels, max_unknown=4):
    """Every way to fill the '?' stickers of the five visible faces (color counts <= 9)."""
    unk = [(f, i) for f in 'URFLB' for i in range(9) if labels[f][i] == '?']
    if len(unk) > max_unknown:
        return unk, []
    counts = {f: sum(labels[g].count(f) for g in 'URFLB') for f in FACE_ORDER}
    out = []
    for combo in itertools.product(FACE_ORDER, repeat=len(unk)):
        c = dict(counts)
        ok = True
        for x in combo:
            c[x] += 1
            ok &= c[x] <= 9
        if not ok:
            continue
        L = {f: list(v) for f, v in labels.items()}
        for (f, i), x in zip(unk, combo):
            L[f][i] = x
        out.append(L)
    return unk, out


def candidates(labels, max_unknown=4):
    """All full valid states (facelet strings) matching the five visible faces' reads."""
    unk, fills = _fills(labels, max_unknown)
    states = []
    for L in fills:
        for full in bottom_candidates(L)[0]:
            s = ''.join(''.join(full[f]) for f in FACE_ORDER)
            if s not in states:
                states.append(s)
    return unk, states


def solve(labels, max_unknown=4):
    """(states, note). If the reads fit no cube, try every single-sticker correction."""
    unk, states = candidates(labels, max_unknown)
    if len(unk) > max_unknown:
        return [], f'{len(unk)} stickers unknown - too many to search'
    note = f'{len(unk)} unknown sticker(s), {len(states)} valid cube(s)'
    if states:
        return states, note
    fixes = []
    for f in 'URFLB':
        for i in range(9):
            if i == 4 or labels[f][i] == '?':
                continue
            for x in FACE_ORDER:
                if x == labels[f][i]:
                    continue
                L = {g: list(v) for g, v in labels.items()}
                L[f][i] = x
                for s in candidates(L, max_unknown)[1]:
                    fixes.append((s, f'{f}{i + 1} {labels[f][i]}->{x}'))
    if not fixes:
        return [], note + '; no single-sticker correction fits either'
    states = list(dict.fromkeys(s for s, _ in fixes))
    why = sorted({w for _, w in fixes})
    return states, note + f'; reads fit no cube, assuming one misread ({", ".join(why)})'


def pick_by_bottom(states, d_letters):
    """The state whose D face agrees most with a (partial) bottom read."""
    score = lambda s: sum(1 for i, x in enumerate(d_letters) if x and s[27 + i] == x)
    best = max(states, key=score)
    return best, score(best)


# ---------- locating the bottom face in the head image ----------
def match_grid(found, pred):
    """Reorder a detected 3x3 grid (found[3, 3, 2], any of 4 rotations) to line up with the
    predicted one (pred[3, 3, 2], Kociemba order). Returns (grid, shift of the center)."""
    t = found[1, 1] - pred[1, 1]
    best = min((np.rot90(found, k, axes=(0, 1)) for k in range(4)),
               key=lambda g: float(np.nansum(np.linalg.norm(g - (pred + t), axis=2))))
    return best, t


def _depth_at(depth_mm, K, Kd, px):
    """Depth (m) at color pixels px[N, 2] (median of a small patch; NaN if none)."""
    sx, sy = Kd[0, 0] / K[0, 0], Kd[1, 1] / K[1, 1]
    h, w = depth_mm.shape
    out = []
    for u, v in px:
        du, dv = int(Kd[0, 2] + (u - K[0, 2]) * sx), int(Kd[1, 2] + (v - K[1, 2]) * sy)
        patch = depth_mm[max(dv - 3, 0):dv + 4, max(du - 3, 0):du + 4]
        patch = patch[patch > 0] if 0 <= du < w and 0 <= dv < h else patch[:0]
        out.append(np.median(patch) / 1000.0 if patch.size else np.nan)
    return np.array(out)


def choose_lattice(grid, stickers, depth_mm=None, K=None, Kd=None):
    """The detector fits a 3x3 lattice to the stickers it found; when a row or column is
    missing it can put the lattice one sticker off the face (a row of background). Try the
    lattice shifted by -1/0/+1 sticker each way: keep the placements that cover the most
    detected stickers, then prefer the one whose cells are all at the face's depth (the
    background is far behind). Returns (grid, note)."""
    a = (grid[0, 2] - grid[0, 0]) / 2.0            # one column step
    b = (grid[2, 0] - grid[0, 0]) / 2.0            # one row step
    pitch = float(np.linalg.norm(a))
    pts = np.array([st[1] for st in stickers], float).reshape(-1, 2)
    cands = []
    for i in (-1, 0, 1):
        for j in (-1, 0, 1):
            g = grid + i * b + j * a
            cover = sum(1 for p in pts if np.min(np.linalg.norm(g.reshape(-1, 2) - p, axis=1))
                        < 0.4 * pitch)
            cands.append((cover, -(abs(i) + abs(j)), g, (i, j)))
    top = max(c[0] for c in cands)
    best = [c for c in cands if c[0] == top]
    note = f'{top} stickers'
    if len(best) > 1 and depth_mm is not None and len(pts):
        z_face = np.nanmedian(_depth_at(depth_mm, K, Kd, pts))

        def at_face(c):
            z = _depth_at(depth_mm, K, Kd, c[2].reshape(-1, 2))
            return int(np.sum(np.abs(z - z_face) < 0.03))
        scored = [(at_face(c), c) for c in best]
        m = max(x for x, _ in scored)
        best = [c for x, c in scored if x == m]
        note += f', {m}/9 cells at the face depth ({z_face:.2f} m)'
    pick = max(best, key=lambda c: c[1])           # fewest shifts on a tie
    if pick[3] != (0, 0):
        note += f', lattice moved {pick[3]} stickers'
    return pick[2], note


def locate_face_grid(bgr, pred, pitch_px, max_shift=4.0, depth_mm=None, K=None, Kd=None):
    """Find the 3x3 sticker grid in the image near its TF projection pred[3, 3, 2].
    Returns (grid[3, 3, 2] in Kociemba order, shift px, note) or (None, None, reason)."""
    import cube_contour as cc
    h, w = bgr.shape[:2]
    pad = (max_shift + 1.5) * pitch_px
    x0, y0 = int(max(np.nanmin(pred[..., 0]) - pad, 0)), int(max(np.nanmin(pred[..., 1]) - pad, 0))
    x1, y1 = int(min(np.nanmax(pred[..., 0]) + pad, w)), int(min(np.nanmax(pred[..., 1]) + pad, h))
    if x1 - x0 < 20 or y1 - y0 < 20:
        return None, None, 'outside the image'
    area = pitch_px ** 2
    out = cc.find_face(bgr[y0:y1, x0:x1], (40, 120, 0.25 * area, 2.5 * area))
    g = out[3]
    if g is None:
        return None, None, 'no sticker grid'
    centers, pitch, _ = g
    centers = np.asarray(centers, float).reshape(3, 3, 2) + [x0, y0]
    if not 0.55 < pitch / pitch_px < 1.8 or not np.all(np.isfinite(centers)):
        return None, None, 'grid of the wrong size'
    stickers = [(None, np.asarray(st[1], float) + [x0, y0]) for st in out[2]]
    centers, note = choose_lattice(centers, stickers, depth_mm, K, Kd)
    grid, t = match_grid(centers, pred)
    if np.linalg.norm(t) > max_shift * pitch_px:
        return None, None, 'grid too far from the projection'
    return grid, t, note


def depth_image(dmsg):
    """uint16 depth (mm) from a ROS Image, or None."""
    if dmsg is None or dmsg.encoding not in ('16UC1', 'mono16'):
        return None
    return np.frombuffer(dmsg.data, np.uint16).reshape(dmsg.height, dmsg.width)


def nearest_face_shift(depth_mm, K, Kd, corners_px, z_pred, band_m=0.02, search=1.6):
    """Pixel shift (color image) that moves the projected bottom face onto the surface seen
    nearest the camera around it - the face pointed at the camera is the cube's closest part.

    depth_mm: depth image (may differ in size from color; Kd = its intrinsics, same optical
    center). corners_px: projected face corners (color px). z_pred: predicted face distance
    (m). Searches a window `search` face-widths around the projection. Returns (shift, info)
    or (None, reason)."""
    if depth_mm is None:
        return None, 'no depth image'
    c = corners_px.mean(axis=0)
    side = float(np.linalg.norm(corners_px[1] - corners_px[0]))
    sx, sy = Kd[0, 0] / K[0, 0], Kd[1, 1] / K[1, 1]
    to_d = lambda p: np.array([Kd[0, 2] + (p[0] - K[0, 2]) * sx, Kd[1, 2] + (p[1] - K[1, 2]) * sy])
    cd = to_d(c)
    r = search * side * sx
    h, w = depth_mm.shape
    x0, x1 = int(max(cd[0] - r, 0)), int(min(cd[0] + r, w))
    y0, y1 = int(max(cd[1] - r, 0)), int(min(cd[1] + r, h))
    if x1 - x0 < 5 or y1 - y0 < 5:
        return None, 'face projects outside the depth image'
    z = depth_mm[y0:y1, x0:x1].astype(float) / 1000.0
    ok = (z > 0.1) & (z > z_pred - 0.10) & (z < z_pred + 0.10)
    if ok.sum() < 30:
        return None, 'no depth near the predicted face'
    zmin = float(np.percentile(z[ok], 2))
    mask = (ok & (z < zmin + band_m)).astype(np.uint8)
    n, lab, stats, cents = cv2.connectedComponentsWithStats(mask, 8)
    if n < 2:
        return None, 'no near surface'
    k = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
    area = stats[k, cv2.CC_STAT_AREA]
    if area < 0.15 * (side * sx) ** 2:
        return None, f'near surface too small ({area} px)'
    u, v = cents[k] + [x0, y0]
    found = np.array([K[0, 2] + (u - Kd[0, 2]) / sx, K[1, 2] + (v - Kd[1, 2]) / sy])
    shift = found - c
    if np.linalg.norm(shift) > search * side:
        return None, 'near surface too far from the projection'
    return shift, f'nearest surface at {zmin:.3f} m (predicted {z_pred:.3f}), {area} px'


# ---------- robot ----------
class CubeScanVLM(CubeMap):
    def run(self):
        super().run()
        if self.args.dry_run and getattr(self, 'last_shot', None) is not None:
            T_bc = cube_pose(self.cube, self.cube_yaw)
            axes = face_axes(pick_front(T_bc))
            out_dir = self._out_dir()
            fut = self._read_top(T_bc, axes, out_dir)
            if fut is not None:
                r = fut.result()
                self.get_logger().info(f'[dry-run] Claude top face: {vlm_face._abbr(r)}')

    def _out_dir(self):
        if not getattr(self, 'out_dir', None):
            self.out_dir = os.path.join(OUT_ROOT, 'vlm_scan_' + time.strftime('%Y%m%d_%H%M%S'))
            os.makedirs(self.out_dir, exist_ok=True)
        return self.out_dir

    def _submit(self, face, crop, covered):
        if not hasattr(self, 'pool'):
            self.pool = ThreadPoolExecutor(max_workers=4)
            self.client = vlm_face.make_client()
        log = self.get_logger()

        def job():
            t0 = time.time()
            r = vlm_face.read_face(crop, self.client, covered=covered)
            log.info(f'  Claude {face}: {vlm_face._abbr(r)} ({time.time() - t0:.1f} s)')
            self._show_face(face, r)
            return r
        return self.pool.submit(job)

    def _show_face(self, face, rows):
        flat = [x for row in rows for x in row]
        st = dict(self.ui.state.get('stickers', {}))
        for i, c in enumerate(flat):
            st.pop(f'{face}{i}', None)
            if c:
                st[f'{face}{i}'] = HEX[c]
        hidden = set(self.ui.state.get('hidden', []))
        hidden |= {f'{face}{i}' for i, c in enumerate(flat) if not c}
        hidden -= {f'{face}{i}' for i, c in enumerate(flat) if c}
        self.ui.set(stickers=st, hidden=sorted(hidden))

    def _read_top(self, T_bc, axes, out_dir):
        shot = self.last_shot
        crop = face_crop(shot['frame'], shot['K'], shot['T'], T_bc, axes, 'U')
        if crop is None:
            self.get_logger().warn('top face is not in the wrist frame')
            return None
        cv2.imwrite(os.path.join(out_dir, 'crop_U.png'), crop)
        return self._submit('U', crop, covered=False)

    def _show_pose(self, T_grip_cube):
        a = self.args
        self.move_arm({'joint_lift': a.show_lift})
        self.move_arm({'wrist_extension': max(a.show_ext, a.min_ext)})
        self.move_arm({'joint_wrist_pitch': 0.0})
        self.move_arm({'joint_wrist_yaw': a.side_yaw})
        self.aim_head(self.cube_now(T_grip_cube)[:3, 3])
        self.align_axis_across_head(T_grip_cube)

    def _read_side(self, face, axes, points, T_grip_cube, tag=''):
        """Point `face` at the head camera, crop it, submit to Claude.
        Returns (future, finger-covered sticker indices) or None."""
        log = self.get_logger()
        left = self.point_face_at_head(face, axes, T_grip_cube)
        self.settle(0.6)
        T_cube = self.cube_now(T_grip_cube)
        self.aim_head(T_cube[:3, 3])
        self.settle(0.5)
        msgs = self.head_frame()
        bgr = self.to_bgr(msgs['color'])
        info = msgs['info']
        K = np.array(info.k).reshape(3, 3)
        crop = face_crop(bgr, K, self.head_cam(info.header.frame_id), T_cube, axes, face)
        if crop is None:
            log.warn(f'face {face}: not in front of the head camera')
            return None
        tips = [self.tf(f'link_gripper_fingertip_{s}')[:3, 3] for s in ('left', 'right')]
        p_base = (T_cube @ np.c_[points[face], np.ones(9)].T).T[:, :3]
        under = {i for i in range(9) if any(np.linalg.norm(p_base[i] - q) < 0.016 for q in tips)}
        # On a squeezed face the pad covers the sticker nearest the fingertip, even when
        # the fingertip frame itself sits more than 16 mm from that sticker's center.
        grip = (tips[1] - tips[0]) / np.linalg.norm(tips[1] - tips[0])
        n = T_cube[:3, :3] @ np.asarray(axes[face][0], float)
        if abs(n @ grip) > 0.7:
            d = [min(np.linalg.norm(p_base[i] - q) for q in tips) for i in range(9)]
            under.add(int(np.argmin(d)))
            self.get_logger().info(f'face {face}: fingertip {min(d) * 1000:.0f} mm from '
                                   f'sticker {int(np.argmin(d)) + 1}')
        log.info(f'face {face}{tag}: pointed {left:+.1f} deg off the head camera'
                 + (f', fingers over stickers {sorted(i + 1 for i in under)}' if under else ''))
        cv2.imwrite(os.path.join(self.out_dir, f'crop_{face}{tag}.png'), crop)
        cv2.imwrite(os.path.join(self.out_dir, f'head_{face}{tag}.png'), bgr)
        view = cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE)            # head camera is sideways
        hh = min(view.shape[0], crop.shape[0])
        view[:hh, -crop.shape[1]:] = crop[:hh]
        self.ui.frame(view)
        return self._submit(face, crop, covered=True), under

    def _regrip(self, grasp, T_bc0):
        """Put the cube back and grip it again with the fingers on the other two faces."""
        a, log = self.args, self.get_logger()
        log.info('regripping 90 deg rolled to uncover the finger stickers')
        self.ui.step('pick', 'regripping on the other two faces')
        self.move_arm({'joint_wrist_yaw': 0.0})
        self.move_arm({'joint_wrist_pitch': grasp['joint_wrist_pitch'],
                       'joint_wrist_roll': grasp['joint_wrist_roll']})
        self.move_arm({'wrist_extension': grasp['wrist_extension']})
        self.move_arm({'joint_lift': grasp['joint_lift']})
        self.settle(0.5)
        self.move_arm({'joint_gripper_finger_left': a.open})
        self.settle(0.8)
        self.move_arm({'joint_lift': grasp['joint_lift'] + 0.03})
        lo, hi = LIMITS['joint_wrist_roll']
        r0 = grasp['joint_wrist_roll']
        roll = min((r for r in (r0 + math.pi / 2, r0 - math.pi / 2) if lo <= r <= hi),
                   key=abs, default=None)
        if roll is None:
            raise RuntimeError('no room in the wrist roll for a 90 deg regrip')
        self.move_arm({'joint_wrist_roll': roll})
        self.settle(0.4)
        self.move_arm({'joint_lift': grasp['joint_lift']})
        self.move_arm({'joint_gripper_finger_left': a.close})
        self.settle(1.0)
        grasp['joint_wrist_roll'] = roll            # place_back uses the new grip
        T_grip_cube = np.linalg.inv(self.tf('link_grasp_center')) @ T_bc0
        self.move_arm({'joint_lift': grasp['joint_lift'] + 0.10})
        self._show_pose(T_grip_cube)
        return T_grip_cube

    def _read_bottom(self, axes, T_grip_cube, to_face):
        log = self.get_logger()
        pose = self.bottom_pose()
        if pose is None:
            log.warn('could not find a wrist pose that shows the bottom face')
            return None
        self.move_arm(pose)
        self.settle(0.4)
        # The head camera looks down on the cube and the wrist tilts the bottom face up only
        # ~24 deg, so the face is seen steeply. Holding the cube farther out flattens the
        # line of sight: try longer extensions until the face points within 8 deg.
        best = None
        for ext in self.args.bottom_exts:
            ext = float(np.clip(max(ext, self.args.min_ext), *LIMITS['wrist_extension']))
            if best is not None and ext <= best[1] + 1e-3:
                continue
            self.move_arm({'wrist_extension': ext})
            self.settle(0.4)
            left = self.aim_bottom_at_head(axes, T_grip_cube)
            log.info(f'face D at extension {ext:.2f} m: {left:.1f} deg off the head camera')
            if best is None or left < best[0]:
                best = (left, ext, self.joint('joint_wrist_yaw'), self.joint('joint_wrist_pitch'))
            if left < 8.0:
                break
        left, ext, yaw, pitch = best
        if abs(self.joint('wrist_extension') - ext) > 0.005:
            self.move_arm({'wrist_extension': ext})
            self.move_arm({'joint_wrist_yaw': yaw, 'joint_wrist_pitch': pitch})
            self.settle(0.4)
        log.info(f'face D pointed {left:.1f} deg off the head camera (extension {ext:.2f} m)')
        T_cube = self.cube_now(T_grip_cube)
        self.aim_head(T_cube[:3, 3])
        self.settle(0.5)
        msgs = self.head_frame()
        info = msgs['info']
        bgr = self.to_bgr(msgs['color'])
        cv2.imwrite(os.path.join(self.out_dir, 'head_D.png'), bgr)
        K = np.array(info.k).reshape(3, 3)
        T_cam = self.head_cam(info.header.frame_id)
        corners = face_corners_px(K, T_cam, T_cube, axes, 'D', margin=0.0)
        if corners is None:
            return None
        # TF misses the bottom face by a few cm at this head angle: find it in the image.
        # 1) the sticker grid near the projection, 2) the nearest surface in depth.
        p_cam = (np.linalg.inv(T_cam) @ T_cube @ np.c_[sticker_points(axes)['D'], np.ones(9)].T).T
        pred = project(p_cam[:, :3], K).reshape(3, 3, 2)
        pitch_px = PITCH_M * K[0, 0] / float(np.median(p_cam[:, 2]))
        dinfo = msgs.get('depth_info')
        Kd = np.array(dinfo.k).reshape(3, 3) if dinfo is not None else K
        dimg = depth_image(msgs.get('depth'))
        if dimg is not None:                       # 16-bit PNG, mm, for offline checks
            cv2.imwrite(os.path.join(self.out_dir, 'head_D_depth.png'), dimg)
        else:
            log.warn('no head depth image (the grid placement cannot be checked by depth)')
        grid, shift, why = locate_face_grid(bgr, pred, pitch_px, depth_mm=dimg, K=K, Kd=Kd)
        why = f'sticker grid: {why}'
        if shift is None:
            shift, why = nearest_face_shift(dimg, K, Kd, corners,
                                            float(np.median(p_cam[:, 2])))
            why = f'depth: {why}'
        if shift is None:
            log.warn(f'bottom face not found in the image ({why}); using the TF projection')
        else:
            log.info(f'bottom face found by {why}: shift {shift[0]:+.0f},{shift[1]:+.0f} px'
                     f' ({np.linalg.norm(shift) / pitch_px:.1f} stickers)')
        view = bgr.copy()
        cv2.polylines(view, [corners.astype(np.int32)], True, (0, 0, 255), 2)       # TF guess
        if shift is not None:
            cv2.polylines(view, [(corners + shift).astype(np.int32)], True, (0, 255, 0), 2)
        if grid is not None:
            for u, v in grid.reshape(-1, 2):
                cv2.circle(view, (int(u), int(v)), 6, (0, 255, 0), 2)
        cv2.imwrite(os.path.join(self.out_dir, 'head_D_located.png'), view)
        if grid is not None:                       # the detected grid itself: exact warp
            crop = vlm_face.straighten(bgr, grid, margin=0.10)
        else:
            crop = face_crop(bgr, K, T_cam, T_cube, axes, 'D', margin=0.15, shift=shift)
        if crop is None:
            return None
        cv2.imwrite(os.path.join(self.out_dir, 'crop_D.png'), crop)
        r = self._submit('D', crop, covered=True).result()
        return [to_face.get(c) if c else None for row in r for c in row]

    def show_and_classify(self, samples, axes, points, T_grip_cube, roll_g, out_dir):
        a, log = self.args, self.get_logger()
        self.out_dir = out_dir
        fut_u = self._read_top(self.T_bc0, axes, out_dir)
        self.ui.step('show', 'starting the head camera')
        self.stop_camera('none')                   # unsubscribe the wrist camera, keep it on
        self.start_camera(HEAD)
        log.info('waiting for the head camera (first frame can take ~10 s)')
        self.head_frame()
        self._show_pose(T_grip_cube)
        futs, under = {}, {}
        for face in 'FRBL':
            got = self._read_side(face, axes, points, T_grip_cube)
            if got:
                futs[face], under[face] = got

        def collect():
            reads = {'U': fut_u.result() if fut_u else None}
            for f, fu in futs.items():
                try:
                    rows = fu.result()
                except Exception as e:
                    log.error(f'face {f}: Claude failed: {e}')
                    continue
                flat = [x for row in rows for x in row]
                for i in under.get(f, ()):
                    flat[i] = None                 # under a finger: don't trust the guess
                reads[f] = flat
            if reads['U'] is not None:
                reads['U'] = [x for row in reads['U'] for x in row]
            return reads

        self.ui.step('classify', 'Claude is reading the faces')
        reads = collect()
        expected = scheme(*a.orient) if a.orient else None
        centers, cnote = center_colors(reads, expected)
        if centers is None:
            log.error(cnote)
            self.ui.set(note=f'scan failed: {cnote}')
            return self._finish(reads, None, cnote)
        if cnote:
            log.warn(cnote)
        self.centers = centers
        labels = to_labels(reads, centers)
        states, note = solve(labels)
        log.info(f'solve: {note}')

        to_face = {c: f for f, c in centers.items()}
        d = None
        if a.read_bottom:                          # show the bottom face too, before any regrip
            self.ui.step('show', 'showing the bottom face')
            d = self._read_bottom(axes, T_grip_cube, to_face)
            if d is None:
                log.warn('bottom face could not be read; relying on the other five')

        def choose(states, note):
            """Narrow the candidates with the bottom read (keep the best fit only if unique)."""
            if not d or not states:
                return states, note
            known = sum(1 for x in d if x)
            scores = [sum(1 for i, x in enumerate(d) if x and s[27 + i] == x) for s in states]
            top = max(scores)
            best = [s for s, sc in zip(states, scores) if sc == top]
            if len(states) == 1:
                note += f'; bottom read agrees {top}/{known}'
                if top < known - 1:
                    log.warn(f'bottom read disagrees with the inferred bottom on '
                             f'{known - top} stickers - check the reads')
            elif len(best) == 1:
                note += f'; bottom read picked 1 of {len(states)} ({top}/{known} agree)'
            else:
                note += f'; bottom read leaves {len(best)} of {len(states)}'
            return best, note

        states, note = choose(states, note)
        covered = {f: sorted(i for i in range(9) if labels[f][i] == '?') for f in 'RFLB'}
        covered = {f: v for f, v in covered.items() if v}
        if covered and (a.regrip == 'always' or (a.regrip == 'auto' and len(states) != 1)):
            T_grip_cube = self._regrip(self.grasp_pose, self.T_bc0)
            for f in covered:
                got = self._read_side(f, axes, points, T_grip_cube, tag='_regrip')
                if not got:
                    continue
                fu, und = got
                try:
                    flat = [x for row in fu.result() for x in row]
                except Exception as e:
                    log.error(f'face {f}: Claude failed: {e}')
                    continue
                for i in covered[f]:
                    if i not in und and flat[i]:
                        reads[f][i] = flat[i]
            labels = to_labels(reads, centers)
            states, note = solve(labels)
            log.info(f'solve after regrip: {note}')
            states, note = choose(states, note)

        if len(states) > 1 and d is None:
            log.info(f'{len(states)} possible cubes; reading the bottom face to choose')
            d = self._read_bottom(axes, T_grip_cube, to_face)
            states, note = choose(states, note)
        reads['D'] = d
        state = states[0] if len(states) == 1 else None
        return self._finish(reads, state, (cnote + '; ' if cnote else '') + note)

    def _finish(self, reads, state, note):
        log = self.get_logger()
        self.stop_camera('none')
        self.start_camera(WRIST)
        with open(os.path.join(self.out_dir, 'reads.json'), 'w') as fh:
            json.dump({'reads': reads, 'state': state, 'note': note}, fh, indent=1)
        if state is None:
            log.error(f'no unique cube state: {note}')
            self.ui.set(note=f'no unique state: {note}')
            return
        with open(os.path.join(self.out_dir, 'state.txt'), 'w') as fh:
            fh.write(state + '\n')
        log.info(f'facelets (URFDLB): {state}')
        for k, f in enumerate(FACE_ORDER):
            g = state[9 * k:9 * k + 9]
            log.info(f'  {f}: {g[0:3]} {g[3:6]} {g[6:9]}')
        col = self.centers
        self.ui.set(facelets=state, note=note, hidden=[],
                    stickers={f'{f}{i}': HEX[col[state[9 * k + i]]]
                              for k, f in enumerate(FACE_ORDER) for i in range(9)
                              if state[9 * k + i] in col},
                    counts={f: state.count(f) for f in FACE_ORDER})
        log.info(f'crops, reads and state saved in {self.out_dir}')


def main():
    own = {'--regrip': 'auto', '--orient': ','.join(DEFAULT_ORIENT), '--bottom-ext': '0.48'}
    for k in own:
        if k in sys.argv:
            i = sys.argv.index(k)
            own[k] = sys.argv[i + 1]
            del sys.argv[i:i + 2]
    no_bottom = '--no-bottom' in sys.argv
    if no_bottom:
        sys.argv.remove('--no-bottom')
    args = map_args()
    args.read_bottom = not no_bottom               # read D too (default here), not just infer it
    args.bottom_exts = [float(x) for x in own['--bottom-ext'].split(',')]
    args.regrip = own['--regrip']
    if args.regrip not in ('auto', 'always', 'never'):
        sys.exit('--regrip must be auto, always or never')
    args.orient = (None if own['--orient'] == 'none'
                   else tuple(x.strip().lower() for x in own['--orient'].split(',')))
    node = CubeScanVLM(args)
    try:
        node.run()
        node.stop_camera()
        if node.ui is not None:
            print(f'\n  Done. Results stay on {node.ui.url} - Ctrl+C to exit.\n', flush=True)
            while True:
                time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        node.stop_camera()
        if hasattr(node, 'pool'):
            node.pool.shutdown(wait=False)
        if node.ui is not None:
            node.ui.close()
        if rclpy.ok():
            rclpy.shutdown()
        if hasattr(node, 'new_thread'):
            node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

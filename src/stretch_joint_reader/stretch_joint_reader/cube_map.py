#!/usr/bin/env python3
"""Map the Rubik's cube's starting state: pick it up, show it to the head camera, put it back.

Usage (Stretch driver running, run-stop released; regular terminal for the window):
    python3 cube_map.py               # find, pick, scan all faces, place back
    python3 cube_map.py --dry-run     # only find the cube and plan; nothing moves

Sequence (the drive base never moves; only lift, arm, wrist, gripper, head):
  1. FIND (cube_approach.py): search along the arm for the cube, approach to 8 cm above.
     The last wrist-camera look also gives the TOP face (U) colors.
  2. PICK: roll the fingers flat to the faces, grip the upper part, lift.
  3. SHOW: lift to max height, then
       - 4 wrist rolls 90 deg apart, wrist pointing down: each side face turns to the head
       - wrist level and yawed toward the head: the bottom face (D)
     The head camera re-aims at the cube for every pose.
  4. SAMPLE: the cube is rigid in the gripper, so all 54 sticker centers are known in 3D.
     They are projected through TF into the head image and sampled there (no 2D detector
     needed, and every face's orientation comes for free). Stickers under the fingertips
     are skipped.
  5. CLASSIFY: each sticker gets the face whose CENTER color is closest (brightness-
     independent chromaticity, as in cube_scanner.py). Unseen stickers are filled in by
     counting (each color appears 9 times) when that is unambiguous.
  6. PLACE BACK: return to the exact grasp pose, open, back off.

Output: the 54-letter facelet string in URFDLB order (Kociemba solver input), the six
faces printed as 3x3 grids, and the head-camera images with the sampled points in
~/ament_ws/cube_dataset/map_<time>/ (gitignored).

Face naming: U = up, F = the side face pointing most toward the robot, R = right of F
seen from the front, etc. Faces are read as in the Kociemba convention.
"""
import json
import math
import os
import sys
import time

import cv2
import numpy as np
import rclpy

import cube_contour as cc
from cube_approach import HEAD, LIMITS, build_parser, find_cube_blob
from cube_map_ui import MapUI
from cube_twist import CubeTwist

CUBE_M = 0.057
HALF_M = CUBE_M / 2
PITCH_M = CUBE_M / 3
FACE_ORDER = 'URFDLB'
OUT_ROOT = os.path.expanduser('~/ament_ws/cube_dataset')
# Written by cube_calib.py: fixed correction of the head camera pose in its optical frame.
CORRECTION_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               'config', 'head_camera_correction.json')


def load_head_correction():
    """4x4 head-camera correction from cube_calib.py, or identity if there is none."""
    try:
        with open(CORRECTION_PATH) as fh:
            return np.array(json.load(fh)['T_corr'], float), CORRECTION_PATH
    except (OSError, KeyError, ValueError):
        return np.eye(4), None


# ---------- cube geometry (pure functions) ----------
def rot_z(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1.0]])


def cube_pose(top_center, yaw):
    """4x4 base_link pose of the cube: origin at its center, z up, x along a face normal."""
    T = np.eye(4)
    T[:3, :3] = rot_z(yaw)
    T[:3, 3] = np.asarray(top_center, float) - [0, 0, HALF_M]
    return T


def face_axes(front):
    """{face: (normal, right, down)} in the cube frame for a horizontal unit F normal.

    Kociemba reading order: U seen from above with F at the bottom; F/R/B/L seen from
    outside with U up; D seen from below with F at the top.
    """
    U = np.array([0, 0, 1.0])
    F = np.asarray(front, float)
    R = np.cross(U, F)                             # right of F when facing it, U up
    B, L, D = -F, -R, -U
    return {'U': (U, R, F), 'F': (F, R, D), 'R': (R, B, D),
            'B': (B, L, D), 'L': (L, F, D), 'D': (D, R, B)}


def sticker_points(axes):
    """{face: (9, 3) sticker centers in the cube frame, row-major}."""
    out = {}
    for f, (n, right, down) in axes.items():
        out[f] = np.array([n * HALF_M + right * (c - 1) * PITCH_M + down * (r - 1) * PITCH_M
                           for r in range(3) for c in range(3)])
    return out


def pick_front(T_base_cube):
    """Cube-frame +-x/+-y axis whose base direction points most toward the robot."""
    to_robot = -T_base_cube[:2, 3]
    to_robot /= max(np.linalg.norm(to_robot), 1e-9)
    cands = [np.array(v, float) for v in ([1, 0, 0], [-1, 0, 0], [0, 1, 0], [0, -1, 0])]
    return max(cands, key=lambda v: (T_base_cube[:3, :3] @ v)[:2] @ to_robot)


def project(points_cam, K):
    """(N, 3) camera-frame points -> (N, 2) pixels (NaN behind the camera)."""
    p = np.asarray(points_cam, float)
    uv = (K @ p.T).T
    with np.errstate(divide='ignore', invalid='ignore'):
        px = uv[:, :2] / uv[:, 2:3]
    px[p[:, 2] <= 0.01] = np.nan
    return px


def sample_patch(bgr, u, v, r):
    h, w = bgr.shape[:2]
    if not (np.isfinite(u) and np.isfinite(v)) or not (r <= u < w - r and r <= v < h - r):
        return None
    patch = bgr[int(v) - r:int(v) + r + 1, int(u) - r:int(u) + r + 1].reshape(-1, 3)
    return np.median(patch, axis=0)


def chromaticity(bgr):
    rgb = np.asarray(bgr, float)[..., ::-1]
    return rgb[..., :2] / np.maximum(rgb.sum(axis=-1, keepdims=True), 1.0)


# Edge pieces in Kociemba facelet numbering (1-indexed), for resolving hidden stickers.
EDGES = [[('U', 6), ('R', 2)], [('U', 8), ('F', 2)], [('U', 4), ('L', 2)], [('U', 2), ('B', 2)],
         [('D', 6), ('R', 8)], [('D', 2), ('F', 8)], [('D', 4), ('L', 8)], [('D', 8), ('B', 8)],
         [('F', 6), ('R', 4)], [('F', 4), ('L', 6)], [('B', 6), ('L', 4)], [('B', 4), ('R', 6)]]
OPPOSITE = {'U': 'D', 'D': 'U', 'R': 'L', 'L': 'R', 'F': 'B', 'B': 'F'}


def edges_valid(labels):
    """True if every fully known edge has two different, non-opposite colors and no edge
    color pair appears twice."""
    seen = set()
    for (f1, i1), (f2, i2) in EDGES:
        a, b = labels[f1][i1 - 1], labels[f2][i2 - 1]
        if '?' in (a, b):
            continue
        if a == b or OPPOSITE[a] == b or frozenset((a, b)) in seen:
            return False
        seen.add(frozenset((a, b)))
    return True


def classify(samples):
    """samples: {face: list of 9 BGR (or None)}. Returns ({face: list of 9 letters}, note).

    Each sticker gets the face whose center sticker has the nearest chromaticity.
    Unseen stickers ('?') are filled in by counting when only one color can be missing.
    """
    refs = {f: samples[f][4] for f in FACE_ORDER if samples.get(f) and samples[f][4] is not None}
    if len(refs) < 6:
        missing = [f for f in FACE_ORDER if f not in refs]
        return None, f'face center not seen for {"".join(missing)}'
    letters = list(refs)
    ref_c = np.array([chromaticity(refs[f]) for f in letters])
    labels = {}
    for f in FACE_ORDER:
        row = []
        for s in samples[f]:
            if s is None:
                row.append('?')
            else:
                d = np.linalg.norm(ref_c - chromaticity(s), axis=1)
                row.append(letters[int(d.argmin())])
        labels[f] = row
    flat = ''.join(''.join(labels[f]) for f in FACE_ORDER)
    deficit = {f: 9 - flat.count(f) for f in FACE_ORDER}
    unknown = flat.count('?')
    note = ''
    if unknown:
        short = [f for f in FACE_ORDER if deficit[f] > 0]
        if len(short) == 1 and deficit[short[0]] == unknown:
            for f in FACE_ORDER:
                labels[f] = [short[0] if x == '?' else x for x in labels[f]]
            note = f'filled {unknown} hidden sticker(s) with {short[0]} by counting'
        else:
            # try every assignment that fixes the counts; keep it if exactly one gives
            # valid edge pieces (the hidden stickers sit on edges under the fingertips)
            from itertools import permutations
            pool = ''.join(f * deficit[f] for f in short)
            spots = [(f, i) for f in FACE_ORDER for i in range(9) if labels[f][i] == '?']
            good = set()
            if len(pool) == len(spots) <= 6:
                for combo in set(permutations(pool)):
                    trial = {f: list(labels[f]) for f in FACE_ORDER}
                    for (f, i), c in zip(spots, combo):
                        trial[f][i] = c
                    if edges_valid(trial):
                        good.add(combo)
            if len(good) == 1:
                for (f, i), c in zip(spots, good.pop()):
                    labels[f][i] = c
                note = f'filled {unknown} hidden stickers from the counts + edge-piece rules'
            else:
                note = (f'{unknown} hidden sticker(s) left as ? (could be {short}; '
                        f'{len(good)} valid assignments)')
    return labels, note


def classify_by_names(samples, weights):
    """Label stickers via the six standard colors instead of face-center distances.

    Each sticker gets a color name (nearest_cube_color); each face center's name says
    which face that color belongs to. If two centers share a name, the less trusted one
    (lower weight) takes the one color no center claimed. Returns (labels, note) or
    (None, reason) to fall back to classify().
    """
    if any(samples.get(f) is None or samples[f][4] is None for f in FACE_ORDER):
        return None, 'face center missing'
    names = {f: nearest_cube_color(samples[f][4]) for f in FACE_ORDER}
    by_name = {}
    for f in sorted(FACE_ORDER, key=lambda f: -weights.get(f, 0.0)):   # most trusted first
        by_name.setdefault(names[f], f)
    unclaimed = [n for n in PALETTE if n not in by_name]
    losers = [f for f in FACE_ORDER if by_name.get(names[f]) != f]
    if len(losers) != len(unclaimed):
        return None, f'center colors {names} do not give 6 distinct colors'
    for f, n in zip(losers, unclaimed):
        by_name[n] = f
    labels = {f: [('?' if s is None else by_name[nearest_cube_color(s)]) for s in samples[f]]
              for f in FACE_ORDER}
    note = '' if not losers else f'center color of {"".join(losers)} was unclear; assigned by elimination'
    return labels, note


# Kociemba facelet slots (1-indexed) of the pieces touching the bottom (D) face, in
# clockwise order seen from outside, and of all 12 edges / 8 corners as face pairs/triples.
D_EDGES = [('D', 2, 'F', 8), ('D', 6, 'R', 8), ('D', 8, 'B', 8), ('D', 4, 'L', 8)]
D_CORNERS = [(('D', 3), ('F', 9), ('R', 7)), (('D', 1), ('L', 9), ('F', 7)),
             (('D', 7), ('B', 9), ('L', 7)), (('D', 9), ('R', 9), ('B', 7))]
ALL_EDGES = {frozenset(p) for p in ('UR', 'UF', 'UL', 'UB', 'DR', 'DF', 'DL', 'DB',
                                    'FR', 'FL', 'BL', 'BR')}
ALL_CORNERS = ['URF', 'UFL', 'ULB', 'UBR', 'DFR', 'DLF', 'DBL', 'DRB']  # clockwise
VISIBLE_EDGES = [(('U', 6), ('R', 2)), (('U', 8), ('F', 2)), (('U', 4), ('L', 2)),
                 (('U', 2), ('B', 2)), (('F', 6), ('R', 4)), (('F', 4), ('L', 6)),
                 (('B', 6), ('L', 4)), (('B', 4), ('R', 6))]
VISIBLE_CORNERS = [(('U', 9), ('R', 1), ('F', 3)), (('U', 7), ('F', 1), ('L', 3)),
                   (('U', 1), ('L', 1), ('B', 3)), (('U', 3), ('B', 1), ('R', 3))]


def _rotations(t):
    return {tuple(t[i:] + t[:i]) for i in range(3)}


EDGE_FACELETS = [(('U', 6), ('R', 2)), (('U', 8), ('F', 2)), (('U', 4), ('L', 2)),
                 (('U', 2), ('B', 2)), (('D', 6), ('R', 8)), (('D', 2), ('F', 8)),
                 (('D', 4), ('L', 8)), (('D', 8), ('B', 8)), (('F', 6), ('R', 4)),
                 (('F', 4), ('L', 6)), (('B', 6), ('L', 4)), (('B', 4), ('R', 6))]
EDGE_NAMES = ['UR', 'UF', 'UL', 'UB', 'DR', 'DF', 'DL', 'DB', 'FR', 'FL', 'BL', 'BR']
CORNER_FACELETS = [(('U', 9), ('R', 1), ('F', 3)), (('U', 7), ('F', 1), ('L', 3)),
                   (('U', 1), ('L', 1), ('B', 3)), (('U', 3), ('B', 1), ('R', 3)),
                   (('D', 3), ('F', 9), ('R', 7)), (('D', 1), ('L', 9), ('F', 7)),
                   (('D', 7), ('B', 9), ('L', 7)), (('D', 9), ('R', 9), ('B', 7))]


def _parity(perm):
    p, seen, par = list(perm), set(), 0
    for i in range(len(p)):
        if i in seen:
            continue
        j, n = i, 0
        while j not in seen:
            seen.add(j)
            j, n = p[j], n + 1
        par ^= (n - 1) & 1
    return par


def cube_is_valid(labels):
    """True if the 54 facelets form a reachable cube: every piece exists once, edge flips
    sum to 0 mod 2, corner twists to 0 mod 3, and edge/corner permutation parities agree."""
    g = lambda f, i: labels[f][i - 1]
    cp, co = [], 0
    for slots in CORNER_FACELETS:
        cols = [g(*x) for x in slots]
        ori = next((k for k, c in enumerate(cols) if c in 'UD'), None)
        if ori is None:
            return False
        rot = tuple(cols[ori:] + cols[:ori])
        idx = next((i for i, n in enumerate(ALL_CORNERS) if tuple(n) == rot), None)
        if idx is None:
            return False
        cp.append(idx)
        co += ori
    ep, eo = [], 0
    for slots in EDGE_FACELETS:
        a, b = (g(*x) for x in slots)
        if a + b in EDGE_NAMES:
            ep.append(EDGE_NAMES.index(a + b))
        elif b + a in EDGE_NAMES:
            ep.append(EDGE_NAMES.index(b + a))
            eo += 1
        else:
            return False
    return (sorted(cp) == list(range(8)) and sorted(ep) == list(range(12))
            and co % 3 == 0 and eo % 2 == 0 and _parity(cp) == _parity(ep))


def infer_bottom(labels):
    """(labels with D filled, note) if the five faces fix the bottom, else (None, reason)."""
    valid, reason = bottom_candidates(labels)
    if len(valid) == 1:
        return valid[0], 'bottom face inferred from the other five'
    return None, reason


def bottom_candidates(labels):
    """All bottom faces that complete the five visible faces into a valid cube.

    Every bottom sticker belongs to a piece whose other stickers are visible. Candidate
    bottoms come from matching the 4 unseen edges / corners to the bottom slots by their
    visible colors; a real cube's rules (each piece once, flips/twists, parity) then
    usually leave exactly one. A few cubes allow 2-3 (edges whose visible sides share a
    color can 3-cycle unseen). Returns (list of full labels, reason).
    """
    from itertools import permutations
    L = {f: list(v) for f, v in labels.items()}
    if '?' in ''.join(''.join(L[f]) for f in 'URFLB'):
        return [], 'some visible stickers were not read'
    get = lambda f, i: L[f][i - 1]
    seen_e = [frozenset((get(*a), get(*b))) for a, b in VISIBLE_EDGES]
    left_e = [frozenset(e) for e in ALL_EDGES if frozenset(e) not in seen_e]
    seen_c = [(get(*a), get(*b), get(*c)) for a, b, c in VISIBLE_CORNERS]
    left_c = [c for c in ALL_CORNERS
              if not any(tuple(x) in _rotations(list(c)) for x in seen_c)]
    if len(left_e) != 4 or len(left_c) != 4:
        return [], 'the five visible faces are not a consistent cube (misread stickers?)'
    edge_opts = []
    for perm in permutations(left_e):
        out = []
        for (f1, i1, f2, i2), e in zip(D_EDGES, perm):
            side = get(f2, i2)
            if side not in e or len(e) != 2:
                break
            out.append(next(iter(e - {side})))
        else:
            edge_opts.append(out)
    corner_opts = []
    for perm in permutations(left_c):
        out = []
        for (d, s1, s2), c in zip(D_CORNERS, perm):
            hit = [r for r in _rotations(list(c)) if r[1] == get(*s1) and r[2] == get(*s2)]
            if not hit:
                break
            out.append(hit[0][0])
        else:
            corner_opts.append(out)
    valid = []
    for eo in edge_opts:
        for co in corner_opts:
            D = ['?'] * 9
            D[4] = 'D'
            for (_, i1, _, _), c in zip(D_EDGES, eo):
                D[i1 - 1] = c
            for ((_, i), _, _), c in zip(D_CORNERS, co):
                D[i - 1] = c
            trial = dict(L, D=D)
            if cube_is_valid(trial) and D not in [v['D'] for v in valid]:
                valid.append(trial)
    return valid, (f'{len(valid)} valid bottom face(s) from {len(edge_opts)} edge x '
                   f'{len(corner_opts)} corner fits')


def _hue_dist(a, b):
    d = abs(a - b) % 180
    return min(d, 180 - d)


def classify_five(samples, camera):
    """Label U, R, F, L, B by color name, adapting warm colors per camera.

    samples: {face: 9 BGR or None}; camera: {face: 'wrist' | 'head'}. White = low
    saturation; blue/green by hue; red/orange/yellow for each camera by clustering that
    camera's warm hues into three groups (sorted red < orange < yellow), so a camera's
    white balance can't push orange into yellow. Face letters come from center colors.
    """
    hsv = {}
    for f in 'URFLB':
        hsv[f] = [None if s is None else
                  cv2.cvtColor(np.uint8([[np.clip(s, 0, 255)]]), cv2.COLOR_BGR2HSV)[0, 0].astype(float)
                  for s in samples[f]]
    names = {f: [None] * 9 for f in 'URFLB'}
    warm_by_cam = {}
    for f in 'URFLB':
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
                warm_by_cam.setdefault(camera[f], []).append((f, i, h if h < 140 else h - 180))
    for cam, items in warm_by_cam.items():
        hs = np.array([h for _, _, h in items])
        # cluster only with enough samples (the head camera's 4 faces); the wrist camera
        # sees one face, often with fewer than 3 warm colors, so it uses fixed bands
        if len(items) >= 12 and len(set(np.round(hs))) >= 3:
            c = np.percentile(hs, [15, 50, 85])          # init: low / mid / high hue
            for _ in range(20):                           # 1-D k-means, k = 3
                lab = np.argmin(np.abs(hs[:, None] - c[None]), axis=1)
                c = np.array([hs[lab == k].mean() if np.any(lab == k) else c[k] for k in range(3)])
            order = np.argsort(c)
            lab = np.argmin(np.abs(hs[:, None] - c[None]), axis=1)
            warm = {order[0]: 'red', order[1]: 'orange', order[2]: 'yellow'}
            for (f, i, _), k in zip(items, lab):
                names[f][i] = warm[k]
        else:                                             # too few warm samples: fixed bands
            for f, i, h in items:
                names[f][i] = 'red' if h < 7 else ('orange' if h < 20 else 'yellow')
    centers = {f: names[f][4] for f in 'URFLB'}
    if None in centers.values():
        return None, f'a face center was not read: {centers}'
    # Opposite centers are fixed (white-yellow, blue-green, red-orange): D is the opposite
    # of U, and F/B, R/L must be opposite pairs. A single misread center is repaired
    # from its partner across the cube.
    note = ''
    for a_, b_ in (('F', 'B'), ('R', 'L')):
        if OPPOSITE_COLOR[centers[a_]] != centers[b_]:
            used = lambda f: [centers[g] for g in 'URFLB' if g != f]
            fix_b = OPPOSITE_COLOR[centers[a_]]
            fix_a = OPPOSITE_COLOR[centers[b_]]
            if fix_b not in used(b_):
                note += f'{b_} center {centers[b_]} -> {fix_b} (opposite of {a_}); '
                centers[b_] = fix_b
            elif fix_a not in used(a_):
                note += f'{a_} center {centers[a_]} -> {fix_a} (opposite of {b_}); '
                centers[a_] = fix_a
            else:
                return None, f'center colors break the opposite-pair rule: {centers}'
    if len(set(centers.values())) != 5 or OPPOSITE_COLOR[centers['U']] in centers.values():
        return None, f'face center colors are inconsistent: {centers}'
    to_face = {c: f for f, c in centers.items()}
    d_color = OPPOSITE_COLOR[centers['U']]
    to_face[d_color] = 'D'
    labels = {f: [('?' if n is None else to_face[n]) for n in names[f]] for f in 'URFLB'}
    for f in 'URFLB':
        labels[f][4] = f                          # a face's center is that face, always
    classify_five.to_face = to_face               # color name -> face letter, for D reads
    return labels, f'{note}bottom color = {d_color} (opposite of U)'


def facelet_string(labels):
    return ''.join(''.join(labels[f]) for f in FACE_ORDER)


def count_problems(state):
    bad = {f: state.count(f) for f in FACE_ORDER if state.count(f) != 9}
    return ', '.join(f'{f}x{n}' for f, n in bad.items())


# ---------- live UI ----------
NET_POS = {'U': (1, 0), 'L': (0, 1), 'F': (1, 1), 'R': (2, 1), 'B': (3, 1), 'D': (1, 2)}
CELL = 40


# The six standard cube colors (BGR), used to display stickers as clean flat colors.
PALETTE = {'white': (245, 245, 245), 'yellow': (40, 215, 250), 'red': (50, 40, 215),
           'orange': (30, 130, 250), 'blue': (210, 100, 30), 'green': (70, 190, 40)}


# Standard color scheme: opposite faces have these center colors.
OPPOSITE_COLOR = {'white': 'yellow', 'yellow': 'white', 'blue': 'green', 'green': 'blue',
                  'red': 'orange', 'orange': 'red'}


def nearest_cube_color(bgr):
    """Name of the standard cube color closest to a measured BGR sample.

    White = bright and unsaturated; otherwise by hue (OpenCV hue, 0-180).
    """
    px = np.uint8([[np.clip(np.asarray(bgr, float), 0, 255)]])
    h, s, v = cv2.cvtColor(px, cv2.COLOR_BGR2HSV)[0, 0].astype(int)
    if s < 60 and v > 90:
        return 'white'
    if h < 7 or h >= 165:
        return 'red'
    if h < 20:
        return 'orange'
    if h < 38:
        return 'yellow'
    if h < 88:
        return 'green'
    if h < 140:
        return 'blue'
    return 'red'


def display_color(bgr):
    """Flat display color: the nearest of the six standard cube colors."""
    return PALETTE[nearest_cube_color(bgr)]


def render_net(samples, labels=None, hidden=()):
    """Unfolded cube (standard net) with the measured sticker colors.

    samples: {(face, i): bgr}; labels: {face: 9 letters} once classified;
    hidden: (face, i) stickers known to be under the fingertips.
    """
    net = np.full((9 * CELL + 40, 12 * CELL, 3), 35, np.uint8)
    for f, (fx, fy) in NET_POS.items():
        for i in range(9):
            x = (fx * 3 + i % 3) * CELL
            y = (fy * 3 + i // 3) * CELL + 40
            p0, p1 = (x + 2, y + 2), (x + CELL - 2, y + CELL - 2)
            if (f, i) in samples:
                cv2.rectangle(net, p0, p1, display_color(samples[(f, i)]), -1)
            else:
                cv2.rectangle(net, p0, p1, (80, 80, 80), 1)
                if (f, i) in hidden:
                    cv2.line(net, p0, p1, (0, 0, 220), 2)
                    cv2.line(net, (p0[0], p1[1]), (p1[0], p0[1]), (0, 0, 220), 2)
            if labels is not None and labels[f][i] != '?':
                cv2.putText(net, labels[f][i], (x + 13, y + 27), cv2.FONT_HERSHEY_SIMPLEX,
                            0.6, (0, 0, 0), 2)
        cv2.putText(net, f, (fx * 3 * CELL + 4, fy * 3 * CELL + 40 + 14),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (220, 220, 220), 1)
    n = len(samples)
    cv2.putText(net, f'{n}/54 stickers seen', (8, 28), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                (255, 255, 255), 2)
    return net


def compose_ui(view, net, title, upright_rotate=False):
    """Camera view (left, scaled to the net height) next to the net (right)."""
    if view is None:
        view = np.zeros((net.shape[0], net.shape[0], 3), np.uint8)
    elif upright_rotate:
        view = cv2.rotate(view, cv2.ROTATE_90_CLOCKWISE)
    scale = net.shape[0] / view.shape[0]
    view = cv2.resize(view, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ui = np.hstack([view, net])
    cv2.putText(ui, title, (10, ui.shape[0] - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                (255, 255, 255), 2)
    return ui


# ---------- node ----------
def parse_args():
    p = build_parser(__doc__.split('\n')[0])
    p.set_defaults(pitch=-1.57, gui=False)         # roll axis vertical; web UI, not cv2
    p.add_argument('--ui-port', type=int, default=8765, help='port for the web UI')
    p.add_argument('--ui-host', default='127.0.0.1',
                   help='address for the web UI (default: this computer only)')
    p.add_argument('--grasp-depth', type=float, default=0.0095,
                   help='grasp-center depth below the cube top face (m)')
    p.add_argument('--twist-slack', type=float, default=0.0,
                   help='extra top-layer turn (deg) for a loose fixture: the whole cube turns '
                        'this much before its lower layers catch on the wall')
    p.add_argument('--open', type=float, default=0.5, help='gripper open (finger rad)')
    p.add_argument('--close', type=float, default=-0.15, help='gripper close (finger rad)')
    p.add_argument('--show-lift', type=float, default=1.09,
                   help='lift height while showing the cube to the head camera (m)')
    p.add_argument('--show-ext', type=float, default=0.30,
                   help='arm extension while showing the faces (m); keeps the gripper clear '
                        'of the mast while the wrist turns')
    p.add_argument('--side-yaw', type=float, default=1.57,
                   help='wrist yaw for the side faces (rad): with the wrist level the gripper '
                        'points sideways, so rolling it turns each side face up to the head')
    p.add_argument('--min-ext', type=float, default=0.30,
                   help='arm extension needed before the bottom-face pose (m): that pose '
                        'yaws the gripper back toward the robot, so it must stay clear of the mast')
    p.add_argument('--min-facing', type=float, default=0.4,
                   help='sample a face only if it faces the camera at least this much '
                        '(cosine; 0.4 = within ~66 deg)')
    p.add_argument('--read-bottom', action='store_true',
                   help='also show the bottom face to the camera (default: infer it)')
    p.add_argument('--no-snap', dest='snap', action='store_false',
                   help='sample at the raw TF projection (do not snap faces onto the image)')
    p.add_argument('--no-place', dest='place', action='store_false',
                   help='keep holding the cube at the end instead of putting it back')
    return p.parse_args()


class _UILogger:
    """ROS logger that also copies every message to the web UI's activity log."""
    def __init__(self, real, ui):
        self._real, self._ui = real, ui

    # rclpy pins one severity per calling line, so each level needs its own call site
    def info(self, msg, *a, **k):
        self._real.info(msg)
        self._ui.log(str(msg), 'info')

    def warn(self, msg, *a, **k):
        self._real.warn(msg)
        self._ui.log(str(msg), 'warn')

    warning = warn

    def error(self, msg, *a, **k):
        self._real.error(msg)
        self._ui.log(str(msg), 'error')

    def __getattr__(self, name):
        return getattr(self._real, name)


def to_hex(bgr):
    b, g, r = display_color(bgr)
    return f'#{r:02x}{g:02x}{b:02x}'


class CubeMap(CubeTwist):
    ui = None
    head_corr = np.eye(4)

    def head_cam(self, frame='camera_color_optical_frame'):
        """Head camera pose in base_link with the calibration correction applied."""
        return self.tf(frame) @ self.head_corr

    def get_logger(self):
        real = super().get_logger()
        return _UILogger(real, self.ui) if self.ui is not None else real

    def show(self, view, text, color, grid=None):
        """Approach frames (search, detections) go to the web UI too."""
        if self.ui is not None:
            v = np.zeros((480, 640, 3), np.uint8) if view is None else view.copy()
            if grid is not None:
                centers, pitch, _ = grid
                for q in centers.reshape(-1, 2):
                    cv2.circle(v, (int(q[0]), int(q[1])), 6, color, 2)
                cv2.drawContours(v, [cc.grid_box(centers, pitch)], -1, color, 2)
            self.ui.frame(v)
            self.ui.set(status=text)
        if self.args.gui:
            super().show(view, text, color, grid)

    def tf_or_none(self, frame):
        try:
            return self.tf(frame)
        except RuntimeError:
            return None

    # ---------- head ----------
    def aim_head(self, target, tries=4, tol_deg=2.0):
        """Point the head camera's optical axis at a base_link point (TF feedback)."""
        for _ in range(tries):
            T = self.head_cam()
            pos, axis = T[:3, 3], T[:3, :3] @ [0, 0, 1.0]
            d = np.asarray(target) - pos
            az = math.atan2(d[1], d[0]) - math.atan2(axis[1], axis[0])
            az = (az + math.pi) % (2 * math.pi) - math.pi
            el = (math.atan2(d[2], np.linalg.norm(d[:2]))
                  - math.atan2(axis[2], np.linalg.norm(axis[:2])))
            if abs(az) < math.radians(tol_deg) and abs(el) < math.radians(tol_deg):
                return
            a_pan = self.tf('link_head_pan')[:3, :3] @ [0, 0, 1.0]
            a_tilt = self.tf('link_head_tilt')[:3, :3] @ [0, 0, 1.0]
            s_pan = 1.0 if a_pan[2] > 0 else -1.0
            s_tilt = 1.0 if np.cross(a_tilt, axis)[2] > 0 else -1.0
            self.move_arm({'joint_head_pan': self.joint('joint_head_pan') + s_pan * az,
                           'joint_head_tilt': self.joint('joint_head_tilt') + s_tilt * el})
            self.settle(0.6)

    # ---------- sampling ----------
    def snap_face(self, bgr, px, pitch_px):
        """Shift a projected 3x3 face grid onto the face actually seen in the image.

        TF for the head camera is only roughly calibrated (cm-level error), so the
        projection decides which face is where, and a detector near that spot fixes the
        exact position. Returns (px, shift in pixels or None if nothing was found).
        """
        if not np.all(np.isfinite(px)):
            return px, None
        h, w = bgr.shape[:2]
        pad = 2.8 * pitch_px
        x0, y0 = int(max(px[:, 0].min() - pad, 0)), int(max(px[:, 1].min() - pad, 0))
        x1, y1 = int(min(px[:, 0].max() + pad, w)), int(min(px[:, 1].max() + pad, h))
        if x1 - x0 < 10 or y1 - y0 < 10:
            return px, None
        crop = bgr[y0:y1, x0:x1]
        area = pitch_px ** 2
        cands = []
        g = cc.find_face(crop, (40, 120, 0.25 * area, 2.5 * area))[3]
        if g is not None:
            cands.append(g)
        g = find_cube_blob(crop, min_side_px=max(10, int(1.5 * pitch_px)))
        if g is not None:
            cands.append(g)
        best = None
        for centers, pitch, _ in cands:
            if not 0.55 < pitch / pitch_px < 1.8:
                continue
            c = centers[1, 1] + [x0, y0]
            d = float(np.linalg.norm(c - px[4]))
            if d < 2.5 * pitch_px and (best is None or d < best[0]):
                best = (d, c - px[4])
        if best is None:
            return px, None
        return px + best[1], best[1]


    def sample_view(self, bgr, K, T_base_cam, T_base_cube, axes, points, skip_near=()):
        """Sample every sticker on faces that face this camera. Returns
        ({(face, i): (bgr, weight)}, overlay image).

        Each face is snapped onto the image when a detector finds it. A face that doesn't
        snap borrows the shift of the faces that did in the same image (the TF error is
        mostly one offset for the whole camera), else the last shift seen by this camera.
        weight = how squarely the face looks at the camera, + 0.5 if snapped directly,
        + 0.25 if it borrowed a shift, so the best-located sample of a sticker wins.
        """
        T_cam_base = np.linalg.inv(T_base_cam)
        cam_pos = T_base_cam[:3, 3]
        cam_key = round(float(K[0, 0]), 1)            # one entry per camera
        view = bgr.copy()
        faces = []
        for f, pts in points.items():
            n_base = T_base_cube[:3, :3] @ axes[f][0]
            p_base = (T_base_cube @ np.c_[pts, np.ones(9)].T).T[:, :3]
            to_cam = cam_pos - p_base.mean(axis=0)
            facing = float(n_base @ to_cam / np.linalg.norm(to_cam))
            if facing < self.args.min_facing:
                continue
            p_cam = (T_cam_base @ np.c_[p_base, np.ones(9)].T).T[:, :3]
            px = project(p_cam, K)
            pitch_px = PITCH_M * K[0, 0] / float(np.median(p_cam[:, 2]))
            if np.all(np.isfinite(px)):                # zoom the UI onto the cube
                self.view_zoom = (px.mean(axis=0), 10 * pitch_px)
            shift = None
            if self.args.snap:
                _, shift = self.snap_face(bgr, px, pitch_px)
            faces.append([f, p_base, px, pitch_px, facing, shift])

        found = [x[5] / x[3] for x in faces if x[5] is not None]   # in sticker units
        shifts = getattr(self, 'last_shift', {})
        if found:
            shifts[cam_key] = np.mean(found, axis=0)
            self.last_shift = shifts
        borrowed = shifts.get(cam_key)

        out = {}
        for f, p_base, px, pitch_px, facing, shift in faces:
            if shift is not None:
                px, bonus, how = px + shift, 0.5, f'{np.linalg.norm(shift) / pitch_px:.1f} sticker'
            elif borrowed is not None and self.args.snap:
                px, bonus, how = px + borrowed * pitch_px, 0.25, 'borrowed'
            else:
                bonus, how = 0.0, 'none'
            self.snap_log.append((f, how))
            r = max(2, int(0.22 * pitch_px))
            for i in range(9):
                hidden = any(np.linalg.norm(p_base[i] - q) < 0.016 for q in skip_near)
                u, v = px[i]
                if hidden:
                    self.hidden.add((f, i))
                    if np.isfinite(u):
                        cv2.drawMarker(view, (int(u), int(v)), (0, 0, 255), cv2.MARKER_TILTED_CROSS, 12, 2)
                    continue
                smp = sample_patch(bgr, u, v, r)
                if smp is None:
                    continue
                out[(f, i)] = (smp, facing + bonus)
                cv2.circle(view, (int(u), int(v)), r + 2, (255, 255, 255), 1)
                cv2.putText(view, f if i == 4 else '', (int(u) - 6, int(v) + 5),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 2)
        return out, view

    def update_ui(self, view, title, rotate=False, labels=None):
        """Redraw the live mapping window (no-op with --no-gui); returns the image."""
        flat = {k: v[0] for k, v in self.samples.items()}
        zoom = getattr(self, 'view_zoom', None)
        if view is not None and zoom is not None:
            (cx, cy), span = zoom
            h, w = view.shape[:2]
            half = int(max(span, 120) / 2)
            x0, y0 = int(np.clip(cx - half, 0, max(w - 2 * half, 0))), int(np.clip(cy - half, 0, max(h - 2 * half, 0)))
            view = view[y0:y0 + 2 * half, x0:x0 + 2 * half]
        self.view_zoom = None
        if self.ui is not None:
            self.ui.set(stickers={f'{f}{i}': to_hex(c) for (f, i), c in flat.items()},
                        hidden=[f'{f}{i}' for f, i in self.hidden], labels=labels,
                        status=title)
            self.ui.frame(view, rotate=rotate)
        ui = compose_ui(view, render_net(flat, labels, self.hidden), title, rotate)
        if self.args.gui:
            cv2.imshow('cube map', ui)
            if cv2.waitKey(1) & 0xFF == ord('q'):
                raise KeyboardInterrupt
        return ui

    def head_frame(self):
        """Newest head-camera frame (waits for a fresh one)."""
        with self.lock:
            seq = self.seq
        msgs, _ = self.next_frame(seq, timeout=20.0)
        if msgs is None:
            raise RuntimeError('no head camera frames')
        return msgs

    # ---------- sequence ----------
    def run(self):
        a = self.args
        self.ui = MapUI(a.ui_host, a.ui_port)
        print(f'\n  Cube Mapper UI: {self.ui.url}\n', flush=True)
        self.head_corr, path = load_head_correction()
        self.ui.log(f'head camera correction: {path or "none (raw TF)"}')
        self.ui.step('find', 'searching for the cube')
        super(CubeTwist, self).run()               # CubeApproach.run: find + approach
        log = self.get_logger()
        if getattr(self, 'cube', None) is None or getattr(self, 'last_shot', None) is None:
            log.error('no cube pose from the approach; stopping')
            return

        T_bc = cube_pose(self.cube, self.cube_yaw)
        axes = face_axes(pick_front(T_bc))
        points = sticker_points(axes)
        samples = {}                               # (face, i) -> (bgr, facing)
        self.samples, self.hidden = samples, set()
        self.snap_log = []

        # 1. top face from the last wrist-camera look
        shot = self.last_shot
        got, view = self.sample_view(shot['frame'], shot['K'], shot['T'], T_bc, axes,
                                     {'U': points['U']}, ())
        samples.update(got)
        stamp = time.strftime('%Y%m%d_%H%M%S')
        out_dir = os.path.join(OUT_ROOT, f'map_{stamp}')
        os.makedirs(out_dir, exist_ok=True)
        cv2.imwrite(os.path.join(out_dir, 'top_wrist.png'), view)
        self.update_ui(view, 'top face from the wrist camera')
        log.info(f'top face: {sum(1 for k in got if k[0] == "U")}/9 stickers from the wrist camera')
        if a.dry_run:
            log.info(f'[dry-run] would pick, show the cube to the head camera and place it back '
                     f'(top-face image in {out_dir})')
            return

        # 2. pick: fingers flat to the faces, grip, lift
        self.ui.step('pick', 'gripping the cube')
        self.settle()
        roll_g, _ = self.aligned_roll(0.0)
        self.move_arm({'joint_wrist_roll': roll_g, 'joint_gripper_finger_left': a.open})
        self.settle()
        self.lift_to_grasp_center_z(self.cube[2] - a.grasp_depth)
        self.move_arm({'joint_gripper_finger_left': a.close})
        self.settle(1.0)
        grasp = {j: self.joint(j) for j in ('joint_lift', 'wrist_extension', 'joint_wrist_yaw',
                                            'joint_wrist_pitch', 'joint_wrist_roll')}
        T_grip_cube = np.linalg.inv(self.tf('link_grasp_center')) @ T_bc
        log.info('cube gripped; lifting to show it to the head camera')
        self.move_arm({'joint_lift': grasp['joint_lift'] + 0.10})
        self.grasp_pose, self.T_bc0 = grasp, T_bc

        try:
            self.show_and_classify(samples, axes, points, T_grip_cube, roll_g, out_dir)
        except Exception as e:                     # never leave the cube hanging in the air
            log.error(f'mapping failed while holding the cube: {e}')
            self.ui.set(error=f'mapping failed: {e}')
        self.place_back(grasp)
        self.ui.step('done', 'finished' if self.ui.state.get('facelets') else
                     'finished without a full map')

    def show_and_classify(self, samples, axes, points, T_grip_cube, roll_g, out_dir):
        a, log = self.args, self.get_logger()
        view = None
        self.move_arm({'joint_lift': a.show_lift})
        self.move_arm({'wrist_extension': max(a.show_ext, a.min_ext)})
        # Level the wrist and point the gripper sideways. With the wrist pointing down it
        # sat right above the cube and blocked the head camera's view.
        self.move_arm({'joint_wrist_pitch': 0.0})
        self.move_arm({'joint_wrist_yaw': a.side_yaw})
        # 3. show each face to the head camera
        self.ui.step('show', 'starting the head camera')
        self.start_camera(HEAD)
        log.info('waiting for the head camera')
        self.head_frame()                          # first frame can take ~10 s after launch
        self.aim_head(self.cube_now(T_grip_cube)[:3, 3])
        self.align_axis_across_head(T_grip_cube)
        def capture(k, name, pose):
            """Show one face to the head camera, sample it, update UI and images."""
            nonlocal view
            low_conf = False
            if name == 'bottom':
                pose = self.bottom_pose()
                if pose is None:
                    log.warn('could not find a wrist pose that shows the bottom face')
                    return
                self.move_arm(pose)
                self.settle(0.4)
                left = self.aim_bottom_at_head(axes, T_grip_cube)
                log.info(f'face D pointed at the head camera ({left:.1f} deg left)')
                low_conf = left > 15.0
            else:                                   # pose = face letter: aim it at the head
                left = self.point_face_at_head(pose, axes, T_grip_cube)
                log.info(f'face {pose} pointed at the head camera ({left:+.1f} deg left)')
                name = f'side_{pose}'
            self.settle(0.6)
            T_cube_now = self.tf('link_grasp_center') @ T_grip_cube
            self.aim_head(T_cube_now[:3, 3])
            self.settle(0.5)
            msgs = self.head_frame()
            bgr = self.to_bgr(msgs['color'])
            info = msgs['info']
            T_cam = self.head_cam(info.header.frame_id)
            tips = [t[:3, 3] for t in (self.tf_or_none('link_gripper_fingertip_left'),
                                       self.tf_or_none('link_gripper_fingertip_right'))
                    if t is not None]
            got, view = self.sample_view(bgr, np.array(info.k).reshape(3, 3), T_cam,
                                         T_cube_now, axes, points, tips)
            if low_conf:                               # steep view: only fill in
                got = {kk: (v[0], v[1] - 1.0) for kk, v in got.items()}
            if name == 'bottom':                       # D read only to break ties
                got = {kk: v for kk, v in got.items() if kk[0] == 'D'}
            for key, (smp, facing) in got.items():
                if key not in samples or facing > samples[key][1]:
                    samples[key] = (smp, facing)
            faces = sorted({f for f, _ in got})
            snaps = ', '.join(f'{f}:{how}' for f, how in self.snap_log)
            self.snap_log = []
            log.info(f'pose {k}: projection shifts {snaps}')
            cv2.imwrite(os.path.join(out_dir, f'pose{k}_{name}.png'), view)
            log.info(f'pose {k} ({name}): sampled {len(got)} stickers on faces {"".join(faces)}')
            self.update_ui(view, f'pose {k} ({name}): faces {"".join(faces)}', rotate=True)

        for k, f in enumerate('FRBL'):
            capture(k, 'side', f)

        # 4. classify
        self.ui.step('classify', 'matching colors to faces')
        per_face = {f: [samples.get((f, i), (None, 0))[0] for i in range(9)] for f in FACE_ORDER}
        # Five faces are read (U by the wrist camera, the sides by the head camera); the
        # bottom is inferred from the pieces. Chromaticity-to-center confused yellow and
        # white on a scrambled cube, so stickers are named by hue/saturation instead.
        camera = {f: ('wrist' if f == 'U' else 'head') for f in FACE_ORDER}
        five, note = classify_five(per_face, camera)
        labels = None
        if five is not None:
            cands, why = bottom_candidates(five)
            if len(cands) == 1:
                labels, note = cands[0], f'{note}; bottom face inferred from the other five'
            elif len(cands) > 1 or a.read_bottom:
                # only now look at the bottom: its reading just has to pick a candidate
                log.info(f'{len(cands)} possible bottom faces; reading the bottom to choose')
                capture(4, 'bottom', None)
                to_face = getattr(classify_five, 'to_face', {})
                seen_d = [None if (('D', i) not in samples) else
                          to_face.get(nearest_cube_color(samples[('D', i)][0])) for i in range(9)]
                if cands:
                    score = lambda c: sum(1 for i in range(9) if seen_d[i] == c['D'][i])
                    labels = max(cands, key=score)
                    note = (f'{note}; bottom chosen from {len(cands)} candidates '
                            f'({score(labels)}/9 stickers agree with the bottom view)')
            if labels is None:                       # show what was read anyway
                labels = dict(five, D=['?'] * 9)
                note = f'{note}; {why}'
        if labels is None:
            self.ui.set(note=f'mapping incomplete: {note}')
        else:
            st = facelet_string(labels)
            self.ui.set(facelets=st, note=note or 'all stickers read directly',
                        counts={f: st.count(f) for f in FACE_ORDER})
        if labels is None:
            log.error(f'could not classify: {note}')
        else:
            state = facelet_string(labels)
            log.info(f'facelets (URFDLB): {state}')
            if note:
                log.info(note)
            problems = count_problems(state.replace('?', ''))
            log.info('color counts OK' if not problems and '?' not in state
                     else f'check color counts: {problems or "unknowns left"}')
            for f in FACE_ORDER:
                g = labels[f]
                log.info(f'{f}: {"".join(g[0:3])} {"".join(g[3:6])} {"".join(g[6:9])}')
            with open(os.path.join(out_dir, 'state.txt'), 'w') as fh:
                fh.write(state + '\n')
        final = self.update_ui(None if labels is None else view,
                               'mapped' if labels is not None else 'mapping incomplete',
                               rotate=True, labels=labels)
        cv2.imwrite(os.path.join(out_dir, 'net.png'), final)
        log.info(f'images and state saved in {out_dir}')

    def place_back(self, grasp):
        """5. Put the cube back exactly where it was picked (same joint values)."""
        a, log = self.args, self.get_logger()
        if getattr(self, 'placed', False):               # a subclass already placed it
            return
        if not a.place:
            log.info('--no-place: still holding the cube')
            return
        log.info('placing the cube back')
        self.ui.step('place', 'placing the cube back')
        self.move_arm({'joint_wrist_yaw': 0.0})
        self.move_arm({'joint_wrist_pitch': grasp['joint_wrist_pitch'],
                       'joint_wrist_roll': grasp['joint_wrist_roll']})
        self.move_arm({'wrist_extension': grasp['wrist_extension']})
        self.move_arm({'joint_lift': grasp['joint_lift']})
        self.settle(0.5)
        self.move_arm({'joint_gripper_finger_left': a.open})
        self.settle(0.8)
        self.move_arm({'joint_lift': grasp['joint_lift'] + a.clearance})
        log.info('cube placed back. Done.')

    def cube_now(self, T_grip_cube):
        return self.tf('link_grasp_center') @ T_grip_cube

    def align_axis_across_head(self, T_grip_cube):
        """Yaw the level gripper so its axis is horizontal and perpendicular to the line
        to the head camera. Then every side face can be rolled to face the camera."""
        a_roll = self.tf('link_wrist_roll')[:3, :3] @ [0, 0, 1.0]   # gripper (roll) axis
        alpha = math.atan2(a_roll[1], a_roll[0])
        d = self.head_cam()[:3, 3] - self.cube_now(T_grip_cube)[:3, 3]
        beta = math.atan2(d[1], d[0])
        Ty = self.tf('link_wrist_yaw')
        s = 1.0 if (Ty[:3, :3] @ [0, 0, -1])[2] > 0 else -1.0       # yaw sense from above
        yaw = self.joint('joint_wrist_yaw')
        lo, hi = LIMITS['joint_wrist_yaw']
        opts = []
        for side in (math.pi / 2, -math.pi / 2):                    # either way across
            delta = (beta + side - alpha + math.pi) % (2 * math.pi) - math.pi
            for k in (-1, 0, 1):
                y = yaw + s * delta + 2 * math.pi * k
                if lo <= y <= hi:
                    opts.append(y)
        if opts:
            self.move_arm({'joint_wrist_yaw': min(opts, key=lambda y: abs(y - yaw))})
            self.settle(0.5)

    def point_face_at_head(self, face, axes, T_grip_cube, tries=3, tol_deg=3.0):
        """Roll the wrist so `face` looks straight at the head camera (TF feedback).

        The face normal and the camera direction are projected onto the plane
        perpendicular to the roll axis; the signed angle between them is the roll to add.
        Returns the remaining angle in degrees.
        """
        ang = 0.0
        for _ in range(tries):
            T_cube = self.cube_now(T_grip_cube)
            n = T_cube[:3, :3] @ axes[face][0]
            a = self.tf('link_wrist_roll')[:3, :3] @ [0, 0, 1.0]
            d = self.head_cam()[:3, 3] - T_cube[:3, 3]

            def flat(v):
                v = v - (v @ a) * a
                return v / max(np.linalg.norm(v), 1e-9)

            pn, pd = flat(n), flat(d / np.linalg.norm(d))
            ang = math.atan2(float(np.cross(pn, pd) @ a), float(pn @ pd))
            if abs(ang) < math.radians(tol_deg):
                break
            target = self.joint('joint_wrist_roll') + ang
            target = (target + math.pi) % (2 * math.pi) - math.pi        # any angle is reachable
            self.move_arm({'joint_wrist_roll': float(np.clip(target, -3.135, 3.135))})
            self.settle(0.4)
        return math.degrees(ang)

    def face_error_deg(self, face, axes, T_grip_cube):
        """Angle between a face's normal and the direction to the head camera (TF)."""
        T_cube = self.cube_now(T_grip_cube)
        n = T_cube[:3, :3] @ axes[face][0]
        d = self.head_cam()[:3, 3] - T_cube[:3, 3]
        return math.degrees(math.acos(float(np.clip(n @ d / np.linalg.norm(d), -1, 1))))

    def aim_bottom_at_head(self, axes, T_grip_cube):
        """Point the bottom face at the head camera, which sits above the cube.

        Yaw is set from the azimuth (one damped correction), then pitch is searched over
        its reachable range and the best one kept - a feedback step on pitch overshot
        and flip-flopped because the needed tilt is right at the +0.42 rad limit.
        Returns the remaining angle in degrees.
        """
        T_cube = self.cube_now(T_grip_cube)
        n = T_cube[:3, :3] @ axes['D'][0]
        d = self.head_cam()[:3, 3] - T_cube[:3, 3]
        d_az = (math.atan2(d[1], d[0]) - math.atan2(n[1], n[0]) + math.pi) % (2 * math.pi) - math.pi
        a_y = self.tf('link_wrist_yaw')[:3, :3] @ [0, 0, -1.0]
        s_y = 1.0 if a_y[2] > 0 else -1.0
        yaw = float(np.clip(self.joint('joint_wrist_yaw') + s_y * d_az, *LIMITS['joint_wrist_yaw']))
        self.move_arm({'joint_wrist_yaw': yaw})
        self.settle(0.4)
        best = (self.face_error_deg('D', axes, T_grip_cube), self.joint('joint_wrist_pitch'))
        for pitch in (-0.3, -0.1, 0.1, 0.25, 0.42):
            self.move_arm({'joint_wrist_pitch': pitch})
            self.settle(0.35)
            err = self.face_error_deg('D', axes, T_grip_cube)
            if err < best[0]:
                best = (err, pitch)
        self.move_arm({'joint_wrist_pitch': best[1]})
        self.settle(0.4)
        return self.face_error_deg('D', axes, T_grip_cube)

    def bottom_pose(self):
        """Wrist level, yawed so the cube's bottom face points at the head camera."""
        if self.joint('wrist_extension') < self.args.min_ext:      # room to yaw back safely
            self.move_arm({'wrist_extension': self.args.min_ext})
        self.move_arm({'joint_wrist_roll': self.joint('joint_wrist_roll'),
                       'joint_wrist_pitch': 0.0, 'joint_wrist_yaw': 0.0})
        self.settle(0.6)
        cam = self.head_cam()[:3, 3]
        G = self.tf('link_grasp_center')
        # the bottom face points along the gripper's approach axis, away from the wrist
        wrist = self.tf('link_wrist_yaw')[:3, 3]
        d_face = G[:3, 3] - wrist
        alpha = math.atan2(d_face[1], d_face[0])
        to_cam = cam - G[:3, 3]
        beta = math.atan2(to_cam[1], to_cam[0])
        Ty = self.tf('link_wrist_yaw')
        s = 1.0 if (Ty[:3, :3] @ [0, 0, -1])[2] > 0 else -1.0
        lo, hi = LIMITS['joint_wrist_yaw']
        delta = (beta - alpha + math.pi) % (2 * math.pi) - math.pi
        opts = [s * delta + k * 2 * math.pi for k in (-1, 0, 1)]
        opts = [y for y in opts if lo <= y <= hi]
        if not opts:
            return None
        return {'joint_wrist_yaw': min(opts, key=abs)}


def main():
    args = parse_args()
    node = CubeMap(args)
    try:
        node.run()
        node.stop_camera()
        if node.ui is not None:
            print(f'\n  Run finished. Results stay on {node.ui.url} - press Ctrl+C to exit.\n',
                  flush=True)
            while True:
                time.sleep(1.0)
    except KeyboardInterrupt:
        if node.ui is not None and node.ui.state.get('step') != 'done':
            node.get_logger().info('stopped by user')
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

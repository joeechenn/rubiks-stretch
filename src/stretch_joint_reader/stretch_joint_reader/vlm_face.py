#!/usr/bin/env python3
"""Read a cube face's 9 sticker colors with Claude's vision (Anthropic API).

The wrist camera's face grid (cube_contour.find_face) gives the 9 sticker centers in the
image; the face is warped into a flat square crop and sent to Claude, which returns one of
the six cube colors per sticker (structured output, so the answer always parses). The
colors come back in the same order as the detector's centers[row][col], so callers can map
them to sticker positions exactly as for the coded (HSV) reader.

Needs the `anthropic` package and credentials (ANTHROPIC_API_KEY or `ant auth login`). With a key
that is not scoped to a workspace, also set ANTHROPIC_WORKSPACE_ID.

Test on the live wrist camera (cube top face in view; nothing moves):
    python3 vlm_face.py              # coded reader vs Claude, side by side
    python3 vlm_face.py --save DIR   # also save the straightened crop
"""
import base64
import json
import os
import sys
import time

import cv2
import numpy as np

COLORS = ['white', 'yellow', 'red', 'orange', 'green', 'blue']
MODEL = 'claude-opus-5-5'
PROMPT = (
    "This image is a top-down photo of ONE face of a 3x3 Rubik's cube, straightened so the "
    "face fills the frame. The 9 stickers are in a 3x3 grid. For each sticker give its color, "
    "one of: white, yellow, red, orange, green, blue. s1..s3 are the top row (left to right), "
    "s4..s6 the middle row, s7..s9 the bottom row. The lighting may be dim or uneven: white "
    "can look grey or bluish, yellow can look pale, and red vs orange is the usual confusion - "
    "compare stickers against each other. Ignore anything outside the stickers.")
SCHEMA = {
    'type': 'object',
    'properties': {f's{i}': {'type': 'string', 'enum': COLORS} for i in range(1, 10)},
    'required': [f's{i}' for i in range(1, 10)],
    'additionalProperties': False,
}


def straighten(bgr, centers, size=360, margin=0.08):
    """Perspective-warp the face (from its 3x3 sticker centers, image px) to a square crop
    whose (row, col) layout matches centers[row][col]."""
    c = np.asarray(centers, float).reshape(3, 3, 2)
    du, dv = (c[0, 2] - c[0, 0]) / 2.0, (c[2, 0] - c[0, 0]) / 2.0     # one sticker step
    m = 0.5 + margin
    src = np.float32([c[0, 0] - m * (du + dv),                     # outer corners, TL TR BR BL
                      c[0, 2] + m * (du - dv),
                      c[2, 2] + m * (du + dv),
                      c[2, 0] - m * (du - dv)])
    dst = np.float32([[0, 0], [size, 0], [size, size], [0, size]])
    return cv2.warpPerspective(bgr, cv2.getPerspectiveTransform(src, dst), (size, size))


SIDE_PROMPT = (
    "This image is ONE face of a 3x3 Rubik's cube held by a robot gripper, warped so the face "
    "fills the frame. The 9 stickers are in a 3x3 grid. For each sticker give its color, one "
    "of: white, yellow, red, orange, green, blue - or 'covered' if a black gripper finger hides "
    "most of that sticker so its color can't be told. s1..s3 are the top row (left to right), "
    "s4..s6 the middle row, s7..s9 the bottom row. The lighting may be dim or uneven: white "
    "can look grey or bluish, yellow can look pale, and red vs orange is the usual confusion - "
    "compare stickers against each other. Ignore anything outside the stickers.")


def make_client():
    import anthropic
    # an organization-wide (not workspace-scoped) key needs the workspace named
    ws = os.environ.get('ANTHROPIC_WORKSPACE_ID')
    # the system brotli (1.0.9) is too old for httpx2's decoder: ask for gzip only
    headers = {'Accept-Encoding': 'gzip, deflate'}
    if ws:
        headers['anthropic-workspace-id'] = ws
    return anthropic.Anthropic(default_headers=headers)


def read_face(crop_bgr, client=None, covered=False):
    """Claude's reading of a straightened face crop: 3x3 list of color names
    (row-major, same layout as the crop). With covered=True a sticker hidden by a finger
    comes back as None. Raises RuntimeError on a refusal / bad answer."""
    if client is None:
        client = make_client()
    schema = SCHEMA
    if covered:
        schema = {**SCHEMA, 'properties': {f's{i}': {'type': 'string',
                                                     'enum': COLORS + ['covered']}
                                           for i in range(1, 10)}}
    ok, png = cv2.imencode('.png', crop_bgr)
    data = base64.standard_b64encode(png.tobytes()).decode('utf-8')
    resp = client.beta.messages.create(
        model=MODEL,
        max_tokens=4000,
        betas=['server-side-fallback-2026-07-01'],
        fallbacks='default',                       # re-run on a fallback model on a refusal
        output_config={'effort': 'low',
                       'format': {'type': 'json_schema', 'schema': schema}},
        messages=[{'role': 'user', 'content': [
            {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png',
                                         'data': data}},
            {'type': 'text', 'text': SIDE_PROMPT if covered else PROMPT}]}],
    )
    if resp.stop_reason == 'refusal':
        raise RuntimeError(f'Claude declined to read the face: {resp.stop_details}')
    text = next((b.text for b in resp.content if b.type == 'text'), None)
    if text is None:
        raise RuntimeError(f'no answer (stop_reason {resp.stop_reason})')
    d = json.loads(text)
    flat = [None if d[f's{i}'] == 'covered' else d[f's{i}'] for i in range(1, 10)]
    return [flat[0:3], flat[3:6], flat[6:9]]


def _abbr(rows):
    ab = {'white': 'W', 'yellow': 'Y', 'red': 'R', 'orange': 'O', 'green': 'G', 'blue': 'B',
          None: '.'}
    return ' / '.join(''.join(ab[x] for x in r) for r in rows)


def main():
    """Live test: one wrist frame, detector grid, coded colors vs Claude's."""
    import rclpy
    from sensor_msgs.msg import Image
    sys.argv, own = sys.argv[:1], sys.argv[1:]
    save = own[own.index('--save') + 1] if '--save' in own else None
    import cube_contour as cc
    from cube_map import nearest_cube_color
    rclpy.init()
    node = rclpy.create_node('vlm_face_test')
    got = []
    node.create_subscription(Image, '/gripper_camera/color/image_rect_raw', got.append, 1)
    end = time.time() + 10
    while len(got) < 3 and time.time() < end:
        rclpy.spin_once(node, timeout_sec=0.3)
    if not got:
        print('no wrist camera frames (is the D405 running?)')
        return 1
    m = got[-1]
    bgr = np.frombuffer(m.data, np.uint8).reshape(m.height, m.width, -1)
    if m.encoding == 'rgb8':
        bgr = cv2.cvtColor(bgr, cv2.COLOR_RGB2BGR)
    grid = cc.find_face(bgr, (40, 120, 150, 8000))[3]
    if grid is None or np.isnan(np.asarray(grid[0], float)).any():
        print('the detector did not find a full 3x3 face in this frame; point the wrist at the cube')
        return 1
    centers = np.asarray(grid[0], float).reshape(3, 3, 2)
    r = max(3, int(grid[1] * 0.15))
    coded = [[nearest_cube_color(np.median(bgr[int(v) - r:int(v) + r + 1,
                                               int(u) - r:int(u) + r + 1].reshape(-1, 3), axis=0))
              for u, v in row] for row in centers]
    crop = straighten(bgr, centers)
    if save:
        os.makedirs(save, exist_ok=True)
        cv2.imwrite(os.path.join(save, 'face_crop.png'), crop)
        cv2.imwrite(os.path.join(save, 'frame.png'), bgr)
    t0 = time.time()
    claude = read_face(crop)
    dt = time.time() - t0
    agree = sum(a == b for ra, rb in zip(coded, claude) for a, b in zip(ra, rb))
    print(f'coded (HSV) reader : {_abbr(coded)}')
    print(f'Claude ({MODEL}): {_abbr(claude)}   ({dt:.1f} s)')
    print(f'agree on {agree}/9 stickers')
    node.destroy_node()
    rclpy.shutdown()
    if '--no-ui' not in own:                      # live page: frame, crop, the face on the net
        from cube_map_ui import MapUI
        hexes = {'white': '#f4f4f0', 'yellow': '#f2d500', 'red': '#c8102e',
                 'orange': '#ff6a13', 'green': '#009a44', 'blue': '#0051ba'}
        view = bgr.copy()
        for u, v in centers.reshape(-1, 2):
            cv2.circle(view, (int(u), int(v)), 6, (0, 255, 0), 2)
        h = view.shape[0]
        view[:min(h, crop.shape[0]), -crop.shape[1]:] = cv2.resize(crop, (crop.shape[1], crop.shape[0]))[:h]
        ui = MapUI()
        ui.step('classify', f'Claude read the top face ({dt:.1f} s)')
        ui.frame(view)
        flat = [c for row in claude for c in row]
        ui.set(stickers={f'U{i}': hexes[c] for i, c in enumerate(flat)},
               note=f'Claude: {_abbr(claude)}   coded: {_abbr(coded)}   agree {agree}/9')
        ui.log(f'coded (HSV): {_abbr(coded)}')
        ui.log(f'Claude ({MODEL}): {_abbr(claude)} in {dt:.1f} s - agree {agree}/9')
        print(f'\n  Live view: {ui.url}  (Ctrl+C to exit)\n', flush=True)
        try:
            while True:
                time.sleep(1.0)
        except KeyboardInterrupt:
            ui.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())

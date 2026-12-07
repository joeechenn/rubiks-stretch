#!/usr/bin/env python3
"""Test reading the cube's SIDE faces with the head camera + Claude's vision.

Usage (driver running, run-stop released, cube in its fixture; regular terminal so
ANTHROPIC_API_KEY / ANTHROPIC_WORKSPACE_ID from ~/.bashrc are set):
    python3 head_face_test.py                 # F R B L
    python3 head_face_test.py --faces "F R"

Sequence: find + pick the cube (cube_map's approach and grip), level the wrist and turn
each side face toward the head camera (cube_map.point_face_at_head), grab a head frame,
project that face's 4 corners into the image (TF + the head calibration), warp the face
into a square crop with the face's own "up" at the top - so Claude's 3x3 answer is in the
standard (Kociemba) sticker order - and ask Claude for the 9 colors. The coded reader
samples the same crop for comparison. Each face goes to the live page
(http://localhost:8765) and cube_dataset/headtest_<time>/. The cube is put back where it
was picked at the end.

The two faces the fingers squeeze are partly covered by the finger pads.
"""
import os
import sys
import time

import cv2
import numpy as np
import rclpy

import vlm_face
from cube_approach import HEAD, WRIST
from cube_map import HALF_M, CubeMap, nearest_cube_color, parse_args as map_args

HEX = {'white': '#f4f4f0', 'yellow': '#f2d500', 'red': '#c8102e', 'orange': '#ff6a13',
       'green': '#009a44', 'blue': '#0051ba'}


def face_corners_px(K, T_cam, T_cube, axes, face, margin=0.10):
    """Image pixels (4x2, TL TR BR BL in Kociemba order) of a face's outer corners, or None."""
    n, right, down = (T_cube[:3, :3] @ np.asarray(v, float) for v in axes[face])
    c = T_cube[:3, 3] + n * HALF_M
    h = HALF_M * (1 + margin)
    pts3 = [c - right * h - down * h, c + right * h - down * h,
            c + right * h + down * h, c - right * h + down * h]
    Tinv = np.linalg.inv(T_cam)
    src = []
    for p in pts3:
        q = Tinv @ np.r_[p, 1.0]
        if q[2] <= 0.05:
            return None
        src.append([K[0, 0] * q[0] / q[2] + K[0, 2], K[1, 1] * q[1] / q[2] + K[1, 2]])
    return np.float32(src)


def face_crop(bgr, K, T_cam, T_cube, axes, face, size=360, margin=0.10, shift=None):
    """Warp `face` of the cube (pose T_cube, base_link) seen in a camera image into a square
    crop: rows along the face's 'down' axis, columns along its 'right' (Kociemba order).
    `shift` (px) moves the projected face onto where it was actually seen."""
    src = face_corners_px(K, T_cam, T_cube, axes, face, margin)
    if src is None:
        return None
    if shift is not None:
        src = src + np.float32(shift)
    dst = np.float32([[0, 0], [size, 0], [size, size], [0, size]])
    return cv2.warpPerspective(bgr, cv2.getPerspectiveTransform(src, dst), (size, size))


def coded_read(crop, margin=0.10):
    s = crop.shape[0]
    out = []
    for r in range(3):
        row = []
        for c in range(3):
            y = int(s * (margin / (1 + margin) / 2 + (r + 0.5) / 3 / (1 + margin)))
            x = int(s * (margin / (1 + margin) / 2 + (c + 0.5) / 3 / (1 + margin)))
            p = crop[max(y - 8, 0):y + 9, max(x - 8, 0):x + 9].reshape(-1, 3)
            row.append(nearest_cube_color(np.median(p, axis=0)))
        out.append(row)
    return out


class HeadFaceTest(CubeMap):
    def show_and_classify(self, samples, axes, points, T_grip_cube, roll_g, out_dir):
        a, log = self.args, self.get_logger()
        self.move_arm({'joint_lift': a.show_lift})
        self.move_arm({'wrist_extension': max(a.show_ext, a.min_ext)})
        self.move_arm({'joint_wrist_pitch': 0.0})
        self.move_arm({'joint_wrist_yaw': a.side_yaw})
        self.ui.step('show', 'starting the head camera')
        self.stop_camera('none')                   # unsubscribe the wrist camera, keep it on
        self.start_camera(HEAD)
        log.info('waiting for the head camera (first frame can take ~10 s)')
        self.head_frame()
        self.aim_head(self.cube_now(T_grip_cube)[:3, 3])
        self.align_axis_across_head(T_grip_cube)
        results = []
        for face in a.faces:
            left = self.point_face_at_head(face, axes, T_grip_cube)
            self.settle(0.6)
            T_cube = self.tf('link_grasp_center') @ T_grip_cube
            # finger direction after this face's wrist turn (it rotates with the wrist)
            L = self.tf('link_gripper_fingertip_left')[:3, 3]
            R = self.tf('link_gripper_fingertip_right')[:3, 3]
            grip_dir = (R - L) / np.linalg.norm(R - L)
            self.aim_head(T_cube[:3, 3])
            self.settle(0.5)
            msgs = self.head_frame()
            bgr = self.to_bgr(msgs['color'])
            info = msgs['info']
            K = np.array(info.k).reshape(3, 3)
            T_cam = self.head_cam(info.header.frame_id)
            crop = face_crop(bgr, K, T_cam, T_cube, axes, face)
            if crop is None:
                log.warn(f'face {face}: not in front of the head camera')
                continue
            n = T_cube[:3, :3] @ np.asarray(axes[face][0], float)
            gripped = abs(n @ grip_dir) > 0.7
            t0 = time.time()
            try:
                claude = vlm_face.read_face(crop)
            except Exception as e:
                log.error(f'face {face}: Claude failed: {e}')
                claude = None
            dt = time.time() - t0
            coded = coded_read(crop)
            cv2.imwrite(os.path.join(out_dir, f'head_{face}.png'), bgr)
            cv2.imwrite(os.path.join(out_dir, f'crop_{face}.png'), crop)
            tag = ' (fingers on this face)' if gripped else ''
            log.info(f'face {face}{tag}: pointed {left:+.1f} deg off the head camera')
            log.info(f'  coded : {vlm_face._abbr(coded)}')
            if claude:
                agree = sum(x == y for ra, rb in zip(coded, claude) for x, y in zip(ra, rb))
                log.info(f'  Claude: {vlm_face._abbr(claude)}  ({dt:.1f} s, agrees {agree}/9)')
                self.ui.set(stickers={**self.ui.state.get('stickers', {}),
                                      **{f'{face}{i}': HEX[c] for i, c in
                                         enumerate([x for row in claude for x in row])}})
                results.append((face, claude, coded, gripped))
            view = bgr.copy()
            view = cv2.rotate(view, cv2.ROTATE_90_CLOCKWISE)          # head camera is sideways
            hh = min(view.shape[0], crop.shape[0])
            view[:hh, -crop.shape[1]:] = crop[:hh]
            self.ui.frame(view)
            self.ui.log(f'face {face}{tag}: Claude {vlm_face._abbr(claude) if claude else "-"}'
                        f' | coded {vlm_face._abbr(coded)}')
        self.stop_camera('none')
        self.start_camera(WRIST)
        log.info('summary: ' + '; '.join(f'{f}{"*" if g else ""} {vlm_face._abbr(c)}'
                                          for f, c, _, g in results) +
                 '   (* = fingers on that face)')
        self.ui.set(note='head camera + Claude: ' + '; '.join(
            f'{f} {vlm_face._abbr(c)}' for f, c, _, _ in results))


def main():
    faces = 'F R B L'
    if '--faces' in sys.argv:
        i = sys.argv.index('--faces')
        faces = sys.argv[i + 1]
        del sys.argv[i:i + 2]
    args = map_args()
    args.faces = faces.split()
    node = HeadFaceTest(args)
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
        if node.ui is not None:
            node.ui.close()
        if rclpy.ok():
            rclpy.shutdown()
        if hasattr(node, 'new_thread'):
            node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

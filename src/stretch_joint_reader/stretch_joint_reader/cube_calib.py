#!/usr/bin/env python3
"""Calibrate the head camera against the Rubik's cube held in the gripper, then take test pictures.

Usage (Stretch driver running, run-stop released, cube on its fixture):
    python3 cube_calib.py            # pick, collect views, solve, test pictures, place back

Why: the robot's URDF is uncalibrated, so the head camera's pose in TF is off by a few
cm. Points projected into the head image (cube_map.py) then land up to ~2 stickers off.

How:
  1. Pick the cube (same approach + grip as cube_map.py). The wrist camera, which is
     accurate, fixes where the cube sits in the gripper, so every sticker's 3D position
     is known through TF while it is held.
  2. Show the cube to the head camera in many poses (wrist rolls x head offsets so the
     cube lands in different parts of the image). In each view, find a face's 3x3 grid
     near where TF says it is and pair its 9 pixels with those 9 known 3D points.
  3. Solve one fixed correction of the head camera pose (cv2.solvePnP on all pairs,
     points expressed in the TF camera frame): T_base_cam_true = T_base_cam_tf @ T_corr.
  4. Test pictures: new views not used in the fit. Each shows the raw TF projection (red),
     the corrected projection (green) and the detected stickers (white); errors are
     measured on these views too.
  5. Place the cube back. The correction is saved to
     stretch_joint_reader/config/head_camera_correction.json; cube_map.py loads it.

Pictures and a summary go to ~/ament_ws/cube_dataset/calib_<time>/.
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
from cube_approach import HEAD, find_cube_blob
from cube_map import (CORRECTION_PATH, PITCH_M, CubeMap, parse_args as map_args, project)

OUT_ROOT = os.path.expanduser('~/ament_ws/cube_dataset')


def detect_grid_near(bgr, px_center, pitch_px, radius_stickers=4.0):
    """All 3x3 face grids found within `radius_stickers` of a pixel. Each is (9, 2) px."""
    h, w = bgr.shape[:2]
    pad = radius_stickers * pitch_px
    x0, y0 = int(max(px_center[0] - pad, 0)), int(max(px_center[1] - pad, 0))
    x1, y1 = int(min(px_center[0] + pad, w)), int(min(px_center[1] + pad, h))
    if x1 - x0 < 20 or y1 - y0 < 20:
        return []
    crop = bgr[y0:y1, x0:x1]
    area = pitch_px ** 2
    found = []
    g = cc.find_face(crop, (40, 120, 0.25 * area, 2.5 * area))[3]
    if g is not None and 0.55 < g[1] / pitch_px < 1.8:
        found.append(g[0].reshape(-1, 2) + [x0, y0])
    g = find_cube_blob(crop, min_side_px=max(10, int(1.5 * pitch_px)))
    if g is not None and 0.55 < g[1] / pitch_px < 1.8:
        found.append(g[0].reshape(-1, 2) + [x0, y0])
    return found


def match_grid(proj, det, pitch_px):
    """Pair a detected 3x3 grid with a projected one (same face).

    Shift the detection's centroid onto the projection's, then pair each projected point
    with the nearest detected one. Accept only a clean one-to-one match whose leftover
    scatter is small (same shape, just offset). Returns (9, 2) detected px in the
    projected order, or None.
    """
    shift = det.mean(axis=0) - proj.mean(axis=0)
    d = np.linalg.norm((det - shift)[None, :, :] - proj[:, None, :], axis=2)   # [proj, det]
    order = d.argmin(axis=1)
    if len(set(order)) != 9 or d[np.arange(9), order].max() > 0.45 * pitch_px:
        return None
    return det[order]


def solve_correction(p_cam, uv, K):
    """Fixed camera-frame correction from (N, 3) TF-camera-frame points and (N, 2) pixels.

    solvePnP finds T_fix with uv ~ K (R p + t); the true camera pose is
    T_base_cam_tf @ inv(T_fix). Returns inv(T_fix) as a 4x4.
    """
    ok, rvec, tvec = cv2.solvePnP(np.asarray(p_cam, np.float64), np.asarray(uv, np.float64),
                                  K, None, np.zeros(3), np.zeros(3), True,
                                  cv2.SOLVEPNP_ITERATIVE)
    if not ok:
        return None
    T_fix = np.eye(4)
    T_fix[:3, :3], _ = cv2.Rodrigues(rvec)
    T_fix[:3, 3] = tvec.ravel()
    return np.linalg.inv(T_fix)


def reproj_error(p_cam, uv, K, T_corr):
    """Per-point pixel error after applying the correction (camera-frame points)."""
    T = np.linalg.inv(T_corr)
    q = (T @ np.c_[p_cam, np.ones(len(p_cam))].T).T[:, :3]
    return np.linalg.norm(project(q, K) - uv, axis=1)


class CubeCalib(CubeMap):
    def show_and_classify(self, samples, axes, points, T_grip_cube, roll_g, out_dir):
        """Runs while the cube is held: collect views, solve, take test pictures."""
        a, log = self.args, self.get_logger()
        self.head_corr = np.eye(4)                 # calibrate from raw TF
        self.move_arm({'joint_lift': a.show_lift})
        self.move_arm({'wrist_extension': max(a.show_ext, a.min_ext)})
        self.move_arm({'joint_wrist_pitch': 0.0})
        self.move_arm({'joint_wrist_yaw': a.side_yaw})
        calib_dir = out_dir.replace('map_', 'calib_')
        os.makedirs(calib_dir, exist_ok=True)
        self.ui.step('show', 'starting the head camera')
        self.start_camera(HEAD)
        self.head_frame()

        # each side face is turned to look straight at the head camera, then the head is
        # nudged so the face lands in different parts of the image
        self.aim_head(self.cube_now(T_grip_cube)[:3, 3])
        self.align_axis_across_head(T_grip_cube)
        fit_offsets = [(0.0, 0.0), (0.10, 0.0), (-0.10, 0.0), (0.0, 0.07), (0.0, -0.07)]
        test_offsets = [(0.06, 0.05), (-0.06, -0.04)]
        views = ([('fit', f, o) for f in 'FRBL' for o in fit_offsets]
                 + [('test', f, o) for f in 'FR' for o in test_offsets])
        raw_dir = os.path.join(calib_dir, 'raw')
        os.makedirs(raw_dir, exist_ok=True)
        last_face = None

        pts3, pix, K = {'fit': [], 'test': []}, {'fit': [], 'test': []}, None
        stored = []                                # for drawing test pictures afterwards
        for k, (kind, face, (dpan, dtilt)) in enumerate(views):
            self.ui.set(status=f'{kind} view {k + 1}/{len(views)}: face {face}')
            if face != last_face:
                left = self.point_face_at_head(face, axes, T_grip_cube)
                log.info(f'face {face} pointed at the head camera ({left:+.1f} deg left)')
                last_face = face
            T_cube = self.tf('link_grasp_center') @ T_grip_cube
            self.aim_head(T_cube[:3, 3])
            if dpan or dtilt:
                self.move_arm({'joint_head_pan': self.joint('joint_head_pan') + dpan,
                               'joint_head_tilt': self.joint('joint_head_tilt') + dtilt})
            self.settle(0.6)
            msgs = self.head_frame()
            bgr = self.to_bgr(msgs['color'])
            cv2.imwrite(os.path.join(raw_dir, f'{kind}_view{k + 1:02d}_{face}.png'), bgr)
            K = np.array(msgs['info'].k).reshape(3, 3)
            T_cam = self.tf(msgs['info'].header.frame_id)
            T_cube = self.tf('link_grasp_center') @ T_grip_cube
            T_cam_base = np.linalg.inv(T_cam)
            got = 0
            for f, fpts in points.items():
                n_base = T_cube[:3, :3] @ axes[f][0]
                p_base = (T_cube @ np.c_[fpts, np.ones(9)].T).T[:, :3]
                to_cam = T_cam[:3, 3] - p_base.mean(axis=0)
                if n_base @ to_cam / np.linalg.norm(to_cam) < 0.6:   # want a square view
                    continue
                p_cam = (T_cam_base @ np.c_[p_base, np.ones(9)].T).T[:, :3]
                proj = project(p_cam, K)
                if not np.all(np.isfinite(proj)):
                    continue
                pitch_px = PITCH_M * K[0, 0] / float(np.median(p_cam[:, 2]))
                for det in detect_grid_near(bgr, proj.mean(axis=0), pitch_px):
                    m = match_grid(proj, det, pitch_px)
                    if m is not None:
                        pts3[kind].append(p_cam)
                        pix[kind].append(m)
                        stored.append((kind, k, bgr, p_cam, proj, m))
                        got += 1
                        break
            log.info(f'{kind} view {k + 1}/{len(views)}: {got} face(s) matched')
            self.ui.frame(bgr, rotate=True)

        n_fit = len(pts3['fit'])
        if n_fit < 3:
            log.error(f'only {n_fit} face matches for fitting; not enough to calibrate')
            self.ui.set(error='calibration failed: too few face matches')
            return
        P = np.concatenate(pts3['fit'])
        U = np.concatenate(pix['fit'])
        T_corr = solve_correction(P, U, K)
        if T_corr is None:
            log.error('solvePnP failed')
            return
        pitch_med = PITCH_M * K[0, 0] / float(np.median(P[:, 2]))
        summary = {'fit_faces': n_fit, 'test_faces': len(pts3['test']),
                   'pitch_px': round(pitch_med, 1)}
        for kind in ('fit', 'test'):
            if not pts3[kind]:
                continue
            Pk, Uk = np.concatenate(pts3[kind]), np.concatenate(pix[kind])
            before = reproj_error(Pk, Uk, K, np.eye(4))
            after = reproj_error(Pk, Uk, K, T_corr)
            summary[kind] = {
                'before_px': round(float(np.sqrt((before ** 2).mean())), 1),
                'after_px': round(float(np.sqrt((after ** 2).mean())), 1),
                'before_stickers': round(float(np.sqrt((before ** 2).mean())) / pitch_med, 2),
                'after_stickers': round(float(np.sqrt((after ** 2).mean())) / pitch_med, 2)}
            log.info(f'{kind}: RMS error {summary[kind]["before_px"]} px -> '
                     f'{summary[kind]["after_px"]} px '
                     f'({summary[kind]["before_stickers"]} -> {summary[kind]["after_stickers"]} '
                     f'sticker)')
        rot_deg = math.degrees(np.linalg.norm(cv2.Rodrigues(T_corr[:3, :3])[0]))
        summary['correction'] = {'rotation_deg': round(rot_deg, 2),
                                 'translation_mm': (T_corr[:3, 3] * 1000).round(1).tolist()}
        log.info(f'correction: rotation {rot_deg:.2f} deg, translation '
                 f'{summary["correction"]["translation_mm"]} mm')

        # test pictures: raw (red), corrected (green), detected (white)
        T_inv = np.linalg.inv(T_corr)
        sheet = []
        for kind, k, bgr, p_cam, proj, det in stored:
            fixed = project((T_inv @ np.c_[p_cam, np.ones(9)].T).T[:, :3], K)
            view = bgr.copy()
            for p in proj:
                cv2.circle(view, (int(p[0]), int(p[1])), 7, (0, 0, 255), 2)
            for p in fixed:
                cv2.circle(view, (int(p[0]), int(p[1])), 7, (0, 220, 0), 2)
            for p in det:
                cv2.drawMarker(view, (int(p[0]), int(p[1])), (255, 255, 255),
                               cv2.MARKER_CROSS, 10, 1)
            c = det.mean(axis=0).astype(int)
            half = int(4.5 * pitch_med)
            crop = view[max(c[1] - half, 0):c[1] + half, max(c[0] - half, 0):c[0] + half]
            crop = cv2.rotate(cv2.resize(crop, (260, 260)), cv2.ROTATE_90_CLOCKWISE)
            cv2.putText(crop, f'{kind} {k + 1}', (6, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                        (0, 255, 255), 2)
            cv2.imwrite(os.path.join(calib_dir, f'{kind}_view{k + 1:02d}.png'), view)
            if kind == 'test' or len(sheet) < 8:
                sheet.append(crop)
        if sheet:
            while len(sheet) % 4:
                sheet.append(np.zeros_like(sheet[0]))
            rows = [np.hstack(sheet[i:i + 4]) for i in range(0, len(sheet), 4)]
            cv2.imwrite(os.path.join(calib_dir, 'contact_sheet.png'), np.vstack(rows))

        good = 'test' in summary and summary['test']['after_px'] < summary['test']['before_px']
        if good:
            os.makedirs(os.path.dirname(CORRECTION_PATH), exist_ok=True)
            with open(CORRECTION_PATH, 'w') as fh:
                json.dump({'T_corr': T_corr.round(6).tolist(), 'frame': 'camera_color_optical_frame',
                           'created': time.strftime('%Y-%m-%d %H:%M:%S'), **summary}, fh, indent=2)
            log.info(f'saved head camera correction to {CORRECTION_PATH}')
        else:
            log.warn('correction did not improve the test views; NOT saved')
        with open(os.path.join(calib_dir, 'summary.json'), 'w') as fh:
            json.dump(summary, fh, indent=2)
        log.info(f'test pictures in {calib_dir}')
        self.ui.set(note=f'calibration: test RMS {summary.get("test", {}).get("before_stickers")}'
                         f' -> {summary.get("test", {}).get("after_stickers")} sticker')


def main():
    sys.argv = [sys.argv[0]] + [x for x in sys.argv[1:]]
    args = map_args()
    node = CubeCalib(args)
    try:
        node.run()
        node.stop_camera()
    except KeyboardInterrupt:
        node.get_logger().info('stopped by user')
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

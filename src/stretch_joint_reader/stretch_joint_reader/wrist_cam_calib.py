#!/usr/bin/env python3
"""Calibrate the wrist camera's mounting (a small rotation + offset of its optical frame).

The D405's TF pose is slightly off (e.g. the wrist roll servo's uncalibrated zero), so the
same object reads at different base_link positions depending on where it sits in the
image: ~3 cm apart for the cube seen near vs far, ~1.5 cm for the fixture tag seen from the
place-step view vs straight down. This script views the (static) fixture tag from ~20 arm
poses - different extensions, wrist rolls and lift heights, so the tag lands all over the
image - measures its 4 corners in 3D each time (pixel + D405 depth), and solves for the
camera correction T_corr that makes every view agree:

    corner_base = TF(base <- camera) @ T_corr @ corner_camera      (same for all views)

Saved to config/wrist_camera_correction.json (only if it clearly reduces the spread);
cube_approach.CubeApproach.tf() applies it to every wrist-camera lookup. Afterwards rerun
tag_calib.py (its tag bias should come out near zero).

Usage (driver running, run-stop released, FIXTURE EMPTY; only lift/arm/wrist move):
    python3 wrist_cam_calib.py
"""
import json
import math
import os
import sys
import time

import cv2
import numpy as np
import rclpy
from scipy.optimize import least_squares

import fixture_tag
import position_cache
from cube_approach import WRIST, WRIST_CORR_PATH, WRIST_OPTICAL, CubeApproach, build_parser


def corners_cam(corners, msgs):
    """Tag corners (4x3) in the camera frame from pixels + D405 depth, or None."""
    dm, di, info = msgs.get('depth'), msgs.get('depth_info'), msgs['info']
    if dm is None or di is None:
        return None
    depth = np.frombuffer(dm.data, np.uint16).reshape(dm.height, dm.width)
    K, Kd = np.array(info.k).reshape(3, 3), np.array(di.k).reshape(3, 3)
    c = corners.mean(axis=0)
    out = []
    for px in c + 0.85 * (corners - c):            # a bit inside the tag (valid depth)
        du = Kd[0, 2] + (px[0] - K[0, 2]) * Kd[0, 0] / K[0, 0]
        dv = Kd[1, 2] + (px[1] - K[1, 2]) * Kd[1, 1] / K[1, 1]
        u, v = int(round(du)), int(round(dv))
        if not (3 <= u < depth.shape[1] - 3 and 3 <= v < depth.shape[0] - 3):
            return None
        w = depth[v - 2:v + 3, u - 2:u + 3]
        w = w[w > 0]
        if w.size < 5:
            return None
        z = float(np.median(w)) / 1000.0
        out.append([(px[0] - K[0, 2]) * z / K[0, 0], (px[1] - K[1, 2]) * z / K[1, 1], z])
    return np.array(out)


def solve(obs, t_sigma=0.004):
    """obs: list of (T_base_cam raw 4x4, corners_cam 4x3). Returns (T_corr, rms0, rms1).

    The camera always looks down at about the same spot, so a rotation and a large
    translation explain the data almost equally well (an unconstrained fit gave 5.7 deg
    with a 0.5 m offset). The camera's position on the gripper is known well; its
    rotation is not. So the translation is held near zero by a prior (t_sigma; 0 = rotation
    only)."""
    raw = np.array([(T[:3, :3] @ P.T).T + T[:3, 3] for T, P in obs])    # N x 4 x 3
    X0 = raw.mean(axis=0)
    rms0 = float(np.sqrt(np.mean(np.sum((raw - X0) ** 2, axis=2))))

    def unpack(x):
        R = cv2.Rodrigues(x[:3])[0]
        t = x[3:6] if t_sigma > 0 else np.zeros(3)
        return R, t, x[6:].reshape(4, 3)

    def resid(x, prior=True):
        R, t, X = unpack(x)
        r = []
        for T, P in obs:
            q = (T[:3, :3] @ (R @ P.T + t[:, None])).T + T[:3, 3]
            r.append((q - X).ravel())
        if prior and t_sigma > 0:                 # weight: as if t were seen 4N times
            r.append(t / t_sigma * 0.005 * math.sqrt(len(obs)))
        return np.concatenate(r)

    x0 = np.r_[np.zeros(6), X0.ravel()]
    sol = least_squares(resid, x0, loss='soft_l1', f_scale=0.005)
    R, t, X = unpack(sol.x)
    res = resid(sol.x, prior=False).reshape(-1, 4, 3)
    rms1 = float(np.sqrt(np.mean(np.sum(res ** 2, axis=2))))
    T = np.eye(4)
    T[:3, :3], T[:3, 3] = R, t
    return T, rms0, rms1


def main():
    p = build_parser(__doc__.split('\n')[0])
    a = p.parse_args()
    a.gui, a.use_base, a.use_wrist_corr = False, False, False      # raw TF for the data
    node = CubeApproach(a)
    import hello_helpers.hello_misc as hm
    hm.HelloNode.main(node, 'wrist_cam_calib', 'wrist_cam_calib', wait_for_first_pointcloud=False)
    log = node.get_logger()
    try:
        while not node.joint_state.name:
            time.sleep(0.05)
        while not node.tf2_buffer.can_transform('base_link', 'link_grasp_center',
                                                rclpy.time.Time()):
            time.sleep(0.1)
        node.call(node.switch_to_position_mode_service)
        node.start_camera(WRIST)
        node.move_arm({'joint_lift': 1.09})
        node.move_arm({'joint_wrist_yaw': 0.0, 'joint_wrist_pitch': -1.57,
                       'joint_wrist_roll': 0.0, 'joint_gripper_finger_left': 0.5})
        node.move_arm({'wrist_extension': float(position_cache.get('tag_ext', 0.33))})
        time.sleep(0.8)
        first = fixture_tag.find_fixture(node, timeout=4.0)
        if first is None:
            log.error('fixture tag not in view (is the fixture empty?)')
            return
        # extension that puts the tag under the camera (center of the pose grid)
        T = node.tf(WRIST_OPTICAL)
        axis = T[:3, :3] @ [0, 0, 1.0]
        ground = T[:3, 3] + (first[0][2] - T[2, 3]) / axis[2] * axis
        d = node.arm_geometry()[2]
        ext0 = node.joint('wrist_extension') + float((first[0][:2] - ground[:2]) @ d)

        poses = [(1.09, e, r) for r in (-1.2, -0.6, 0.0, 0.6, 1.2)
                 for e in (-0.12, -0.06, 0.0, 0.04)]
        poses += [(1.03, e, r) for r in (-0.6, 0.0, 0.6) for e in (-0.06, 0.0)]
        obs = []
        for lift, de, roll in poses:
            ext = float(np.clip(ext0 + de, 0.02, 0.50))
            node.move_arm({'joint_lift': lift})
            node.move_arm({'wrist_extension': ext, 'joint_wrist_roll': roll})
            time.sleep(0.7)
            got = 0
            with node.lock:
                seq = node.seq
            end = time.time() + 3.0
            while time.time() < end and got < 3:
                msgs, seq = node.next_frame(seq, timeout=1.0)
                if msgs is None:
                    continue
                corners = fixture_tag.detect_tag(node.to_bgr(msgs['color']))
                if corners is None:
                    continue
                P = corners_cam(corners, msgs)
                if P is None:
                    continue
                obs.append((node.tf(msgs['info'].header.frame_id), P))
                got += 1
            log.info(f'lift {lift:.2f} ext {ext:.3f} roll {roll:+.1f}: '
                     f'{got} views' + ('' if got else ' (tag not seen)'))
        node.move_arm({'joint_wrist_roll': 0.0})
        if len(obs) < 15:
            log.error(f'only {len(obs)} views; need 15+')
            return
        np.savez(os.path.expanduser('~/ament_ws/cube_dataset/wrist_calib_obs.npz'),
                 T=np.array([o[0] for o in obs]), P=np.array([o[1] for o in obs]))
        for sig in (0.0, 0.004, 0.01):
            Tc, r0, r1 = solve(obs, sig)
            log.info(f'  fit (offset prior {sig * 1000:.0f} mm): spread {r1 * 1000:.1f} mm, '
                     f'{math.degrees(np.linalg.norm(cv2.Rodrigues(Tc[:3, :3])[0])):.2f} deg, '
                     f'{1000 * np.linalg.norm(Tc[:3, 3]):.1f} mm')
        T_corr, rms0, rms1 = solve(obs, 0.004)
        ang = math.degrees(np.linalg.norm(cv2.Rodrigues(T_corr[:3, :3])[0]))
        off = 1000 * np.linalg.norm(T_corr[:3, 3])
        log.info(f'{len(obs)} views: corner spread {rms0 * 1000:.1f} mm -> {rms1 * 1000:.1f} mm '
                 f'with a {ang:.2f} deg / {off:.1f} mm camera correction')
        if rms1 > 0.6 * rms0 or ang > 15 or off > 30:
            log.error('correction not clearly better / implausible; not saved')
            return
        os.makedirs(os.path.dirname(WRIST_CORR_PATH), exist_ok=True)
        with open(WRIST_CORR_PATH, 'w') as fh:
            json.dump(dict(T_corr=T_corr.tolist(), rms_before_mm=rms0 * 1000,
                           rms_after_mm=rms1 * 1000, views=len(obs),
                           date=time.strftime('%Y-%m-%d %H:%M')), fh, indent=2)
        log.info(f'saved {WRIST_CORR_PATH}. Now rerun tag_calib.py (bias should be ~0).')
    except KeyboardInterrupt:
        pass
    finally:
        node.stop_camera()
        if rclpy.ok():
            rclpy.shutdown()
        node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

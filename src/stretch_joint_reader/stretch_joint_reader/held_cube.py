"""Measure the cube actually held in the gripper from the wrist camera's depth image.

Gripped by its top row, the cube can pivot about the line between the fingertips and hang
tilted, or sit off-center in the fingers. The gripper's TF then says nothing about where
the cube's BOTTOM really is - and that is what lands on the fixture. Looking down, the
D405 sees the held cube's top face ~10 cm away: a plane fitted to that face gives the tilt
(its normal) and the face's extent gives its center; the bottom follows from the cube size.
"""
import math

import numpy as np

CUBE_M = 0.057


def _project(K, T_cam, p):
    q = np.linalg.inv(T_cam) @ np.r_[p, 1.0]
    return np.array([K[0, 0] * q[0] / q[2] + K[0, 2], K[1, 1] * q[1] / q[2] + K[1, 2]]), q[2]


def measure(depth, Kd, T_cam, seed_top, face_axes_xy, cube=CUBE_M):
    """Held cube's top face from a depth image (uint16 mm) in the camera frame T_cam
    (base <- camera; depth and color frames coincide on the D405).

    seed_top: where TF thinks the top-face center is (base_link). face_axes_xy: two
    horizontal unit vectors along the cube's faces (base_link xy).
    Returns dict(top, normal, tilt_deg, bottom, lowest_z, n) or dict(error=...).
    """
    half = cube / 2
    uv, zc = _project(Kd, T_cam, seed_top)
    if zc <= 0.03:
        return dict(error='top face is behind / too close to the camera')
    r = int(min(max(0.06 * Kd[0, 0] / zc, 20), 400))
    u0, u1 = int(max(uv[0] - r, 0)), int(min(uv[0] + r, depth.shape[1]))
    v0, v1 = int(max(uv[1] - r, 0)), int(min(uv[1] + r, depth.shape[0]))
    if u1 - u0 < 10 or v1 - v0 < 10:
        return dict(error='top face is outside the depth image')
    vv, uu = np.mgrid[v0:v1, u0:u1]
    z = depth[v0:v1, u0:u1].astype(float) / 1000.0
    ok = z > 0.03
    uu, vv, z = uu[ok], vv[ok], z[ok]
    pc = np.stack([(uu - Kd[0, 2]) * z / Kd[0, 0], (vv - Kd[1, 2]) * z / Kd[1, 1], z,
                   np.ones_like(z)])
    P = (T_cam @ pc)[:3].T                                   # base_link points
    d = P - seed_top
    near = (np.abs(d[:, 2]) < 0.025) & (np.linalg.norm(d[:, :2], axis=1) < 0.05)
    P = P[near]
    if len(P) < 80:
        return dict(error=f'only {len(P)} depth points near the held cube top')
    # 1. plane from the inner part (surely on the face even if the seed is ~1 cm off)
    inner = P[np.linalg.norm(P[:, :2] - seed_top[:2], axis=1) < 0.017]
    if len(inner) < 40:
        return dict(error='too few depth points on the middle of the top face')
    for _ in range(2):
        A = np.c_[inner[:, 0], inner[:, 1], np.ones(len(inner))]
        coef = np.linalg.lstsq(A, inner[:, 2], rcond=None)[0]
        res = inner[:, 2] - A @ coef
        keep = np.abs(res) < max(3 * np.std(res), 0.002)
        if keep.sum() < 30:
            break
        inner = inner[keep]
    a, b, c0 = coef
    n = np.array([-a, -b, 1.0])
    n /= np.linalg.norm(n)
    # 2. the whole face: points on that plane; center = middle of its extent along each
    #    face axis (finger edges, if any, show up symmetrically on both sides)
    on = P[np.abs(P[:, 2] - (a * P[:, 0] + b * P[:, 1] + c0)) < 0.004]
    if len(on) < 60:
        return dict(error='top face plane has too few points')
    ctr = seed_top[:2].copy()
    for ax in face_axes_xy:
        ax = np.asarray(ax, float) / np.linalg.norm(ax)
        s = (on[:, :2] - seed_top[:2]) @ ax
        lo, hi = np.percentile(s, [4, 96])
        if hi - lo > 0.6 * cube:                 # saw (most of) the face across this axis
            ctr = ctr + ax * ((lo + hi) / 2 - (ctr - seed_top[:2]) @ ax)
    top = np.r_[ctr, a * ctr[0] + b * ctr[1] + c0]
    bottom = top - n * cube
    lowest_z = bottom[2] - half * (abs(n[0]) + abs(n[1])) / max(n[2], 0.5)
    tilt = math.degrees(math.acos(min(1.0, n[2])))
    return dict(top=top, normal=n, tilt_deg=tilt, bottom=bottom, lowest_z=float(lowest_z),
                n=int(len(on)))

#!/usr/bin/env python3
"""Find the cube fixture by its ArUco tag (4x4 dictionary, ID 957) with the wrist camera.

The tag lies on the fixture's top; the cube sits centered on it. So the cube's seat is
the tag's center, at the tag's height, with the cube's faces along the tag's edges.

Usage (Stretch driver running, run-stop released; the wrist camera is started if needed):
    python3 fixture_tag.py --watch     # print the tag pose live; nothing moves
    python3 fixture_tag.py --aim       # move the EMPTY gripper 8 cm above the tag

Used by cube_tumble.py / cube_map.py to put the cube back on the fixture each time.
"""
import math
import sys
import time

import cv2
import numpy as np

TAG_DICT = cv2.aruco.DICT_4X4_1000
TAG_ID = 957


def detect_tag(bgr, tag_id=TAG_ID):
    """(4, 2) pixel corners of the fixture tag, or None."""
    det = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(TAG_DICT),
                                  cv2.aruco.DetectorParameters())
    corners, ids, _ = det.detectMarkers(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    if ids is None:
        return None
    for c, i in zip(corners, ids.ravel()):
        if int(i) == tag_id:
            return c.reshape(4, 2)
    return None


def tag_pose(corners, shot):
    """Tag center (base_link, m), yaw of its first edge (rad) and side length (m).

    The distance comes from the D405 depth image (depth and color frames coincide, so
    a color pixel maps into depth through the intrinsics). shot: frame dict with K, T
    (base<-camera), depth, depth_info. Returns None without depth there.
    """
    dmsg, dinfo = shot.get('depth'), shot.get('depth_info')
    if dmsg is None or dinfo is None:
        return None
    depth = np.frombuffer(dmsg.data, np.uint16).reshape(dmsg.height, dmsg.width)
    K, Kd, T = shot['K'], np.array(dinfo.k).reshape(3, 3), shot['T']
    c = corners.mean(axis=0)
    # median depth over the tag's inner area (shrunk toward its center)
    inner = c + 0.6 * (corners - c)
    xs, ys = inner[:, 0], inner[:, 1]
    du = lambda u: Kd[0, 2] + (u - K[0, 2]) * Kd[0, 0] / K[0, 0]
    dv = lambda v: Kd[1, 2] + (v - K[1, 2]) * Kd[1, 1] / K[1, 1]
    u0, u1 = int(max(du(xs.min()), 0)), int(min(du(xs.max()) + 1, depth.shape[1]))
    v0, v1 = int(max(dv(ys.min()), 0)), int(min(dv(ys.max()) + 1, depth.shape[0]))
    patch = depth[v0:v1, u0:u1]
    patch = patch[patch > 0]
    if patch.size < 10:
        return None
    zc = float(np.median(patch)) / 1000.0

    def to_base(px):
        p = [(px[0] - K[0, 2]) * zc / K[0, 0], (px[1] - K[1, 2]) * zc / K[1, 1], zc, 1.0]
        return (T @ p)[:3]

    pts = np.array([to_base(p) for p in corners])
    center = to_base(c)
    edge = pts[1] - pts[0]
    yaw = math.atan2(edge[1], edge[0])
    side = float(np.mean([np.linalg.norm(pts[(i + 1) % 4] - pts[i]) for i in range(4)]))
    return center, yaw, side


def find_fixture(node, timeout=6.0, shots=3):
    """Look for the tag with the wrist camera (already pointed down near the fixture).

    node: a CubeApproach (camera helpers + TF). Averages a few detections.
    Returns (center, yaw, side) or None.
    """
    from cube_approach import WRIST
    node.start_camera(WRIST)
    found = []
    end = time.time() + timeout
    seq = 0
    while time.time() < end and len(found) < shots:
        msgs, seq = node.next_frame(seq, timeout=1.0)
        if msgs is None:
            continue
        info = msgs['info']
        bgr = node.to_bgr(msgs['color'])
        corners = detect_tag(bgr)
        if corners is None:
            continue
        shot = dict(K=np.array(info.k).reshape(3, 3), T=node.tf(info.header.frame_id),
                    depth=msgs.get('depth'), depth_info=msgs.get('depth_info'))
        pose = tag_pose(corners, shot)
        if pose is not None:
            found.append(pose)
    if not found:
        return None
    center = np.median([f[0] for f in found], axis=0)
    y4 = np.array([f[1] for f in found]) * 4                   # yaw modulo 90 deg
    yaw = math.atan2(np.sin(y4).mean(), np.cos(y4).mean()) / 4
    side = float(np.median([f[2] for f in found]))
    return center, yaw, side


def look_for_fixture(node, expected_xy=None, log=None):
    """Find the fixture tag while holding the cube (the cube hides the middle of the
    view): try the current pose, then retract / extend the arm 12 cm so the fixture
    comes into view beside the cube. Restores the extension. Returns pose or None."""
    ext0 = node.joint('wrist_extension')
    pose = find_fixture(node, timeout=3.0)
    for step in (-0.12, 0.12):
        if pose is not None:
            break
        ext = ext0 + step
        if not 0.0 <= ext <= 0.50:
            continue
        node.move_arm({'wrist_extension': ext})
        node.settle(0.5)
        pose = find_fixture(node, timeout=4.0)
    if abs(node.joint('wrist_extension') - ext0) > 0.005:
        node.move_arm({'wrist_extension': ext0})
        node.settle(0.3)
    if pose is not None and expected_xy is not None:
        off = float(np.linalg.norm(pose[0][:2] - np.asarray(expected_xy)))
        if off > 0.08:
            if log:
                log.warn(f'tag found {off * 100:.0f} cm from where the fixture should be; ignoring it')
            return None
    return pose


def main():
    import rclpy
    from cube_approach import CubeApproach, build_parser
    p = build_parser(__doc__.split('\n')[0])
    p.add_argument('--watch', action='store_true', help='print the tag pose; move nothing')
    p.add_argument('--aim', action='store_true', help='move the empty gripper above the tag')
    a = p.parse_args()
    a.gui = False
    node = CubeApproach(a)
    import hello_helpers.hello_misc as hm
    hm.HelloNode.main(node, 'fixture_tag', 'fixture_tag', wait_for_first_pointcloud=False)
    try:
        while not node.joint_state.name:
            time.sleep(0.05)
        while not node.tf2_buffer.can_transform('base_link', 'link_grasp_center',
                                                rclpy.time.Time()):
            time.sleep(0.1)
        log = node.get_logger()
        if a.aim and not a.dry_run:
            node.call(node.switch_to_position_mode_service)
            node.move_arm({'joint_wrist_pitch': -1.57, 'joint_wrist_yaw': 0.0,
                           'joint_gripper_finger_left': 0.5})
        for _ in range(1 if a.aim else 1000):
            pose = find_fixture(node, timeout=4.0)
            if pose is None:
                log.info('fixture tag not in view')
                continue
            c, yaw, side = pose
            log.info(f'fixture tag at ({c[0]:+.3f}, {c[1]:+.3f}, {c[2]:+.3f}) m, '
                     f'yaw {math.degrees(yaw):+.1f} deg, side {side * 1000:.0f} mm')
            if a.aim:
                node.cube_yaw = yaw
                plan = node.plan(c, a.clearance)          # tag = the cube seat's top surface
                node.execute(plan, 'over the fixture tag')
                time.sleep(0.5)
                G = node.tf('link_grasp_center')[:3, 3]
                log.info(f'grasp center vs tag: x {1000 * (G[0] - c[0]):+.0f}  '
                         f'y {1000 * (G[1] - c[1]):+.0f} mm, {100 * (G[2] - c[2]):.1f} cm above')
    except KeyboardInterrupt:
        pass
    finally:
        node.stop_camera()
        if rclpy.ok():
            rclpy.shutdown()
        node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

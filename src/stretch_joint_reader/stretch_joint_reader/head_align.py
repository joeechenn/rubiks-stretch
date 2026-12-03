#!/usr/bin/env python3
"""Check with the head camera that the gripper (and the cube in it) is lined up with the
fixture, independent of the arm's TF and the wrist camera.

The head camera sees the fixture's ArUco tag (4x4, ID 957) and the gripper's own ArUco
markers (6x6: the two fingertips and the wrist) in ONE image. Each marker's pixel position
is compared with where TF says it should be. The head camera's own calibration error moves
every marker the same way, so it cancels in the difference

    r = (gripper marker - its TF prediction) - (fixture tag - its prediction)

which is left with the real misalignment of the gripper relative to the fixture. That
pixel error is turned into a horizontal (base_link xy) offset through the projection's
Jacobian at the gripper, assuming the error is horizontal (the lift height is accurate).

Usage (driver running; only the HEAD moves):
    python3 head_align.py --probe     # aim the head at the fixture, report what it sees
"""
import os
import sys
import time

import cv2
import numpy as np

import fixture_tag

GRIPPER_DICT = cv2.aruco.DICT_6X6_250
GRIPPER_LINKS = ('link_aruco_fingertip_left', 'link_aruco_fingertip_right',
                 'link_aruco_top_wrist', 'link_aruco_inner_wrist')
MATCH_PX = 60          # a 6x6 marker belongs to the gripper link projected within this


def detect_all(bgr):
    """{('tag', 957): px} for the fixture tag and {('grip', id): px} for 6x6 markers."""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    out = {}
    for name, dic in (('tag', fixture_tag.TAG_DICT), ('grip', GRIPPER_DICT)):
        det = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(dic),
                                      cv2.aruco.DetectorParameters())
        corners, ids, _ = det.detectMarkers(gray)
        if ids is None:
            continue
        for c, i in zip(corners, ids.ravel()):
            out[(name, int(i))] = c.reshape(4, 2)
    return out


def project_pt(K, T_base_cam, p):
    q = np.linalg.inv(T_base_cam) @ np.r_[p, 1.0]
    if q[2] <= 0.05:
        return None
    return np.array([K[0, 0] * q[0] / q[2] + K[0, 2], K[1, 1] * q[1] / q[2] + K[1, 2]])


def xy_jacobian(K, T_base_cam, p, h=0.005):
    """d(pixel)/d(base x, y) at point p (2x2)."""
    J = np.zeros((2, 2))
    for k in range(2):
        dp = np.zeros(3)
        dp[k] = h
        a, b = project_pt(K, T_base_cam, p + dp), project_pt(K, T_base_cam, p - dp)
        J[:, k] = (a - b) / (2 * h)
    return J


def measure(bgr, K, T_base_cam, tag_xyz, link_xyz):
    """Relative gripper-vs-fixture error from one head image.

    tag_xyz: fixture tag center (base_link) as the wrist camera / arm believe it.
    link_xyz: {gripper link: base_link position from TF}.
    Returns dict(offset=(dx, dy) m the gripper really is from where TF says, relative to
    the fixture; n=markers used; residual px; seen ids) or None if the tag or no gripper
    marker is visible.
    """
    found = detect_all(bgr)
    tag = found.get(('tag', fixture_tag.TAG_ID))
    if tag is None:
        return dict(error='fixture tag not visible to the head camera', seen=list(found))
    u_tag = project_pt(K, T_base_cam, tag_xyz)
    r_tag = tag.mean(axis=0) - u_tag
    pred = {l: project_pt(K, T_base_cam, p) for l, p in link_xyz.items()}
    res, used = [], []
    for (kind, i), c in found.items():
        if kind != 'grip':
            continue
        px = c.mean(axis=0)
        # the head's own offset (r_tag) applies to these too: match after removing it
        best = min(((np.linalg.norm(px - r_tag - u), l) for l, u in pred.items()
                    if u is not None), default=(1e9, None))
        if best[0] < MATCH_PX:
            res.append(px - pred[best[1]])
            used.append((i, best[1]))
    if not res:
        return dict(error='no gripper marker visible to the head camera', seen=list(found),
                    head_offset_px=r_tag.tolist())
    r = np.mean(res, axis=0) - r_tag
    G = np.mean([link_xyz[l] for _, l in used], axis=0)
    J = xy_jacobian(K, T_base_cam, G)
    e = np.linalg.lstsq(J, r, rcond=None)[0]
    return dict(offset=e, residual_px=r, n=len(used), used=used, head_offset_px=r_tag,
                tag_px=tag.mean(axis=0), seen=list(found))


def head_check(node, tag_xyz, look_at=None, save=None):
    """Switch to the head camera, aim it, measure, switch back to the wrist camera.
    node: a CubeMap (head camera helpers, TF). Returns measure()'s dict."""
    from cube_approach import HEAD, WRIST
    node.stop_camera('none')                       # unsubscribe; leave cameras running
    node.start_camera(HEAD)
    try:
        node.aim_head(np.asarray(look_at if look_at is not None else tag_xyz))
        msgs = node.head_frame()
        info = msgs['info']
        bgr = node.to_bgr(msgs['color'])
        K = np.array(info.k).reshape(3, 3)
        T = node.head_cam(info.header.frame_id)
        links = {}
        for l in GRIPPER_LINKS:
            try:
                links[l] = node.tf(l)[:3, 3]
            except Exception:
                pass
        out = measure(bgr, K, T, np.asarray(tag_xyz, float), links)
        if save:
            v = bgr.copy()
            for (kind, i), c in detect_all(bgr).items():
                cv2.polylines(v, [c.astype(int)], True, (0, 255, 0) if kind == 'tag' else
                              (255, 0, 255), 2)
                cv2.putText(v, str(i), tuple(c.mean(axis=0).astype(int)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 255), 2)
            for l, p in links.items():
                u = project_pt(K, T, p)
                if u is not None:
                    cv2.drawMarker(v, tuple(u.astype(int)), (0, 0, 255), cv2.MARKER_CROSS, 16, 2)
            u = project_pt(K, T, np.asarray(tag_xyz, float))
            if u is not None:
                cv2.drawMarker(v, tuple(u.astype(int)), (255, 0, 0), cv2.MARKER_CROSS, 22, 2)
            cv2.imwrite(save, v)
        return out
    finally:
        node.stop_camera('none')
        node.start_camera(WRIST)


def report(out):
    if 'offset' not in out:
        return f'head check: {out.get("error")} (saw {out.get("seen")})'
    e = 1000 * np.asarray(out['offset'])
    return (f'head check: gripper is ({e[0]:+.0f}, {e[1]:+.0f}) mm from where TF says, '
            f'relative to the fixture tag ({out["n"]} markers: {out["used"]}; head camera '
            f'offset {np.round(out["head_offset_px"], 1).tolist()} px)')


def main():
    import rclpy
    import hello_helpers.hello_misc as hm
    from cube_map import CubeMap, parse_args as map_args, load_head_correction
    from cube_approach import WRIST
    if '--probe' in sys.argv:
        sys.argv.remove('--probe')
    a = map_args()
    node = CubeMap(a)
    hm.HelloNode.main(node, 'head_align', 'head_align', wait_for_first_pointcloud=False)
    try:
        while not node.joint_state.name:
            time.sleep(0.05)
        while not node.tf2_buffer.can_transform('base_link', 'link_grasp_center',
                                                rclpy.time.Time()):
            time.sleep(0.1)
        node.head_corr, _ = load_head_correction()
        log = node.get_logger()
        node.start_camera(WRIST)
        pose = fixture_tag.find_fixture(node, timeout=5.0)
        if pose is None:
            log.error('wrist camera does not see the fixture tag; point the wrist down over it')
            return
        c = pose[0]
        log.info(f'fixture tag (wrist camera) at ({c[0]:+.3f}, {c[1]:+.3f}, {c[2]:+.3f}) m')
        path = os.path.expanduser('~/ament_ws/cube_dataset/head_align_probe.png')
        out = head_check(node, c, save=path)
        log.info(report(out))
        log.info(f'annotated head image: {path} (green: tag, magenta: gripper markers, '
                 f'red +: TF gripper markers, blue +: wrist-camera tag)')
    except KeyboardInterrupt:
        pass
    finally:
        node.stop_camera()
        if rclpy.ok():
            rclpy.shutdown()
        node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

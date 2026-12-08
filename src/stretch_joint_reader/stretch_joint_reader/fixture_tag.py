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
TABLE_TAG_ID = 75      # fixed reference tag on the table, beside the fixture
SCAN_TAG_ID = 957      # flat tag on the table in front of the fixture: the scan station
SIDE_TAG_ID = 0        # on the fixture's side, facing the head camera (head_align only)


def not_seat_tags():
    """Tag IDs that are never the fixture seat tag (table, station, fixture side tag)."""
    ids = {TABLE_TAG_ID, SCAN_TAG_ID, SIDE_TAG_ID}
    try:
        import position_cache
        cal = position_cache.get('side_cal')
        if isinstance(cal, dict) and 'tag_id' in cal:
            ids.add(int(cal['tag_id']))
    except Exception:
        pass
    return ids


def fixture_tag_id():
    """The fixture tag's ID: the one last auto-detected (position_cache 'tag_id'), else 957."""
    try:
        import position_cache
        return int(position_cache.get('tag_id', TAG_ID))
    except Exception:
        return TAG_ID


def set_fixture_tag_id(i):
    import position_cache
    position_cache.update(tag_id=int(i))


def detect_all_tags(bgr):
    """{id: (4, 2) corners} for every 4x4 tag in view."""
    det = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(TAG_DICT),
                                  cv2.aruco.DetectorParameters())
    corners, ids, _ = det.detectMarkers(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    return {} if ids is None else {int(i): c.reshape(4, 2) for c, i in zip(corners, ids.ravel())}


def detect_tag(bgr, tag_id=None):
    """(4, 2) pixel corners of the fixture tag, or None.

    tag_id None = the fixture tag (cached ID, set with tag_calib.py --tag-id). Its size
    does not matter (the position comes from depth)."""
    if tag_id is None:
        tag_id = fixture_tag_id()
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    det = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(TAG_DICT),
                                  cv2.aruco.DetectorParameters())
    # full size first, then 2x: a tag down in the fixture is small from the search height
    for scale in (1.0, 2.0):
        img = gray if scale == 1.0 else cv2.resize(gray, None, fx=scale, fy=scale,
                                                    interpolation=cv2.INTER_CUBIC)
        corners, ids, _ = det.detectMarkers(img)
        if ids is None:
            continue
        for c, i in zip(corners, ids.ravel()):
            if int(i) == tag_id:
                return c.reshape(4, 2) / scale
    # (An unknown tag used to be adopted as the new fixture tag here. Misreads and the
    # other tags in view kept overwriting the cached ID - 968, 441 - so the fixture tag ID
    # now only changes when set on purpose: set_fixture_tag_id() / tag_calib.py --tag-id.)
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


def find_fixture(node, timeout=6.0, shots=3, tag_id=None):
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
        corners = detect_tag(bgr, tag_id)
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


# ---------- gripper markers: which way the fingers (and so the held cube) really point ----------
GRIP_DICT = cv2.aruco.DICT_6X6_250
last_marker_note = ''          # why the last fingertip-marker measurement was (not) used
FINGER_LINKS = ('link_aruco_fingertip_left', 'link_aruco_fingertip_right')


def _rz(a):
    c, s = math.cos(a), math.sin(a)
    return np.array([[c, -s, 0], [s, c, 0], [0, 0, 1.0]])


def finger_marker_yaw(bgr, K, T_cam, finger_tf, side_m=0.02):
    """Yaw (rad, about vertical) of the fingertip marker(s) the wrist camera sees, relative to
    where TF puts them: measured = TF rotated by this yaw. Works with ONE marker (one of the
    two fingertip markers is missing on this robot). Returns (yaw, [(id, link)]) or (None, []).

    The marker's rotation comes from solvePnP (rotation does not depend on the marker size,
    so side_m need not be exact). The marker frame's in-plane axes may be labelled differently
    from the URDF link, so the 90-degree relabelling (and a flip) closest to TF is used.
    """
    global last_marker_note
    det = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(GRIP_DICT),
                                  cv2.aruco.DetectorParameters())
    corners, ids, _ = det.detectMarkers(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    if ids is None:
        last_marker_note = 'no 6x6 marker in the image'
        return None, []
    notes = []
    h = side_m / 2
    obj = np.array([[-h, h, 0], [h, h, 0], [h, -h, 0], [-h, -h, 0]], np.float32)
    Tinv = np.linalg.inv(T_cam)
    yaws, used = [], []
    for c, i in zip(corners, ids.ravel()):
        c = c.reshape(4, 2)
        px = c.mean(axis=0)
        # which fingertip: the one whose TF position projects nearest
        best = None
        for link, T in finger_tf.items():
            q = Tinv @ np.r_[T[:3, 3], 1.0]
            if q[2] <= 0.01:
                continue
            u = np.array([K[0, 0] * q[0] / q[2] + K[0, 2], K[1, 1] * q[1] / q[2] + K[1, 2]])
            d = float(np.linalg.norm(u - px))
            if best is None or d < best[0]:
                best = (d, link)
        if best is None or best[0] > 220:
            notes.append(f'id {int(i)} is {best[0] if best else -1:.0f} px from any fingertip')
            continue
        ok, rvec, _ = cv2.solvePnP(obj, c.astype(np.float32), K, None,
                                   flags=cv2.SOLVEPNP_IPPE_SQUARE)
        if not ok:
            continue
        R_meas = T_cam[:3, :3] @ cv2.Rodrigues(rvec)[0]
        R_tf = finger_tf[best[1]][:3, :3]
        cands = []
        for flip in (np.eye(3), np.diag([1.0, -1.0, -1.0])):
            for k in range(4):
                D = R_meas @ (R_tf @ flip @ _rz(k * math.pi / 2)).T
                ang = math.acos(float(np.clip((np.trace(D) - 1) / 2, -1, 1)))
                cands.append((ang, math.atan2(D[1, 0], D[0, 0])))
        ang, yaw = min(cands)
        if ang < math.radians(30):                 # labelling matched; else not trusted
            yaws.append(yaw)
            used.append((int(i), best[1]))
            notes.append(f'id {int(i)}: {math.degrees(ang):.0f} deg from TF, {best[0]:.0f} px')
        else:
            notes.append(f'id {int(i)} rotated {math.degrees(ang):.0f} deg from TF (not trusted)')
    last_marker_note = '; '.join(notes)
    if not yaws:
        return None, used
    return float(np.median(yaws)), used


def cube_vs_tag_yaw(node, timeout=4.0, frames=3):
    """With the cube held (wrist straight down) and the fixture tag in view: how far (rad,
    counter-clockwise seen from above) the held cube must turn so its faces line up with the
    tag's edges, folded to +-45 deg.

    The cube is squeezed flat between the finger pads, so its faces run along / across the
    fingertip line. Tag and fingers are measured in the SAME wrist-camera image, so an error
    in the wrist roll's zero (or in the camera's TF) moves both alike and cancels. The
    fingertip marker, when visible, corrects the finger direction TF assumes.
    Returns dict(delta, tag_yaw, finger_yaw, marker_corr, markers) or None (tag not seen).
    """
    from cube_approach import WRIST
    node.start_camera(WRIST)
    deltas, tags, fingers, corrs, used = [], [], [], [], []
    end = time.time() + timeout
    seq = 0
    while time.time() < end and len(deltas) < frames:
        msgs, seq = node.next_frame(seq, timeout=1.0)
        if msgs is None:
            continue
        info = msgs['info']
        bgr = node.to_bgr(msgs['color'])
        corners = detect_tag(bgr)
        if corners is None:
            continue
        K = np.array(info.k).reshape(3, 3)
        T_cam = node.tf(info.header.frame_id)
        pose = tag_pose(corners, dict(K=K, T=T_cam, depth=msgs.get('depth'),
                                      depth_info=msgs.get('depth_info')))
        if pose is None:
            continue
        finger_tf = {}
        for link in FINGER_LINKS:
            try:
                finger_tf[link] = node.tf(link)
            except Exception:
                pass
        corr, u = finger_marker_yaw(bgr, K, T_cam, finger_tf)
        L = node.tf('link_gripper_fingertip_left')[:3, 3]
        R = node.tf('link_gripper_fingertip_right')[:3, 3]
        finger = math.atan2(R[1] - L[1], R[0] - L[0]) + (corr or 0.0)
        d = (pose[1] - finger + math.pi / 4) % (math.pi / 2) - math.pi / 4
        deltas.append(d)
        tags.append(pose[1])
        fingers.append(finger)
        if corr is not None:
            corrs.append(corr)
            used += [x for x in u if x not in used]
    if not deltas:
        return None
    y4 = np.array(deltas) * 4
    delta = math.atan2(np.sin(y4).mean(), np.cos(y4).mean()) / 4
    return dict(delta=delta, tag_yaw=float(np.median(tags)), finger_yaw=float(np.median(fingers)),
                marker_corr=float(np.median(corrs)) if corrs else None, markers=used)


def look_for_fixture(node, expected_xy=None, log=None, tag_id=None):
    """Find the fixture tag while holding the cube (the cube hides the middle of the
    view): try the current pose, then retract / extend the arm 12 cm so the fixture
    comes into view beside the cube. Restores the extension. Returns pose or None."""
    ext0 = node.joint('wrist_extension')
    pose = find_fixture(node, timeout=3.0, tag_id=tag_id)
    for step in (-0.12, 0.12):
        if pose is not None:
            break
        ext = ext0 + step
        if not 0.0 <= ext <= 0.50:
            continue
        node.move_arm({'wrist_extension': ext})
        node.settle(0.5)
        pose = find_fixture(node, timeout=4.0, tag_id=tag_id)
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

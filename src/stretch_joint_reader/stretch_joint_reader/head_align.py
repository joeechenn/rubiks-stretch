#!/usr/bin/env python3
"""Check with the head camera that the gripper (and the cube in it) is lined up with the
fixture, independent of the arm's TF and the wrist camera.

The head camera sees a fixture ArUco tag (4x4) and the gripper's own ArUco markers (6x6:
the two fingertips and the wrist) in ONE image. Each marker's pixel position
is compared with where TF says it should be. The head camera's own calibration error moves
every marker the same way, so it cancels in the difference

    r = (gripper marker - its TF prediction) - (fixture tag - its prediction)

which is left with the real misalignment of the gripper relative to the fixture. That
pixel error is turned into a horizontal (base_link xy) offset through the projection's
Jacobian at the gripper, assuming the error is horizontal (the lift height is accurate).

Side tag: a tag flat under the seat is hidden by the held cube, so the fixture can carry a
tag on its side, facing the head camera. Its 3D position is not assumed: it is calibrated
once with the cube seated and gripped in the fixture (the gripper is then lined up by
definition). The tag position and the offset measured at that moment are stored in the
position cache ('side_cal'); later checks report the gripper offset relative to it.
    python3 cube_move_programs.py --calib-head    # grip the seated cube, calibrate, release

Usage (driver running; only the HEAD moves):
    python3 head_align.py --probe     # aim the head at the fixture, report what it sees
"""
import itertools
import os
import sys
import time

import cv2
import numpy as np

import fixture_tag
import position_cache

GRIPPER_DICT = cv2.aruco.DICT_6X6_250
GRIPPER_LINKS = ('link_aruco_fingertip_left', 'link_aruco_fingertip_right',
                 'link_aruco_top_wrist', 'link_aruco_inner_wrist')
MATCH_PX = 60          # a 6x6 marker belongs to the gripper link projected within this
FINGER_IDS = (200, 201)            # the fingertip markers (6x6)
FINGER_LINKS = ('link_aruco_fingertip_left', 'link_aruco_fingertip_right')


def detect_all(bgr):
    """{('tag', id): corners} for 4x4 tags and {('grip', id): corners} for 6x6 markers.
    Tuned for small, oblique tags (the fixture's side tag is seen at a steep angle)."""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    out = {}
    p = cv2.aruco.DetectorParameters()
    p.minMarkerPerimeterRate = 0.005
    p.polygonalApproxAccuracyRate = 0.06
    p.adaptiveThreshWinSizeMax = 53
    p.perspectiveRemovePixelPerCell = 8            # finer cell sampling for the oblique side tag
    p.perspectiveRemoveIgnoredMarginPerCell = 0.2
    big = cv2.resize(gray, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    for name, dic in (('tag', fixture_tag.TAG_DICT), ('grip', GRIPPER_DICT)):
        det = cv2.aruco.ArucoDetector(cv2.aruco.getPredefinedDictionary(dic), p)
        for img, scale in ((gray, 1.0), (big, 2.0)):        # 2x catches the small side tag
            corners, ids, _ = det.detectMarkers(img)
            if ids is None:
                continue
            for c, i in zip(corners, ids.ravel()):
                out.setdefault((name, int(i)), c.reshape(4, 2) / scale)
    return out


NOT_FIXTURE = (fixture_tag.TABLE_TAG_ID, fixture_tag.SCAN_TAG_ID)   # never the side tag


def side_cal():
    """The stored side-tag calibration (dict) or None."""
    c = position_cache.get('side_cal')
    return c if isinstance(c, dict) and 'tag_xyz' in c else None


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


def match_markers(seen, pred, spread_px=25.0):
    """Assign seen gripper markers {id: px} to predicted links {link: px} (distinct links):
    the assignment whose residuals (seen - predicted) agree best wins, since the head
    camera's error shifts every marker about the same way. Returns [(id, link, residual)]
    or [] if no assignment is consistent within spread_px."""
    ids = list(seen)
    links = [l for l, u in pred.items() if u is not None]
    best, best_cost = [], None
    for k in range(len(ids), 0, -1):                       # prefer using more markers
        for sub in itertools.combinations(ids, k):
            for perm in itertools.permutations(links, k):
                # the fingertip pair (one virtual marker) only matches the fingertip midpoint
                if any((i == 'fingers') != (l == 'fingertips (mid)') for i, l in zip(sub, perm)):
                    continue
                res = np.array([seen[i] - pred[l] for i, l in zip(sub, perm)])
                cost = float(np.max(np.linalg.norm(res - res.mean(axis=0), axis=1))) if k > 1 else 0.0
                if k > 1 and cost > spread_px:
                    continue
                if k == 1:                                  # one marker: nearest link only
                    cost = float(np.linalg.norm(res[0]))
                if best_cost is None or cost < best_cost:
                    best, best_cost = list(zip(sub, perm, res)), cost
        if best:
            return best
    return []


def measure(bgr, K, T_base_cam, tag_xyz, link_xyz, tag_id=None, tag_near_px=None):
    """Relative gripper-vs-fixture error from one head image.

    tag_xyz: fixture tag center (base_link) as the wrist camera / arm believe it.
    link_xyz: {gripper link: base_link position from TF}.
    tag_near_px: identify the tag by position instead of ID - the 4x4 tag (not the table or
    station tag) nearest tag_xyz's projection, within this many pixels (a small oblique
    tag's ID can misread).
    Returns dict(offset=(dx, dy) m the gripper really is from where TF says, relative to
    the fixture; n=markers used; residual px; seen ids), or dict(error=...).
    """
    found = detect_all(bgr)
    u_tag = project_pt(K, T_base_cam, tag_xyz)
    if tag_near_px is not None and u_tag is not None:
        near = [(np.linalg.norm(c.mean(axis=0) - u_tag), i, c) for (k, i), c in found.items()
                if k == 'tag' and i not in NOT_FIXTURE]
        near = [x for x in near if x[0] < tag_near_px]
        tag = min(near, key=lambda x: x[0])[2] if near else None
        what = f'side tag (within {tag_near_px:.0f} px of its calibrated place)'
    else:
        tag_id = fixture_tag.fixture_tag_id() if tag_id is None else tag_id
        tag = found.get(('tag', tag_id))
        what = f'fixture tag {tag_id}'
    if tag is None:
        return dict(error=f'{what} not visible to the head camera', seen=list(found))
    r_tag = tag.mean(axis=0) - u_tag
    pred = {l: project_pt(K, T_base_cam, p) for l, p in link_xyz.items()}
    seen = {i: c.mean(axis=0) for (kind, i), c in found.items() if kind == 'grip'}
    link_xyz = dict(link_xyz)
    # The soft fingers bow outward when they grip, which the arm model does not know: the
    # two fingertip markers sit much farther apart than predicted, but symmetrically, so
    # their midpoint is reliable. Use the pair as one marker when both are seen.
    if all(i in seen for i in FINGER_IDS) and all(pred.get(l) is not None for l in FINGER_LINKS):
        seen = {i: px for i, px in seen.items() if i not in FINGER_IDS}
        seen['fingers'] = np.mean([found[('grip', i)].mean(axis=0) for i in FINGER_IDS], axis=0)
        for l in FINGER_LINKS:
            pred.pop(l)
        link_xyz['fingertips (mid)'] = np.mean([link_xyz[l] for l in FINGER_LINKS], axis=0)
        pred['fingertips (mid)'] = project_pt(K, T_base_cam, link_xyz['fingertips (mid)'])
    m = match_markers(seen, pred)
    if not m:
        return dict(error='no gripper marker matched the arm model', seen=list(found),
                    head_offset_px=r_tag.tolist())
    used = [(i, l) for i, l, _ in m]
    r = np.mean([res for _, _, res in m], axis=0) - r_tag
    G = np.mean([link_xyz[l] for _, l in used], axis=0)
    J = xy_jacobian(K, T_base_cam, G)
    e = np.linalg.lstsq(J, r, rcond=None)[0]
    return dict(offset=e, residual_px=r, n=len(used), used=used, head_offset_px=r_tag,
                tag_px=tag.mean(axis=0), seen=list(found))


def _grab(node, look_at, want=None, frames=6):
    """Aim the head, grab a frame: (bgr, K, T_base_cam, depth msg, gripper link xyz).
    want(found) -> bool: keep grabbing (up to `frames`) until a frame satisfies it."""
    node.aim_head(np.asarray(look_at, float))
    for _ in range(frames):
        msgs = node.head_frame()
        if want is None or want(detect_all(node.to_bgr(msgs['color']))):
            break
    info = msgs['info']
    links = {}
    for l in GRIPPER_LINKS:
        try:
            links[l] = node.tf(l)[:3, 3]
        except Exception:
            pass
    return (node.to_bgr(msgs['color']), np.array(info.k).reshape(3, 3),
            node.head_cam(info.header.frame_id), msgs.get('depth'), links)


def _save(path, bgr, K, T, links, tag_xyz):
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
    cv2.imwrite(path, v)


def tag_point_from_depth(corners, K, T_base_cam, dmsg):
    """base_link xyz of a tag center from the (color-aligned) head depth, or None."""
    if dmsg is None or dmsg.encoding not in ('16UC1', 'mono16'):
        return None
    d = np.frombuffer(dmsg.data, np.uint16).reshape(dmsg.height, dmsg.width)
    u, v = corners.mean(axis=0)
    r = max(2, int(0.15 * np.linalg.norm(corners[0] - corners[1])))
    patch = d[max(int(v) - r, 0):int(v) + r + 1, max(int(u) - r, 0):int(u) + r + 1]
    patch = patch[patch > 0]
    if patch.size < 5:
        return None
    z = float(np.median(patch)) / 1000.0
    q = np.array([(u - K[0, 2]) * z / K[0, 0], (v - K[1, 2]) * z / K[1, 1], z, 1.0])
    return (T_base_cam @ q)[:3]


def _side_and_grip(found):
    return (any(k == 'tag' and i not in NOT_FIXTURE for k, i in found)
            and any(k == 'grip' for k, _ in found))


def calibrate_side(node, seat_xyz, save=None):
    """Cube seated in the fixture and gripped (so the gripper is lined up by definition):
    find the fixture's side tag in the head image, store its base position (head depth)
    and the offset measured against it. Returns the stored dict or raises."""
    from cube_approach import HEAD, WRIST
    node.stop_camera('none')
    node.start_camera(HEAD)
    try:
        bgr, K, T, dmsg, links = _grab(node, seat_xyz, want=_side_and_grip)
        found = detect_all(bgr)
        u_seat = project_pt(K, T, np.asarray(seat_xyz, float))
        tags = [(np.linalg.norm(c.mean(axis=0) - u_seat), i, c) for (k, i), c in found.items()
                if k == 'tag' and i not in NOT_FIXTURE and u_seat is not None]
        if not tags:
            raise RuntimeError(f'no fixture side tag in the head image (saw {list(found)})')
        _, tag_id, corners = min(tags, key=lambda t: t[0])
        xyz = tag_point_from_depth(corners, K, T, dmsg)
        if xyz is None:
            raise RuntimeError('no head depth at the side tag')
        d = np.asarray(xyz) - np.asarray(seat_xyz, float)
        if np.linalg.norm(d[:2]) > 0.08 or not -0.02 < d[2] < 0.08:
            raise RuntimeError(f'tag {tag_id} is at ({d[0]:+.3f}, {d[1]:+.3f}, {d[2]:+.3f}) m from '
                               f'the seat - not the fixture\'s side tag (misread?)')
        out = measure(bgr, K, T, xyz, links, tag_near_px=40)
        if 'offset' not in out:
            raise RuntimeError(f'calibration: {out.get("error")} (saw {out.get("seen")})')
        if not any(i == 'fingers' for i, _ in out['used']):
            raise RuntimeError(f'calibration needs both fingertip markers in view (used '
                               f'{out["used"]})')
        cal = dict(tag_id=int(tag_id), tag_xyz=[float(x) for x in xyz],
                   seat_xyz=[float(x) for x in seat_xyz],
                   offset=[float(x) for x in out['offset']], n=int(out['n']),
                   when=time.strftime('%Y-%m-%d %H:%M:%S'))
        position_cache.update(side_cal=cal)
        if save:
            _save(save, bgr, K, T, links, xyz)
        return cal
    finally:
        node.stop_camera('none')
        node.start_camera(WRIST)


def head_check(node, tag_xyz, look_at=None, save=None):
    """Switch to the head camera, aim it, measure, switch back to the wrist camera.
    node: a CubeMap (head camera helpers, TF). tag_xyz: the seat. With a side-tag
    calibration for this seat, the side tag is used and the calibrated offset removed.
    Returns measure()'s dict."""
    from cube_approach import HEAD, WRIST
    seat = np.asarray(tag_xyz, float)
    cal = side_cal()
    use_side = cal is not None and np.linalg.norm(seat[:2] - np.asarray(cal['seat_xyz'])[:2]) < 0.05
    ref = np.asarray(cal['tag_xyz'], float) if use_side else seat
    node.stop_camera('none')                       # unsubscribe; leave cameras running
    node.start_camera(HEAD)
    try:
        bgr, K, T, _, links = _grab(node, look_at if look_at is not None else seat,
                                    want=_side_and_grip if use_side else None)
        out = measure(bgr, K, T, ref, links, tag_near_px=80 if use_side else None)
        if use_side and 'offset' in out:
            out['offset'] = np.asarray(out['offset']) - np.asarray(cal['offset'])
            out['side_tag'] = cal['tag_id']
        if save:
            _save(save, bgr, K, T, links, ref)
        return out
    finally:
        node.stop_camera('none')
        node.start_camera(WRIST)


def report(out):
    if 'offset' not in out:
        return f'head check: {out.get("error")} (saw {out.get("seen")})'
    e = 1000 * np.asarray(out['offset'])
    tag = f'side tag {out["side_tag"]} (calibrated)' if 'side_tag' in out else 'the fixture tag'
    return (f'head check: gripper is ({e[0]:+.0f}, {e[1]:+.0f}) mm from where TF says, '
            f'relative to {tag} ({out["n"]} markers: {out["used"]}; head camera '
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

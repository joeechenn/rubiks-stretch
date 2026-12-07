#!/usr/bin/env python3
"""Move the Stretch gripper over a Rubik's cube in one approach (no tracking loop).

Usage (Stretch driver must be running; regular terminal, or `unset GTK_PATH` first):
    python3 cube_approach.py               # find the cube, move over it, exit
    python3 cube_approach.py --dry-run     # find and plan, print the moves, send nothing
    python3 cube_approach.py --no-gui      # headless

Procedure:
  1. Start pose: wrist pitched straight down, gripper open.
  2. WRIST camera (D405): find the cube face and get its 3D position (distance from the
     sticker size), transformed into base_link.
  3. Coarse move: lift + wrist_extension + wrist_yaw put the grasp center
     --coarse-clearance above the cube.
  4. WRIST camera again, now closer, for a precise position.
  5. Fine move with the same solver, to --clearance above the cube. Then exit, ready
     to grasp.
  With --use-head, step 2 uses the head camera (D435i + depth) instead; it needs the
  cube large and clearly visible in the head view (--head-pan / --head-tilt).
  If the cube is not visible in a stage, the script waits there until it is.

Arm commands go through move_arm(), which only accepts the joints in ALLOWED_JOINTS and
refuses base joints. The arm can only reach along one line, so the sideways
(across-the-arm) offset is corrected by shift_base(): a small forward/back translation of
the drive base (the arm sticks out of the robot's side), capped at --max-base (6 cm),
never a rotation, followed by a fresh camera measurement. --no-base disables it, leaving
only wrist_yaw (a few cm of reach, printed at start as "yaw reach").

All positions go through TF into base_link, so no camera-to-arm sign calibration is
needed. With --use-head, the head camera is stopped before the wrist camera starts (one
at a time, as the D405 drops frames when both stream).
"""
import argparse
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque

import cv2
import numpy as np
import rclpy
import rclpy.time
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import CameraInfo, Image
from std_msgs.msg import Bool
from std_srvs.srv import Trigger

import hello_helpers.hello_misc as hm

import position_cache

# cube_contour parses sys.argv when imported; hide our flags from it.
_argv, sys.argv = sys.argv, sys.argv[:1]
import cube_contour as cc   # noqa: E402  (sticker detector)
sys.argv = _argv

STICKER_PITCH_M = 0.019          # center-to-center sticker spacing of a standard 3x3 cube
WIN = 'cube approach'

# The only joints this script may command. No mobile-base joint is in here, on purpose.
ALLOWED_JOINTS = {
    'joint_lift', 'wrist_extension',
    'joint_wrist_yaw', 'joint_wrist_pitch', 'joint_wrist_roll',
    'joint_gripper_finger_left', 'joint_head_pan', 'joint_head_tilt',
}
LIMITS = {'joint_lift': (0.15, 1.09), 'wrist_extension': (0.0, 0.50),
          'joint_wrist_yaw': (-1.75, 4.0), 'joint_wrist_roll': (-3.135, 3.135),
          'joint_wrist_pitch': (-1.57, 0.5),
          'joint_head_pan': (-3.9, 1.5), 'joint_head_tilt': (-1.53, 0.79)}

# Wrist camera mounting correction (wrist_cam_calib.py): T_base_cam_true = TF @ this.
WRIST_OPTICAL = 'gripper_camera_color_optical_frame'
WRIST_CORR_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               'config', 'wrist_camera_correction.json')
_wrist_corr = None


def wrist_correction():
    """4x4 correction of the wrist camera pose (identity if never calibrated)."""
    global _wrist_corr
    if _wrist_corr is None:
        try:
            import json
            with open(WRIST_CORR_PATH) as fh:
                _wrist_corr = np.array(json.load(fh)['T_corr'], float)
        except (OSError, KeyError, ValueError):
            _wrist_corr = np.eye(4)
    return _wrist_corr


# Per-camera settings. params = (canny lo, canny hi, min area, max area) for cube_contour.
HEAD = dict(
    label='head', node='camera', rotate=True, spread_m=0.04,
    # high resolution so the cube's stickers are big enough; no pointcloud (bandwidth)
    launch=['d435i_high_resolution.launch.py', 'pointcloud.enable:=false'],
    color='/camera/color/image_raw', info='/camera/color/camera_info',
    depth='/camera/aligned_depth_to_color/image_raw', depth_info=None,
    params=(40, 120, 40, 3000))
WRIST = dict(
    label='wrist', node='gripper_camera', rotate=False, spread_m=0.01,
    # pointcloud + depth alignment make the D405 drop/freeze color frames
    launch=['d405_basic.launch.py', 'pointcloud.enable:=false', 'align_depth.enable:=false'],
    color='/gripper_camera/color/image_rect_raw', info='/gripper_camera/color/camera_info',
    # Not aligned to color (alignment is off), but on the D405 the depth and color frames
    # coincide (0.1 mm apart), so a color pixel maps into it through the intrinsics alone.
    depth='/gripper_camera/depth/image_rect_raw',
    depth_info='/gripper_camera/depth/camera_info', params=(40, 120, 150, 8000))


def build_parser(description=None):
    p = argparse.ArgumentParser(description=description or __doc__.split('\n')[0])
    p.add_argument('--dry-run', action='store_true', help='plan and print moves, send nothing')
    p.add_argument('--no-gui', dest='gui', action='store_false', help='no camera window')
    p.add_argument('--lift', type=float, default=1.09,
                   help='start lift height (m); max height so the camera sees the most')
    p.add_argument('--pitch', type=float, default=-1.5, help='wrist pitch, straight down (rad)')
    p.add_argument('--use-head', action='store_true',
                   help='use the head camera for the coarse step (default: wrist camera)')
    p.add_argument('--head-pan', type=float, default=-1.57, help='head pan for stage 1 (rad)')
    p.add_argument('--head-tilt', type=float, default=-0.9, help='head tilt for stage 1 (rad)')
    p.add_argument('--coarse-clearance', type=float, default=0.08,
                   help='grasp-center height above the cube after the head-camera move (m)')
    p.add_argument('--clearance', type=float, default=0.08,
                   help='grasp-center height above the cube after the wrist-camera move (m)')
    p.add_argument('--min-matched', type=int, default=4,
                   help='stickers the detector must really see to trust a detection')
    p.add_argument('--confirm', type=int, default=3,
                   help='consistent detections averaged per stage')
    p.add_argument('--no-wrist-corr', dest='use_wrist_corr', action='store_false',
                   help='ignore config/wrist_camera_correction.json')
    p.add_argument('--no-base', dest='use_base', action='store_false',
                   help='never move the drive base (default: small forward/back base moves '
                        'correct the sideways offset the arm cannot reach)')
    p.add_argument('--max-base', type=float, default=0.06,
                   help='largest single base translation allowed (m)')
    p.add_argument('--no-cache', dest='use_cache', action='store_false',
                   help='ignore position_cache.json (where the cube/tag were last seen)')
    p.add_argument('--no-search', dest='search', action='store_false',
                   help='do not extend the arm to look for the cube; just wait for it')
    p.add_argument('--search-step', type=float, default=0.05,
                   help='arm extension step while searching for the cube (m)')
    p.add_argument('--search-look', type=float, default=1.5,
                   help='seconds to look for the cube at each search step')
    p.add_argument('--min-cam-dist', type=float, default=0.18,
                   help='ignore detections closer than this to the camera (m); the cube is '
                        'never that close in the start pose, so these are false hits')
    p.add_argument('--use-yaw', action='store_true',
                   help='also use wrist yaw for sideways correction (pointing down it only '
                        'reaches a few cm and needs big yaw swings; off by default)')
    p.add_argument('--refine-timeout', type=float, default=4.0,
                   help='seconds to look for the cube after the first move; if it is out of '
                        'the wrist camera view (camera is beside the gripper), the first '
                        'estimate is used')
    return p


def parse_args():
    return build_parser().parse_args()


def wrap(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


def find_cube_blob(bgr, min_side_px=20, max_side_frac=0.6):
    """Find a stickerless cube's top face as one solid-colored square.

    The sticker-grid detector needs black gaps between stickers; stickerless cubes have
    none. Here: mask bright saturated colors (not the white table / black plastic), keep
    the biggest square-ish blob, then its dominant hue = the face facing the camera.
    Returns the same (centers[3,3,2], pitch_px, n) tuple as the grid detector, with
    pitch = face side / 3 (a 57 mm face = 3 x 19 mm), or None.
    """
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    h, s, v = cv2.split(hsv)
    mask = ((s > 110) & (v > 90)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    best, best_area = None, 0.0
    for c in cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
        (_, _), (w, hh), _ = cv2.minAreaRect(c)
        side = (w * hh) ** 0.5
        if side < min_side_px or side > max_side_frac * min(bgr.shape[:2]):
            continue
        area = cv2.contourArea(c)
        if not 0.5 < w / max(hh, 1.0) < 2.0 or area / max(w * hh, 1.0) < 0.6:
            continue
        if area > best_area:
            best, best_area = c, area
    if best is None:
        return None
    blob = np.zeros(mask.shape, np.uint8)
    cv2.drawContours(blob, [best], -1, 255, -1)
    dom = int(np.argmax(np.bincount(h[(blob > 0) & (mask > 0)], minlength=180)))
    dh = np.abs(h.astype(int) - dom)
    face = ((np.minimum(dh, 180 - dh) <= 10) & (blob > 0)).astype(np.uint8) * 255
    face = cv2.morphologyEx(face, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    cs = cv2.findContours(face, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]
    if not cs:
        return None
    f = max(cs, key=cv2.contourArea)
    (_, _), (w, hh), _ = cv2.minAreaRect(f)
    if min(w, hh) < min_side_px or not 0.6 < w / max(hh, 1.0) < 1.6:
        return None
    p0, p1, _, p3 = cv2.boxPoints(cv2.minAreaRect(f))
    du, dv = (p1 - p0) / 3.0, (p3 - p0) / 3.0
    centers = np.array([[p0 + (c + 0.5) * du + (r + 0.5) * dv for c in range(3)]
                        for r in range(3)])
    return centers, float((w * hh) ** 0.5) / 3.0, 9


class CubeApproach(hm.HelloNode):
    def __init__(self, args):
        hm.HelloNode.__init__(self)
        self.args = args
        self.lock = threading.Lock()
        self.msgs = {}
        self.seq = 0
        self.subs = []              # kept for callers that test it; see cam_subs
        self.cam_subs = {}          # camera label -> its subscriptions (never destroyed)
        self.active_cam = None
        self.camera_procs = []

    # ---------- safe motion (the only way this script moves the robot) ----------
    def move_arm(self, pose):
        bad = set(pose) - ALLOWED_JOINTS
        if bad:
            raise RuntimeError(f'refusing to command {sorted(bad)}: base/other joints disabled')
        pose = {j: float(np.clip(v, *LIMITS[j])) if j in LIMITS else float(v)
                for j, v in pose.items()}
        text = ', '.join(f'{j}={v:.3f}' for j, v in pose.items())
        if self.args.dry_run:
            self.get_logger().info(f'[dry-run] would move {text}')
            return
        # A run-stopped robot ignores commands; carrying on would resume mid-move the
        # moment the run-stop is released. Stop the script instead.
        if getattr(getattr(self, 'mode', None), 'data', '') == 'runstopped':
            raise RuntimeError(f'robot is run-stopped; not sending {text}')
        self.get_logger().info(f'move {text}')
        self.move_to_pose(pose, blocking=True)
        if getattr(getattr(self, 'mode', None), 'data', '') == 'runstopped':
            raise RuntimeError(f'robot was run-stopped during {text}')

    def recheck_cube(self, expect, timeout=None, jump=0.015):
        """Close-range re-measure of the cube, guarded against the grid fitter locking onto
        the wrong center sticker (seen on the robot: ~1 sticker = 20-30 mm jumps, with a
        bogus yaw). The cube does not move during a pick and base odometry errs < ~1 cm, so a
        reading more than `jump` from `expect` is rejected and the previous position AND
        yaw are kept. Returns the accepted reading, or None (no reading / rejected)."""
        a = self.args
        yaw0 = getattr(self, 'cube_yaw', None)
        got = self.find_cube(WRIST, stop=False, timeout=timeout or a.refine_timeout)
        if got is None or expect is None:
            return got
        d = float(np.linalg.norm(np.asarray(got[:2]) - np.asarray(expect[:2])))
        if d > jump:
            self.get_logger().warn(f'ignoring a cube reading {d * 1000:.0f} mm from the current '
                                   f'estimate (grid fit on the wrong sticker?)')
            self.cube_yaw = yaw0
            return None
        return got

    def shift_base(self, dx, why=''):
        """Translate the drive base dx metres along its forward axis (base_link x). The arm
        sticks out of the robot's side, so this moves the gripper sideways across the arm's
        line - the one direction the arm itself cannot reach. This is the ONLY base motion in
        these scripts: translation only (never rotation), capped at --max-base, off with
        --no-base. Returns the distance actually commanded (0 if none)."""
        a, log = self.args, self.get_logger()
        if not getattr(a, 'use_base', False) or abs(dx) < 0.004:
            return 0.0
        if abs(dx) > a.max_base:
            log.warn(f'base correction {dx * 1000:+.0f} mm is over the {a.max_base * 1000:.0f} mm '
                     f'cap; moving the cap and re-measuring')
            dx = math.copysign(a.max_base, dx)
        if getattr(self, 'runstopped', False):
            raise RuntimeError('run-stopped; not moving the base')
        log.info(f'base: {"forward" if dx > 0 else "back"} {abs(dx) * 1000:.0f} mm'
                 + (f' ({why})' if why else ''))
        if a.dry_run:
            return dx
        self.move_to_pose({'translate_mobile_base': float(dx)}, blocking=True)
        time.sleep(0.5)                            # let TF / odometry settle
        return dx

    def joint(self, name):
        js = self.joint_state
        if name == 'wrist_extension':
            return hm.get_wrist_state(js)[0]
        return js.position[js.name.index(name)]

    def call(self, client):
        fut = client.call_async(Trigger.Request())
        while not fut.done() and rclpy.ok():
            time.sleep(0.02)

    # ---------- cameras ----------
    def start_camera(self, cam):
        """Launch the camera unless it is already running; subscribe to its topics."""
        end = time.time() + 3.0       # discovery takes a moment; don't start a duplicate
        running = False
        while time.time() < end and not running:
            running = (self.count_publishers(cam['color']) > 0
                       or cam['node'] in self.get_node_names())
            time.sleep(0.2)
        if running:
            self.get_logger().info(f'{cam["label"]} camera already running')
        else:
            self.get_logger().info(f'starting {cam["label"]} camera: {" ".join(cam["launch"])}')
            proc = subprocess.Popen(['ros2', 'launch', 'stretch_core'] + cam['launch'],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    start_new_session=True)   # own group: kill node with it
            self.camera_procs.append((cam['label'], proc))
        # Subscriptions are created once per camera and never destroyed: destroying one
        # from this thread while the executor spins in another crashes the spin thread
        # (rclpy handle race), which then hangs every blocking move. Frames from the
        # camera that is not active are ignored instead.
        with self.lock:
            self.msgs = {}
            self.active_cam = cam['label']
        if cam['label'] not in self.cam_subs:
            subs = []
            for key in ('color', 'info', 'depth', 'depth_info'):
                if cam.get(key):
                    mtype = CameraInfo if key in ('info', 'depth_info') else Image
                    subs.append(self.create_subscription(
                        mtype, cam[key],
                        lambda m, k=key, c=cam['label']: self.on_msg(k, m, c),
                        qos_profile_sensor_data))
            self.cam_subs[cam['label']] = subs
        self.subs = self.cam_subs[cam['label']]

    def stop_camera(self, label=None):
        """Stop listening (frames are ignored until start_camera); stop camera processes we
        launched (all, or the one named; label 'none' stops none)."""
        with self.lock:
            self.active_cam = None
            self.msgs = {}
        self.subs = []
        keep = []
        for name, proc in self.camera_procs:
            if label is not None and name != label:
                keep.append((name, proc))
                continue
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGINT)
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    pass
                os.killpg(pgid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.camera_procs = keep

    def on_msg(self, key, msg, cam=None):
        with self.lock:
            if cam is not None and cam != self.active_cam:
                return
            self.msgs[key] = msg
            if key == 'color':
                self.seq += 1

    def next_frame(self, after_seq, timeout=1.0):
        end = time.time() + timeout
        while time.time() < end and rclpy.ok():
            with self.lock:
                if self.seq > after_seq and 'color' in self.msgs and 'info' in self.msgs:
                    return dict(self.msgs), self.seq
            time.sleep(0.005)
        return None, after_seq

    @staticmethod
    def to_bgr(msg):
        # Built by hand: cv_bridge conflicts with the pip OpenCV here.
        img = np.frombuffer(msg.data, np.uint8).reshape(msg.height, msg.width, 3)
        return img[:, :, ::-1].copy() if msg.encoding == 'rgb8' else img.copy()

    # ---------- perception: pixel -> base_link ----------
    def locate(self, cam, msgs):
        """Return (cube point in base_link or None, view to show, grid or None, note)."""
        frame = self.to_bgr(msgs['color'])
        view = cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE) if cam['rotate'] else frame
        grid = cc.find_face(view, cam['params'])[3]
        kind = 'grid'
        if grid is None or grid[2] < self.args.min_matched:
            grid = find_cube_blob(view)            # stickerless cube: one solid color face
            kind = 'blob'
            if grid is None:
                return None, view, None, 'no cube'
        centers, pitch, _ = grid
        u, v = centers[1, 1]
        if cam['rotate']:                          # back to the camera's own pixel frame
            u, v = v, frame.shape[0] - 1 - u
        info = msgs['info']
        fx, fy, cx, cy = info.k[0], info.k[4], info.k[2], info.k[5]

        z, how = None, 'size'
        dmsg = msgs.get('depth')
        if dmsg is not None and dmsg.encoding in ('16UC1', 'mono16'):
            depth = np.frombuffer(dmsg.data, np.uint16).reshape(dmsg.height, dmsg.width)
            du, dv, scale = u, v, 1.0
            dinfo = msgs.get('depth_info')
            if (dmsg.height, dmsg.width) != frame.shape[:2]:
                if dinfo is None:
                    depth = None
                else:                              # same optical center: rescale intrinsics
                    Kd = dinfo.k
                    du = Kd[2] + (u - cx) * Kd[0] / fx
                    dv = Kd[5] + (v - cy) * Kd[4] / fy
                    scale = Kd[0] / fx
            if depth is not None:
                r = max(2, int(0.3 * pitch * scale))
                patch = depth[max(int(dv) - r, 0):int(dv) + r + 1,
                              max(int(du) - r, 0):int(du) + r + 1]
                patch = patch[patch > 0]
                if patch.size:
                    zd = float(np.median(patch)) / 1000.0
                    if 0.05 < zd < 2.0:
                        z, how = zd, 'depth'
        if z is None:                              # sticker size gives the distance
            z = fx * STICKER_PITCH_M / pitch
        if z < self.args.min_cam_dist:
            return None, view, grid, f'false hit {z:.2f} m from the camera'

        def to_cam(px, py):
            return np.array([(px - cx) * z / fx, (py - cy) * z / fy, z, 1.0])

        try:
            T = self.tf(info.header.frame_id)      # includes the wrist camera correction
        except RuntimeError:
            return None, view, grid, 'no TF'
        p = (T @ to_cam(u, v))[:3]
        if not (-0.2 < p[2] < 1.3 and np.linalg.norm(p[:2]) < 1.5):
            return None, view, grid, 'implausible position'

        # Cube yaw: direction of one grid row in base_link, folded into [-45, 45) deg
        # (a square face looks the same every 90 deg).
        a_px, b_px = centers[1, 0], centers[1, 2]
        if cam['rotate']:
            a_px = (a_px[1], frame.shape[0] - 1 - a_px[0])
            b_px = (b_px[1], frame.shape[0] - 1 - b_px[0])
        edge = (T @ to_cam(*b_px))[:2] - (T @ to_cam(*a_px))[:2]
        yaw = math.atan2(edge[1], edge[0])
        self.last_yaw = (yaw + math.pi / 4) % (math.pi / 2) - math.pi / 4
        # keep the frame + camera pose so callers can sample the cube's colors later
        self.last_shot = dict(frame=frame, K=np.array(info.k).reshape(3, 3), T=T,
                              cam=cam['label'], pitch_px=pitch, depth=msgs.get('depth'),
                              depth_info=msgs.get('depth_info'), grid=grid,
                              t=time.time())
        return p, view, grid, f'{kind}, {how} z={z:.2f} m'

    def find_cube(self, cam, stop=True, timeout=None):
        """Wait until the cube is seen consistently; return its base_link point.

        Waits forever by default; with `timeout` (s) returns None if not found in time.
        """
        a = self.args
        self.start_camera(cam)
        recent = deque(maxlen=a.confirm)
        yaws = deque(maxlen=a.confirm)
        seq, last_warn = 0, 0.0
        end = None if timeout is None else time.time() + timeout
        try:
            while rclpy.ok():
                if end is not None and time.time() > end:
                    return None
                msgs, seq = self.next_frame(seq)
                if msgs is None:
                    if time.time() - last_warn > 5.0:
                        self.get_logger().warn(f'no frames on {cam["color"]} yet')
                        last_warn = time.time()
                    self.show(None, f'{cam["label"]}: waiting for camera...', cc.WHITE)
                    continue
                p, view, grid, note = self.locate(cam, msgs)
                if p is None:
                    if time.time() - last_warn > 3.0:
                        self.get_logger().info(f'{cam["label"]} camera: {note}, waiting')
                        last_warn = time.time()
                    recent.clear()
                    yaws.clear()
                    self.show(view, f'{cam["label"]}: {note} - waiting', cc.RED, grid)
                    continue
                recent.append(p)
                yaws.append(self.last_yaw)
                self.show(view, f'{cam["label"]}: cube {len(recent)}/{a.confirm}  {note}',
                          cc.GREEN, grid)
                if len(recent) == a.confirm:
                    pts = np.array(recent)
                    med = np.median(pts, axis=0)
                    if np.max(np.linalg.norm(pts - med, axis=1)) < cam['spread_m']:
                        # average yaw on the 90-degree circle (4x angle trick)
                        y4 = np.array(yaws) * 4
                        self.cube_yaw = math.atan2(np.sin(y4).mean(), np.cos(y4).mean()) / 4
                        self.get_logger().info(
                            f'{cam["label"]} camera: cube at base_link '
                            f'({med[0]:+.3f}, {med[1]:+.3f}, {med[2]:+.3f}) m, '
                            f'yaw {math.degrees(self.cube_yaw):+.1f} deg [{note}]')
                        return med
            raise KeyboardInterrupt
        finally:
            if stop:
                self.stop_camera(cam['label'])

    def show(self, view, text, color, grid=None):
        if not self.args.gui:
            return
        view = np.zeros((480, 640, 3), np.uint8) if view is None else view.copy()
        if grid is not None:
            centers, pitch, _ = grid
            for q in centers.reshape(-1, 2):
                cv2.circle(view, (int(q[0]), int(q[1])), 5, color, 2)
            cv2.drawContours(view, [cc.grid_box(centers, pitch)], -1, cc.RED, 2)
        cv2.putText(view, text, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
        cv2.imshow(WIN, view)
        if cv2.waitKey(1) & 0xFF == ord('q'):
            raise KeyboardInterrupt

    def search_cube(self):
        """Look for the cube; if it isn't in view, step the arm out (and back) until it is.

        The wrist camera looks straight down, so extending the arm sweeps its view along
        the arm's line. Sweeps back and forth between the extension limits until found.
        """
        a = self.args
        log = self.get_logger()
        if not a.search or a.dry_run:
            return self.find_cube(WRIST, stop=False)
        lo, hi = LIMITS['wrist_extension']
        cached = position_cache.get('cube_ext') if a.use_cache else None
        if cached is not None and abs(cached - self.joint('wrist_extension')) > 0.01:
            log.info(f'looking first where the cube was last time (arm extension {cached:.2f} m)')
            self.move_arm({'wrist_extension': float(np.clip(cached, lo, hi))})
            time.sleep(0.3)
        ext = self.joint('wrist_extension')
        direction = 1.0
        while rclpy.ok():
            cube = self.find_cube(WRIST, stop=False, timeout=a.search_look)
            if cube is not None:
                if a.use_cache:          # where the camera spots it from: next run looks here
                    position_cache.update(cube_ext=self.joint('wrist_extension'), cube_xyz=cube)
                return cube
            nxt = ext + direction * a.search_step
            if not lo <= nxt <= hi:                # hit a limit: sweep the other way
                direction = -direction
                nxt = ext + direction * a.search_step
            ext = float(np.clip(nxt, lo, hi))
            log.info(f'cube not in view; searching: arm extension {ext:.2f} m')
            self.move_arm({'wrist_extension': ext})
            time.sleep(0.3)                        # let the view settle after the move
        raise KeyboardInterrupt

    # ---------- planning: cube point -> lift / extension / yaw ----------
    def tf(self, frame):
        T, _ = hm.get_p1_to_p2_matrix(frame, 'base_link', self.tf2_buffer, timeout_s=1.0)
        if T is None:
            raise RuntimeError(f'no TF from {frame} to base_link')
        if frame == WRIST_OPTICAL and getattr(self.args, 'use_wrist_corr', True):
            T = T @ wrist_correction()             # wrist_cam_calib.py's mounting fix
        return T

    def arm_geometry(self):
        """Current grasp center G, yaw pivot P, extension direction d, yaw sense s."""
        G = self.tf('link_grasp_center')[:3, 3]
        Ty = self.tf('link_wrist_yaw')
        P = Ty[:3, 3]
        d = (self.tf('link_arm_l0')[:3, :3] @ [0, 0, 1])[:2]   # joint_arm_l0 axis is +z
        d = d / np.linalg.norm(d)
        # joint_wrist_yaw axis is -z of link_wrist_yaw; +1 = positive yaw turns CCW from above
        s = 1.0 if (Ty[:3, :3] @ [0, 0, -1])[2] > 0 else -1.0
        return G, P, d, s

    def plan(self, cube, clearance):
        """Joint goals that put the grasp center `clearance` above `cube`, + residuals."""
        G, P, d, s = self.arm_geometry()
        n = np.array([-d[1], d[0]])                # across the arm (CCW from d)
        R, Q = G[:2] - P[:2], cube[:2] - P[:2]
        r = float(np.linalg.norm(R))
        psi_cur = math.atan2(R @ n, R @ d)
        q_d, q_n = float(Q @ d), float(Q @ n)
        ext, yaw, lift = (self.joint(j) for j in ('wrist_extension', 'joint_wrist_yaw',
                                                  'joint_lift'))

        options = []
        if r > 0.005 and self.args.use_yaw:
            base = math.asin(float(np.clip(q_n / r, -1.0, 1.0)))
            for psi in (base, math.pi - base):
                for k in (-1, 0, 1):
                    y = yaw + s * wrap(psi - psi_cur) + 2 * math.pi * k
                    if LIMITS['joint_wrist_yaw'][0] <= y <= LIMITS['joint_wrist_yaw'][1]:
                        options.append((psi, y))
        if not options:                            # yaw can't help: keep the current yaw
            options = [(psi_cur, yaw)]

        def score(o):
            psi, y = o
            e = ext + q_d - r * math.cos(psi)
            over = max(0.0, LIMITS['wrist_extension'][0] - e, e - LIMITS['wrist_extension'][1])
            return (over > 1e-3, abs(y - yaw))

        psi, yaw_goal = min(options, key=score)
        ext_goal = ext + q_d - r * math.cos(psi)
        lift_goal = lift + (cube[2] + clearance - G[2])
        side_left = q_n - r * math.sin(psi)        # what yaw could not cover
        return dict(lift=lift_goal, ext=ext_goal, yaw=yaw_goal, side_left=side_left,
                    ext_clipped=not (LIMITS['wrist_extension'][0] <= ext_goal
                                     <= LIMITS['wrist_extension'][1]), yaw_reach=r)

    def execute(self, plan, name):
        a = self.args
        self.get_logger().info(
            f'{name} move: lift {plan["lift"]:.3f}, extension {plan["ext"]:.3f}, '
            f'yaw {plan["yaw"]:.2f} rad; sideways offset yaw could not reach: '
            f'{plan["side_left"] * 1000:+.0f} mm')
        if abs(plan['side_left']) > 0.01:
            self.get_logger().warn('cube is off the arm line by more than yaw can reach; '
                                   'move the cube toward the arm line for a centered grasp')
        if plan['ext_clipped']:
            self.get_logger().warn('extension goal is outside 0-0.50 m; clipped')
        going_up = plan['lift'] > self.joint('joint_lift') or a.dry_run
        arm = {'wrist_extension': plan['ext'], 'joint_wrist_yaw': plan['yaw']}
        # Go up before reaching out, and reach out before going down.
        if going_up:
            self.move_arm({'joint_lift': plan['lift']})
            self.move_arm(arm)
        else:
            self.move_arm(arm)
            self.move_arm({'joint_lift': plan['lift']})

    # ---------- procedure ----------
    def run(self):
        a = self.args
        hm.HelloNode.main(self, 'cube_approach', 'cube_approach',
                          wait_for_first_pointcloud=False)
        self.runstopped = None
        self.create_subscription(Bool, '/is_runstopped',
                                 lambda m: setattr(self, 'runstopped', m.data), 1)
        if a.gui:
            cv2.namedWindow(WIN, cv2.WINDOW_NORMAL)
        if a.dry_run:
            self.get_logger().info('DRY RUN: nothing will move')
        else:
            # Don't move until the driver reports position mode (e.g. not run-stopped).
            last = 0.0
            while rclpy.ok():
                self.call(self.switch_to_position_mode_service)
                time.sleep(0.5)
                mode = getattr(self.mode, 'data', '')
                if mode == 'position' and self.runstopped is False:
                    break
                if time.time() - last > 3.0:
                    why = ('RUN-STOPPED: press the run-stop button on the robot to release it'
                           if self.runstopped else f'robot mode is "{mode}", waiting for position')
                    self.get_logger().warn(why)
                    last = time.time()
        while not self.joint_state.name and rclpy.ok():
            time.sleep(0.05)
        end = time.time() + 15.0                   # TF fills in a moment after startup
        while rclpy.ok() and not self.tf2_buffer.can_transform(
                'base_link', 'link_grasp_center', rclpy.time.Time()):
            if time.time() > end:
                raise RuntimeError('no TF from link_grasp_center to base_link after 15 s')
            time.sleep(0.1)

        self.get_logger().info('start pose (base disabled)')
        self.move_arm({'joint_lift': a.lift})
        self.move_arm({'joint_wrist_yaw': 0.0, 'joint_wrist_pitch': a.pitch,
                       'joint_wrist_roll': 0.0, 'joint_gripper_finger_left': 0.5})
        if a.use_head:
            self.move_arm({'joint_head_pan': a.head_pan, 'joint_head_tilt': a.head_tilt})
        G, P, _, _ = self.arm_geometry()
        self.get_logger().info(f'yaw reach (sideways correction available): '
                               f'+-{np.linalg.norm(G[:2] - P[:2]) * 100:.1f} cm')

        if a.use_head:
            cube = self.find_cube(HEAD)
        else:
            cube = self.search_cube()                 # keeps the D405 on for the fine step
        self.execute(self.plan(cube, a.coarse_clearance),
                     'coarse (%s camera)' % ('head' if a.use_head else 'wrist'))

        time.sleep(0.5)                            # let the arm settle before looking again
        first = cube
        cube = self.recheck_cube(first)           # keep the camera on; guard bad fits
        if cube is None:
            # Over the cube the wrist camera (mounted beside the gripper) can't see it;
            # the base never moved, so the first base_link estimate is still valid.
            self.get_logger().info('cube out of the wrist camera view up close; '
                                   'using the first estimate')
            cube = first
        self.cube = cube                           # top-face center, base_link (for picking)
        self.execute(self.plan(cube, a.clearance), 'fine (wrist camera)')

        # Center the gripper on the cube's middle (the top-middle stickers) from the close
        # view: re-measure, then fix along the arm (extension) and across it (drive base,
        # forward/back), until within 3 mm in both directions.
        for _ in range(3):
            if a.dry_run:
                break
            time.sleep(0.3)
            again = self.recheck_cube(cube)
            if again is not None:
                cube = again
            G = self.tf('link_grasp_center')[:3, 3]
            err = cube[:2] - G[:2]
            # done: within 3 mm, or the across part is under the base's 4 mm deadband
            # (nothing more could move) and along is within 3 mm
            if np.linalg.norm(err) < 0.003 or (abs(err[0]) < 0.0045 and abs(err[1]) < 0.003):
                self.get_logger().info(f'gripper centered on the cube: {err[0] * 1000:+.0f} / '
                                       f'{err[1] * 1000:+.0f} mm')
                break
            dx = self.shift_base(float(err[0]), 'center the gripper over the cube')
            cube = cube - [dx, 0.0, 0.0]          # base_link moved with the base
            self.execute(self.plan(cube, a.clearance), 'center over the cube')
            self.cube = cube

        if a.dry_run:
            self.get_logger().info('dry run done (nothing moved)')
            return
        time.sleep(0.5)                            # let TF catch up with the last move
        G = self.tf('link_grasp_center')[:3, 3]
        err = G - (cube + [0, 0, a.clearance])
        self.get_logger().info(
            f'done: grasp center vs target  x {err[0] * 1000:+.0f}  y {err[1] * 1000:+.0f}  '
            f'z {err[2] * 1000:+.0f} mm. Ready to grasp.')


def main():
    args = parse_args()
    node = CubeApproach(args)
    try:
        node.run()
    except KeyboardInterrupt:
        node.get_logger().info('stopped by user')
    finally:
        node.stop_camera()
        cv2.destroyAllWindows()
        if rclpy.ok():
            rclpy.shutdown()
        node.new_thread.join()


if __name__ == '__main__':
    main()

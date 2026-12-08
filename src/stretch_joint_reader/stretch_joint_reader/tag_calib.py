#!/usr/bin/env python3
"""Measure how far off the wrist camera reads the fixture tag from the place-step view.

During placing the held cube hides the middle of the wrist view, so the tag is measured
while it sits well off to the side of the image. There, a small error in the camera's
rotation (e.g. the wrist roll servo's uncalibrated zero) turns into a sideways position
error of ~1 cm. Seen straight down, with the tag under the camera, the same error barely
matters. This script measures the tag both ways and saves the difference:

    tag_bias = (straight-down reading) - (place-view reading)       [base_link x, y; m]

in cube_dataset/position_cache.json. cube_to_fixture.py adds it to every place-view tag
reading.

Usage (driver running, run-stop released, CUBE OFF THE FIXTURE; only lift/arm/wrist move,
never the base):
    python3 tag_calib.py                 # place view at the cached tag extension (0.33 m)
    python3 tag_calib.py --place-ext 0.33
    python3 tag_calib.py --tag-id 43     # set which tag is the fixture's, then calibrate
"""
import math
import sys
import time

import numpy as np
import rclpy

import fixture_tag
import position_cache
from cube_approach import WRIST, CubeApproach, build_parser


def average_pose(node, n=3, shots=4):
    """Median of several find_fixture() results: (center xyz, yaw) or None."""
    got = []
    for _ in range(n):
        p = fixture_tag.find_fixture(node, timeout=3.0, shots=shots)
        if p is not None:
            got.append(p)
    if not got:
        return None
    return np.median([g[0] for g in got], axis=0), float(np.median([g[1] for g in got]))


def main():
    p = build_parser(__doc__.split('\n')[0])
    p.add_argument('--place-ext', type=float, default=None,
                   help='arm extension for the place view (default: cached tag_ext or 0.33)')
    p.add_argument('--place-lift', type=float, default=1.09, help='lift for both views (m)')
    p.add_argument('--tag-id', type=int, default=None,
                   help='the fixture tag\'s ID (4x4); saved as the fixture tag before measuring')
    a = p.parse_args()
    if a.tag_id is not None:
        fixture_tag.set_fixture_tag_id(a.tag_id)
    a.gui = False
    a.use_base = False                            # calibration never moves the base
    node = CubeApproach(a)
    import hello_helpers.hello_misc as hm
    hm.HelloNode.main(node, 'tag_calib', 'tag_calib', wait_for_first_pointcloud=False)
    log = node.get_logger()
    try:
        while not node.joint_state.name:
            time.sleep(0.05)
        while not node.tf2_buffer.can_transform('base_link', 'link_grasp_center',
                                                rclpy.time.Time()):
            time.sleep(0.1)
        node.call(node.switch_to_position_mode_service)
        place_ext = a.place_ext if a.place_ext is not None else position_cache.get('tag_ext', 0.33)
        node.start_camera(WRIST)

        # 1. place view: same lift / extension / wrist as cube_to_fixture's tag search
        node.move_arm({'joint_lift': a.place_lift})
        node.move_arm({'joint_wrist_yaw': 0.0, 'joint_wrist_pitch': -1.57,
                       'joint_wrist_roll': 0.0})
        node.move_arm({'joint_gripper_finger_left': 0.5})   # on its own: combined, it was skipped
        A = None
        for ext in [float(place_ext)] + [e for e in np.arange(0.05, 0.501, 0.07)
                                         if abs(e - place_ext) > 0.03]:
            node.move_arm({'wrist_extension': float(ext)})
            time.sleep(0.8)
            A = average_pose(node)
            if A is not None:
                place_ext = float(ext)
                position_cache.update(tag_ext=place_ext, tag_xyz=A[0])
                break
            log.info(f'no tag in view at extension {ext:.2f} m')
        if A is None:
            log.error('no fixture tag anywhere along the arm (is the fixture empty?)')
            return
        log.info(f'place view (ext {place_ext:.2f} m): tag at ({A[0][0]:+.4f}, {A[0][1]:+.4f}) m')

        # 2. straight down: move the arm until the camera's optical axis hits the tag
        B = A
        for _ in range(3):
            T = node.tf('gripper_camera_color_optical_frame')
            pos, axis = T[:3, 3], T[:3, :3] @ [0, 0, 1.0]
            t = (B[0][2] - pos[2]) / axis[2]
            ground = pos + t * axis                   # where the optical axis meets the tag
            d = node.arm_geometry()[2]
            delta = float((B[0][:2] - ground[:2]) @ d)
            off = float(np.linalg.norm(B[0][:2] - ground[:2]))
            log.info(f'tag {off * 1000:.0f} mm from the image center '
                     f'({delta * 1000:+.0f} mm along the arm)')
            if abs(delta) < 0.004:
                break
            ext_ok = node.joint('wrist_extension')
            step = delta
            B2 = None
            for _ in range(3):                        # tag hidden by the gripper: back off
                node.move_arm({'wrist_extension': ext_ok + step})
                time.sleep(0.8)
                B2 = average_pose(node)
                if B2 is not None:
                    break
                step /= 2
                log.info(f'tag hidden there; trying {step * 1000:+.0f} mm from the last view')
            if B2 is None:
                node.move_arm({'wrist_extension': ext_ok})
                time.sleep(0.8)
                log.warn(f'could not get the tag closer than {off * 1000:.0f} mm to the image '
                         f'center; using that view')
                break
            B = B2
        log.info(f'straight down: tag at ({B[0][0]:+.4f}, {B[0][1]:+.4f}) m')

        bias = (B[0][:2] - A[0][:2])
        dyaw = math.degrees((B[1] - A[1] + math.pi / 4) % (math.pi / 2) - math.pi / 4)
        log.info(f'tag_bias = ({bias[0] * 1000:+.1f}, {bias[1] * 1000:+.1f}) mm '
                 f'(base x, y); yaw difference {dyaw:+.1f} deg')
        if np.linalg.norm(bias) > 0.04:
            log.error('bias over 4 cm is implausible; not saving it')
            return
        position_cache.update(tag_bias=bias, tag_bias_ext=float(place_ext),
                              tag_bias_yaw_deg=dyaw)
        log.info(f'saved to {position_cache.PATH}; cube_to_fixture.py will apply it')

        # 3. table reference: hover exactly where cube_to_fixture hovers before lowering
        #    (gripper over the fixture, cube-height + clearance) and measure the fixture tag
        #    and the table tag in the same view. The base only ever translates, so the
        #    vector table -> fixture (base_link xy) stays valid.
        seat_top = np.r_[B[0][:2], B[0][2] + 0.057]
        node.execute(node.plan(seat_top, a.clearance), 'hover over the fixture')
        time.sleep(0.8)
        # the fixture tag is under the (closed) fingers here; use the straight-down
        # reading B (best estimate; the base has not moved since)
        F = B
        Tt = None
        got = []
        for _ in range(3):
            q = fixture_tag.find_fixture(node, timeout=3.0, shots=4,
                                         tag_id=fixture_tag.TABLE_TAG_ID)
            if q is not None:
                got.append(q[0])
        if got:
            Tt = np.median(got, axis=0)
        if F is None or Tt is None:
            log.error('table tag (ID 75) not visible from the hover pose; '
                      'table reference not saved')
        else:
            G = node.tf('link_grasp_center')[:3, 3]
            vec = F[0][:2] - Tt[:2]
            position_cache.update(table_to_fixture=vec, hover_grasp_minus_table=G[:2] - Tt[:2])
            log.info(f'table tag 75 at ({Tt[0]:+.4f}, {Tt[1]:+.4f}); fixture at '
                     f'({F[0][0]:+.4f}, {F[0][1]:+.4f}) from the hover; table -> fixture = '
                     f'({vec[0] * 1000:+.1f}, {vec[1] * 1000:+.1f}) mm, saved')
        node.move_arm({'joint_gripper_finger_left': 0.5})
    except KeyboardInterrupt:
        pass
    finally:
        node.stop_camera()
        if rclpy.ok():
            rclpy.shutdown()
        node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

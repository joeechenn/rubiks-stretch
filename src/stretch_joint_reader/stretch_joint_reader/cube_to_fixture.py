#!/usr/bin/env python3
"""Pick the cube up wherever it is and put it on the fixture, aimed by the fixture's ArUco tag.

Usage (Stretch driver running, run-stop released; regular terminal):
    python3 cube_to_fixture.py

Sequence (only lift, arm, wrist, gripper move; never the base):
  1. PICK: search along the arm for the cube, approach, grip it from above, lift 10 cm.
  2. RETRACT the arm.
  3. FIND THE TAG: step the arm back out, looking straight down for the fixture's tag
     (ArUco 4x4, ID 957; see fixture_tag.py). The held cube hides the middle of the
     view, so the tag shows up beside it.
  4. PLACE: turn the cube so its faces line up with the tag's edges, aim the cube (not
     the grasp point) at the tag's center, lower it onto the tag, release, back off.
     The tag's height is the floor: the gripper is never sent below it.
"""
import math
import sys
import time

import numpy as np
import rclpy

import fixture_tag
from cube_map import HALF_M
from cube_tumble import CubeTumble, parse_args


class CubeToFixture(CubeTumble):
    def show_and_classify(self, samples, axes, points, T_grip_cube, roll_g, out_dir):
        a, log = self.args, self.get_logger()
        self.T_gc = T_grip_cube
        self.ui.step('show', 'retracting the arm')
        self.move_arm({'joint_lift': a.show_lift})
        self.move_arm({'wrist_extension': 0.05})
        self.settle(0.5)

        # 3. find the tag: step outward until it is in view
        self.ui.step('show', 'looking for the fixture tag')
        pose = None
        for ext in np.arange(0.05, 0.501, 0.07):
            self.move_arm({'wrist_extension': float(ext)})
            self.settle(0.5)
            pose = fixture_tag.find_fixture(self, timeout=2.5)
            if pose is not None:
                break
            log.info(f'fixture tag not in view at extension {ext:.2f} m')
        if pose is None:
            raise RuntimeError('fixture tag not found anywhere along the arm')
        c, tag_yaw, side = pose
        self.table_z = float(c[2])
        log.info(f'fixture tag at ({c[0]:+.3f}, {c[1]:+.3f}, {c[2]:+.3f}) m, '
                 f'yaw {math.degrees(tag_yaw):+.1f} deg, side {side * 1000:.0f} mm')

        # 4. place: faces along the tag edges, cube center over the tag center
        R = self.held_cube()[:3, :3]
        k = int(np.argmax(np.abs(R[2, :])))
        j = (k + 1) % 3
        cube_yaw = math.atan2(R[1, j], R[0, j])
        d = (tag_yaw - cube_yaw + math.pi / 4) % (math.pi / 2) - math.pi / 4
        roll = self.joint('joint_wrist_roll') + self.roll_sense() * d
        if -3.135 <= roll <= 3.135:
            self.move_arm({'joint_wrist_roll': roll})
            self.settle(0.4)
        self.ui.step('place', 'placing the cube on the fixture tag')
        T = self.held_cube()
        off = T[:2, 3] - self.tf('link_grasp_center')[:2, 3]
        seat_top = np.r_[c[:2] - off, self.table_z + 2 * HALF_M]
        self.execute(self.plan(seat_top, a.clearance), 'over the fixture tag')
        self.settle(0.4)
        T = self.held_cube()
        err_xy = 1000 * np.linalg.norm(T[:2, 3] - c[:2])
        if err_xy > 25:
            log.warn(f'cube is {err_xy:.0f} mm off the tag center (the arm cannot move '
                     f'sideways); slide the fixture toward the arm line for a centered placement')
        self.move_arm({'joint_lift': self.joint('joint_lift')
                       + (self.table_z + a.drop_gap - (T[2, 3] - HALF_M))})
        self.settle(0.5)
        err_xy = 1000 * np.linalg.norm(self.held_cube()[:2, 3] - c[:2])
        self.move_arm({'joint_gripper_finger_left': a.open})
        self.settle(0.8)
        self.move_arm({'joint_lift': self.joint('joint_lift') + a.clearance})
        log.info(f'cube placed on the fixture tag ({err_xy:.0f} mm from its center)')
        self.ui.step('done', f'cube on the fixture ({err_xy:.0f} mm from the tag center)')
        self.placed = True


def main():
    args = parse_args()
    node = CubeToFixture(args)
    try:
        node.run()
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

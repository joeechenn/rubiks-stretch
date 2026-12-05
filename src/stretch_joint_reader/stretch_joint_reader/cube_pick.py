#!/usr/bin/env python3
"""Pick up a Rubik's cube with the Stretch gripper (base never moves).

Usage (Stretch driver running, run-stop released; regular terminal for the window):
    python3 cube_pick.py               # approach, grasp, lift
    python3 cube_pick.py --dry-run     # detect and print the moves, send nothing

Procedure:
  1. Approach (cube_approach.py): wrist camera finds the cube, two moves put the grasp
     center --clearance (8 cm) above the cube's top face, gripper open.
  2. Descend straight down with the lift until the grasp center is --grasp-depth below
     the top face (12 mm by default: the upper part of the cube, clear of the
     fixture it sits on).
  3. Close the gripper (--close, a negative value squeezes).
  4. Log the gripper position and effort (the flexible fingers read "closed" even
     while holding the cube, so position alone can't tell a miss).
  5. Lift --raise (10 cm) and stop, holding the cube.

Only lift, arm extension, wrist and gripper joints are ever commanded; the drive base
is rejected by cube_approach.move_arm().
"""
import sys
import time

import math

import rclpy

from cube_approach import LIMITS, CubeApproach, build_parser

CUBE_SIZE_M = 0.057


def parse_args():
    p = build_parser(__doc__.split('\n')[0])
    p.set_defaults(pitch=-1.57)                    # roll axis vertical: roll = cube yaw
    p.add_argument('--grasp-depth', type=float, default=0.0095,
                   help='grasp-center depth below the cube top face when closing (m). With '
                        'D405 depth the top is measured directly; 0.012 grips the upper part '
                        'of the cube, clear of the fixture under it')
    p.add_argument('--open', type=float, default=0.5, help='gripper open command (finger rad)')
    p.add_argument('--close', type=float, default=-0.15,
                   help='gripper close command; below 0 squeezes (finger rad)')
    p.add_argument('--raise', dest='raise_m', type=float, default=0.10,
                   help='how far to lift the cube after grasping (m)')
    return p.parse_args()


class CubePick(CubeApproach):
    def align_fingers(self, tol_deg=1.0, tries=3):
        """Wrist-roll so the fingers close flat on two cube faces (not across a corner at
        an angle). The cube's yaw and the fingertip line are both measured through the
        wrist chain, so an error in the roll's zero cancels. Re-measures after each roll."""
        log = self.get_logger()
        lo, hi = LIMITS['joint_wrist_roll']
        for _ in range(tries):
            if getattr(self, 'cube_yaw', None) is None:
                return
            L = self.tf('link_gripper_fingertip_left')[:3, 3]
            R = self.tf('link_gripper_fingertip_right')[:3, 3]
            cd = math.atan2(R[1] - L[1], R[0] - L[0])          # fingertip line (base xy)
            axis = self.tf('link_wrist_roll')[:3, :3] @ [0, 0, 1]
            s = 1.0 if axis[2] > 0 else -1.0                    # + roll = CCW from above?
            d = (self.cube_yaw - cd + math.pi / 4) % (math.pi / 2) - math.pi / 4
            log.info(f'fingers {math.degrees(d):+.1f} deg off the cube faces')
            if abs(d) < math.radians(tol_deg):
                return
            roll = self.joint('joint_wrist_roll') + s * d
            if not lo <= roll <= hi:
                roll -= math.copysign(math.pi / 2, roll)
            self.move_arm({'joint_wrist_roll': roll})
            time.sleep(0.4)
            again = self.recheck_cube(self.cube, timeout=3.0)   # re-measure the yaw
            if again is None:
                return
            self.cube = again

    def run(self):
        super().run()                              # ends 8 cm above the cube, gripper open
        a = self.args
        if a.dry_run:
            self.get_logger().info('[dry-run] would descend, close the gripper and lift')
            return
        if getattr(self, 'cube', None) is None:
            self.get_logger().error('no cube position from the approach; not picking')
            return

        log = self.get_logger()
        self.move_arm({'joint_gripper_finger_left': a.open})
        self.align_fingers()                       # fingers flat on the cube faces

        # descend: put the grasp center grasp_depth below the top face
        time.sleep(0.3)
        G = self.tf('link_grasp_center')[:3, 3]
        target_z = self.cube[2] - a.grasp_depth
        lift_down = self.joint('joint_lift') + (target_z - G[2])
        log.info(f'descending {100 * (G[2] - target_z):.1f} cm to grasp height')
        self.move_arm({'joint_lift': lift_down})

        # grasp
        log.info('closing gripper')
        self.move_arm({'joint_gripper_finger_left': a.close})
        time.sleep(1.0)
        # The fingers are flexible: they bend around the cube while the motor keeps
        # closing, so the motor position reads "closed" even when holding. Lift anyway
        # and log position + effort so a real grip check can be tuned from these numbers.
        js = self.joint_state
        i = js.name.index('joint_gripper_finger_left')
        finger, effort = js.position[i], (js.effort[i] if len(js.effort) > i else float('nan'))
        log.info(f'gripper closed: finger position {finger:+.3f} rad, effort {effort:+.2f}')

        self.move_arm({'joint_lift': self.joint('joint_lift') + a.raise_m})
        log.info(f'lifted {100 * a.raise_m:.0f} cm. Done: check that the cube is in the gripper.')


def main():
    args = parse_args()
    node = CubePick(args)
    try:
        node.run()
    except KeyboardInterrupt:
        node.get_logger().info('stopped by user')
    finally:
        node.stop_camera()
        import cv2
        cv2.destroyAllWindows()
        if rclpy.ok():
            rclpy.shutdown()
        node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

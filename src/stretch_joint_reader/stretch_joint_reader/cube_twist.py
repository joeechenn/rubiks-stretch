#!/usr/bin/env python3
"""Find the Rubik's cube, turn its top layer 90 degrees, then pick the cube up.

Usage (Stretch driver running, run-stop released; regular terminal for the window):
    python3 cube_twist.py                    # find, twist top layer (U), pick up
    python3 cube_twist.py --turn -90         # turn the other way (U')
    python3 cube_twist.py --dry-run          # detect + plan, print the moves, send nothing
    python3 cube_twist.py --no-pick          # twist only, leave the cube in the fixture

Sequence (the drive base never moves; only lift, arm, wrist, gripper are commanded):
  1. FIND + POSE: wrist camera finds the cube (position from D405 depth, yaw from the
     face grid) and the arm moves 8 cm above it (cube_approach.py: max lift first, then
     out, then down; a second close look refines the pose).
  2. ALIGN: wrist roll turns the gripper so the fingers close flat on two cube faces.
  3. GRIP TOP LAYER: descend until the grasp center is --twist-depth below the top face
     (middle of the 19 mm top layer) and close the gripper.
  4. TWIST: wrist roll turns --turn degrees (positive = clockwise seen from above, a
     "U" move). The lower two layers must be held by the fixture, or the whole cube
     just spins.
  5. RELEASE: open, rise back to 8 cm above the cube, roll back to the aligned angle.
  6. RE-CHECK: look at the cube again and update its pose (keep the old one if the camera
     can't see it up close).
  7. PICK: descend to --grasp-depth, close, lift --raise.

The wrist is pitched fully down (--pitch -1.57) so the roll axis is vertical and the
twist turns the layer about the cube's own vertical axis.
"""
import math
import sys
import time

import numpy as np
import rclpy

from cube_approach import LIMITS, WRIST, CubeApproach, build_parser


def parse_args():
    p = build_parser(__doc__.split('\n')[0])
    p.set_defaults(pitch=-1.57)                    # roll axis vertical
    p.add_argument('--turn', type=float, default=90.0,
                   help='top-layer turn in degrees; + = clockwise seen from above (U)')
    p.add_argument('--twist-depth', type=float, default=0.009,
                   help='grasp-center depth below the top face for the twist (m); '
                        '0.009 = middle of the 19 mm top layer')
    p.add_argument('--grasp-depth', type=float, default=0.0095,
                   help='grasp-center depth below the top face for the final pick (m)')
    p.add_argument('--twist-slack', type=float, default=0.0,
                   help='extra top-layer turn (deg) for a loose fixture: the whole cube turns '
                        'this much before its lower layers catch on the wall')
    p.add_argument('--open', type=float, default=0.5, help='gripper open (finger rad)')
    p.add_argument('--close', type=float, default=-0.15,
                   help='gripper close command; below 0 squeezes (finger rad)')
    p.add_argument('--raise', dest='raise_m', type=float, default=0.10,
                   help='how far to lift the cube at the end (m)')
    p.add_argument('--no-pick', dest='pick', action='store_false',
                   help='stop after the twist; do not pick the cube up')
    return p.parse_args()


def wrap_quarter(a):
    """Fold an angle into [-45, 45) degrees (square symmetry)."""
    return (a + math.pi / 4) % (math.pi / 2) - math.pi / 4


class CubeTwist(CubeApproach):
    # ---------- gripper geometry from TF ----------
    def closing_dir(self):
        """Angle (base_link xy) of the line between the fingertips."""
        L = self.tf('link_gripper_fingertip_left')[:3, 3]
        R = self.tf('link_gripper_fingertip_right')[:3, 3]
        d = (R - L)[:2]
        return math.atan2(d[1], d[0])

    def roll_sense(self):
        """+1 if a positive roll turns the gripper counter-clockwise seen from above."""
        axis = self.tf('link_wrist_roll')[:3, :3] @ [0, 0, 1]   # joint axis is +z
        return 1.0 if axis[2] > 0 else -1.0

    def aligned_roll(self, turn_rad):
        """Roll angle that puts the fingers flat on the cube faces and leaves room for
        the twist (roll + twist stays inside the joint limits). Returns (roll, twist)."""
        s = self.roll_sense()
        roll = self.joint('joint_wrist_roll')
        lo, hi = LIMITS['joint_wrist_roll']
        # fingers close along a face normal when the closing line is parallel to a face
        delta = wrap_quarter(self.cube_yaw - self.closing_dir())
        twist = -s * turn_rad                      # clockwise from above = negative angle
        options = [roll + s * (delta + k * math.pi / 2) for k in range(-4, 5)]
        options = [r for r in options if lo <= r <= hi and lo <= r + twist <= hi]
        if not options:
            raise RuntimeError('no wrist-roll angle leaves room for this twist')
        return min(options, key=lambda r: abs(r - roll)), twist

    # ---------- small motions ----------
    def lift_to_grasp_center_z(self, z):
        G = self.tf('link_grasp_center')[:3, 3]
        self.move_arm({'joint_lift': self.joint('joint_lift') + (z - G[2])})

    def settle(self, t=0.4):
        time.sleep(t)

    # ---------- sequence ----------
    def run(self):
        a = self.args
        super().run()                              # 1. find + pose, 8 cm above, open
        log = self.get_logger()                    # the node exists only after run() starts
        if getattr(self, 'cube', None) is None or getattr(self, 'cube_yaw', None) is None:
            log.error('no cube pose from the approach; stopping')
            return
        log.info(f'cube top at z {self.cube[2]:.3f} m, yaw {math.degrees(self.cube_yaw):+.1f} '
                 f'deg; turning top layer {a.turn:+.0f} deg')

        # 2. align fingers with the faces
        self.settle()
        roll0, twist = self.aligned_roll(math.radians(a.turn))
        log.info(f'align: wrist roll {roll0:+.2f} rad, twist will add {twist:+.2f} rad')
        self.move_arm({'joint_wrist_roll': roll0, 'joint_gripper_finger_left': a.open})
        if a.dry_run:
            log.info('[dry-run] would grip the top layer, twist, release, re-check and pick')
            return

        # 3. grip the top layer
        self.settle()
        top = self.cube[2]
        log.info(f'descending to grip the top layer ({a.twist_depth * 1000:.0f} mm down)')
        self.lift_to_grasp_center_z(top - a.twist_depth)
        self.move_arm({'joint_gripper_finger_left': a.close})
        self.settle(1.0)

        # 4. twist
        log.info(f'twisting top layer {a.turn:+.0f} deg')
        self.move_arm({'joint_wrist_roll': roll0 + twist})
        self.settle(0.5)

        # 5. release and back off
        self.move_arm({'joint_gripper_finger_left': a.open})
        self.settle(0.8)
        self.lift_to_grasp_center_z(top + a.clearance)
        self.move_arm({'joint_wrist_roll': roll0})
        log.info('top layer turned')
        if not a.pick:
            log.info('--no-pick: done')
            return

        # 6. re-check the pose (the cube may have shifted during the twist)
        self.settle()
        cube = self.find_cube(WRIST, timeout=a.refine_timeout)
        if cube is not None:
            self.cube = cube
            self.execute(self.plan(cube, a.clearance), 're-center (wrist camera)')
            self.settle()
            roll0, _ = self.aligned_roll(0.0)
            self.move_arm({'joint_wrist_roll': roll0})
        else:
            log.info('cube not visible up close; keeping the previous pose')

        # 7. pick
        self.settle()
        log.info(f'picking: descending to {a.grasp_depth * 1000:.0f} mm below the top')
        self.lift_to_grasp_center_z(self.cube[2] - a.grasp_depth)
        self.move_arm({'joint_gripper_finger_left': a.close})
        self.settle(1.0)
        js = self.joint_state
        i = js.name.index('joint_gripper_finger_left')
        effort = js.effort[i] if len(js.effort) > i else float('nan')
        log.info(f'gripper closed: finger {js.position[i]:+.3f} rad, effort {effort:+.2f}')
        self.move_arm({'joint_lift': self.joint('joint_lift') + a.raise_m})
        log.info(f'lifted {a.raise_m * 100:.0f} cm. Done: top layer turned and cube picked up.')


def main():
    args = parse_args()
    node = CubeTwist(args)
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
        if hasattr(node, 'new_thread'):
            node.new_thread.join()


if __name__ == '__main__':
    sys.exit(main())

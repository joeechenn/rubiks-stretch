#!/usr/bin/env python3
"""Keyboard control of the Stretch arm, wrist and gripper. The drive base is never moved.

Usage (Stretch driver running):
    python3 arm_teleop.py

Keys:  w / x   arm out / in              i / k   lift up / down
       a / d   wrist yaw left / right    r / f   wrist pitch up / down
       z / c   wrist roll ccw / cw       o / p   gripper open / close
       h       wrist home pose (yaw 0, pitch straight down, roll 0)
       1 / 2 / 3   small / medium / big step
       q       quit
"""
import sys
import termios
import time
import tty

import rclpy
from std_msgs.msg import Bool
from std_srvs.srv import Trigger

import hello_helpers.hello_misc as hm

# per step size: (metres for arm/lift, radians for wrist, finger rad for gripper)
STEPS = {'1': (0.005, 0.05, 0.05), '2': (0.02, 0.15, 0.15), '3': (0.05, 0.40, 0.30)}
LIMITS = {'wrist_extension': (0.0, 0.50), 'joint_lift': (0.15, 1.09),
          'joint_wrist_yaw': (-1.75, 4.0), 'joint_wrist_pitch': (-1.57, 0.5),
          'joint_wrist_roll': (-3.135, 3.135), 'joint_gripper_finger_left': (-0.3, 0.6)}
# key: (joint, direction, which step: 0 = linear, 1 = wrist, 2 = gripper)
KEYS = {'w': ('wrist_extension', +1, 0), 'x': ('wrist_extension', -1, 0),
        'i': ('joint_lift', +1, 0), 'k': ('joint_lift', -1, 0),
        'a': ('joint_wrist_yaw', +1, 1), 'd': ('joint_wrist_yaw', -1, 1),
        'r': ('joint_wrist_pitch', +1, 1), 'f': ('joint_wrist_pitch', -1, 1),
        'z': ('joint_wrist_roll', +1, 1), 'c': ('joint_wrist_roll', -1, 1),
        'o': ('joint_gripper_finger_left', +1, 2), 'p': ('joint_gripper_finger_left', -1, 2)}


def read_key():
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        return sys.stdin.read(1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


class ArmTeleop(hm.HelloNode):
    def joint(self, name):
        js = self.joint_state
        return js.position[js.name.index(name)]

    def run(self):
        hm.HelloNode.main(self, 'arm_teleop', 'arm_teleop', wait_for_first_pointcloud=False)
        self.runstopped = None
        self.create_subscription(Bool, '/is_runstopped',
                                 lambda m: setattr(self, 'runstopped', m.data), 1)
        fut = self.switch_to_position_mode_service.call_async(Trigger.Request())
        while not fut.done() and rclpy.ok():
            time.sleep(0.02)
        while not self.joint_state.name and rclpy.ok():
            time.sleep(0.05)

        step = STEPS['2']
        print(__doc__.split('Keys:')[1])
        while rclpy.ok():
            ext = hm.get_wrist_state(self.joint_state)[0]
            print(f'\rlift {self.joint("joint_lift"):.3f}  arm {ext:.3f}  '
                  f'yaw {self.joint("joint_wrist_yaw"):+.2f}  '
                  f'pitch {self.joint("joint_wrist_pitch"):+.2f}  '
                  f'roll {self.joint("joint_wrist_roll"):+.2f}  '
                  f'grip {self.joint("joint_gripper_finger_left"):+.2f}  '
                  f'step {step[0] * 1000:.0f} mm / {step[1]:.2f} rad   ', end='', flush=True)
            c = read_key().lower()
            if c in ('q', '\x03'):                 # q or Ctrl+C
                break
            if c in STEPS:
                step = STEPS[c]
                continue
            if c not in KEYS and c != 'h':
                continue
            if self.runstopped:
                print('\rRUN-STOPPED: press the run-stop button on the robot to release it',
                      end='', flush=True)
                time.sleep(1.0)
                continue
            if c == 'h':
                self.move_to_pose({'joint_wrist_yaw': 0.0, 'joint_wrist_pitch': -1.57,
                                   'joint_wrist_roll': 0.0}, blocking=True)
                continue
            name, sign, kind = KEYS[c]
            cur = ext if name == 'wrist_extension' else self.joint(name)
            lo, hi = LIMITS[name]
            goal = min(max(cur + sign * step[kind], lo), hi)
            self.move_to_pose({name: goal}, blocking=True)
        print()


def main():
    node = ArmTeleop()
    try:
        node.run()
    except KeyboardInterrupt:
        pass
    finally:
        if rclpy.ok():
            rclpy.shutdown()
        node.new_thread.join()


if __name__ == '__main__':
    main()

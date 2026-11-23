#!/usr/bin/env python3
"""Keyboard control of the Stretch telescoping arm only (wrist_extension). No base, no lift.

Usage (Stretch driver running):
    python3 arm_teleop.py

Keys:  w = arm out    x = arm in
       s / m / b = small (5 mm) / medium (2 cm) / big (5 cm) step
       q = quit
"""
import sys
import termios
import time
import tty

import rclpy
from std_msgs.msg import Bool
from std_srvs.srv import Trigger

import hello_helpers.hello_misc as hm

STEPS = {'s': 0.005, 'm': 0.02, 'b': 0.05}
EXT_LIMITS = (0.0, 0.50)


def read_key():
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        return sys.stdin.read(1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


class ArmTeleop(hm.HelloNode):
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

        step = STEPS['m']
        print(__doc__.split('Keys:')[1])
        while rclpy.ok():
            ext = hm.get_wrist_state(self.joint_state)[0]
            print(f'\rarm extension {ext:.3f} m   step {step * 1000:.0f} mm   ', end='', flush=True)
            c = read_key().lower()
            if c in ('q', '\x03'):                 # q or Ctrl+C
                break
            if c in STEPS:
                step = STEPS[c]
            elif c in ('w', 'x') and self.runstopped:
                print('\rRUN-STOPPED: press the run-stop button on the robot to release it',
                      end='', flush=True)
                time.sleep(1.0)
            elif c in ('w', 'x'):
                goal = ext + (step if c == 'w' else -step)
                goal = min(max(goal, EXT_LIMITS[0]), EXT_LIMITS[1])
                self.move_to_pose({'wrist_extension': goal}, blocking=True)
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

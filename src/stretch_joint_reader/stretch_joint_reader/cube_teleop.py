#!/usr/bin/env python3
"""Keyboard teleop for teaching cube moves: lift, arm, wrist yaw/pitch/roll, gripper, head.
The base is never moved. 'n' saves the current pose as a step (pose_teach.py format).

Run in a real terminal (it reads single key presses), with the Stretch driver running:
    python3 cube_teleop.py
"""
import select
import sys
import termios
import time
import tty

import hello_helpers.hello_misc as hm
import rclpy
from std_srvs.srv import Trigger

import pose_teach

LIMITS = {'joint_lift': (0.15, 1.09), 'wrist_extension': (0.0, 0.50),
          'joint_wrist_yaw': (-1.75, 4.0), 'joint_wrist_pitch': (-1.57, 0.5),
          'joint_wrist_roll': (-3.135, 3.135), 'joint_gripper_finger_left': (-0.3, 0.6),
          'joint_head_pan': (-3.9, 1.5), 'joint_head_tilt': (-1.53, 0.79)}
STEPS = {'s': ('SMALL', 0.005, 0.035), 'm': ('MEDIUM', 0.02, 0.10), 'b': ('BIG', 0.05, 0.26)}
#  key: (joint, sign, linear?)
KEYS = {
    '8': ('joint_lift', +1, True), '\x1b[A': ('joint_lift', +1, True),
    '2': ('joint_lift', -1, True), '\x1b[B': ('joint_lift', -1, True),
    'w': ('wrist_extension', +1, True), 'x': ('wrist_extension', -1, True),
    'a': ('joint_wrist_yaw', +1, False), 'd': ('joint_wrist_yaw', -1, False),
    't': ('joint_wrist_pitch', +1, False), 'g': ('joint_wrist_pitch', -1, False),
    'f': ('joint_wrist_roll', -1, False), 'h': ('joint_wrist_roll', +1, False),
    'i': ('joint_head_tilt', +1, False), ',': ('joint_head_tilt', -1, False),
    'j': ('joint_head_pan', +1, False), 'l': ('joint_head_pan', -1, False),
}
MENU = """
------------- CUBE TELEOP (no base) -------------
  8 / up-arrow    LIFT UP       2 / down-arrow  LIFT DOWN
  w               ARM OUT       x               ARM IN
  a / d           WRIST YAW  left / right
  t / g           WRIST PITCH up / down
  f / h           WRIST ROLL  - / +
  5               GRIPPER CLOSE
  0 0             GRIPPER OPEN (press twice: it may be holding the cube)
  i / ,           HEAD TILT up / down    j / l   HEAD PAN
  s / m / b       step size SMALL / MEDIUM / BIG
  n               SAVE this pose as a step (asks section, step, gripper)
  p               print the current pose
  q               quit
--------------------------------------------------
"""


class CubeTeleop(hm.HelloNode):
    def main(self):
        hm.HelloNode.main(self, 'cube_teleop', 'cube_teleop', wait_for_first_pointcloud=False)
        self.switch_to_position_mode_service.call_async(Trigger.Request())
        time.sleep(1.0)
        self.step = STEPS['s']
        self.open_armed = 0.0
        self.section = 'tip'
        print(MENU, flush=True)
        self.show()
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            while True:
                key = self.getkey()
                if key is None:
                    continue
                if key == 'q':
                    break
                try:
                    self.on_key(key, fd, old)
                except RuntimeError as e:
                    print(f'\r  {e}', flush=True)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)

    def getkey(self):
        if not select.select([sys.stdin], [], [], 0.2)[0]:
            return None
        c = sys.stdin.read(1)
        if c == '\x1b':                                  # arrow keys: ESC [ A
            c += sys.stdin.read(2)
        return c

    def now(self):
        return dict(zip(self.joint_state.name, self.joint_state.position))

    def show(self):
        n = self.now()
        print('\r  ' + pose_teach.fmt({j: n[j] for j in pose_teach.ARM_JOINTS
                                         + [pose_teach.GRIPPER] if j in n})
              + f'   [step {self.step[0]}]', flush=True)

    def move(self, pose):
        """Send the goal, wait until it is reached (or ~2.5 s, 4 s for the gripper), then
        drop any keys pressed meanwhile so presses never queue up behind a slow move."""
        if getattr(self.mode, 'data', '') == 'runstopped':
            raise RuntimeError('robot is run-stopped; release it to move')
        self.move_to_pose(pose, blocking=False)
        wait = 4.0 if 'joint_gripper_finger_left' in pose else 2.5
        end = time.time() + wait
        tol = {'joint_lift': 0.004, 'wrist_extension': 0.004}
        while time.time() < end:
            time.sleep(0.05)
            n = self.now()
            if all(abs(n[j] - v) <= tol.get(j, 0.015) for j, v in pose.items() if j in n):
                break
        else:
            n = self.now()
            stuck = [f'{j} at {n[j]:+.3f} (asked {v:+.3f})' for j, v in pose.items()
                     if j in n and abs(n[j] - v) > tol.get(j, 0.015)]
            if stuck and 'joint_gripper_finger_left' not in pose:
                print('\r  not reached: ' + ', '.join(stuck)
                      + ' - blocked or at its limit?', flush=True)
        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)

    def on_key(self, key, fd, old):
        if key in STEPS:
            self.step = STEPS[key]
            print(f'\r  step size {self.step[0]}', flush=True)
            return
        if key == 'p':
            self.show()
            return
        if key == '5':
            self.move({'joint_gripper_finger_left': -0.15})
            self.show()
            return
        if key == '0':
            if time.time() - self.open_armed < 1.5:
                self.move({'joint_gripper_finger_left': 0.5})
                self.open_armed = 0.0
                self.show()
            else:
                self.open_armed = time.time()
                print('\r  press 0 again within 1.5 s to OPEN the gripper', flush=True)
            return
        if key == 'n':
            termios.tcsetattr(fd, termios.TCSADRAIN, old)    # normal line input
            try:
                sec = input(f'\r  section [{self.section}]: ').strip() or self.section
                name = input('  step name: ').strip()
                grip = input('  record the gripper too? [y/N]: ').strip().lower() == 'y'
                if name:
                    self.section = sec
                    print('  ' + pose_teach.save_pose(sec, name, self.now(), grip), flush=True)
                else:
                    print('  not saved (no step name)', flush=True)
            finally:
                tty.setcbreak(fd)
            return
        if key in KEYS:
            joint, sign, linear = KEYS[key]
            d = sign * (self.step[1] if linear else self.step[2])
            lo, hi = LIMITS[joint]
            target = min(max(self.now()[joint] + d, lo), hi)
            self.move({joint: target})
            self.show()


def main():
    node = CubeTeleop()
    try:
        node.main()
    except KeyboardInterrupt:
        pass
    finally:
        if rclpy.ok():
            rclpy.shutdown()
        node.new_thread.join()


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Teach cube moves by hand: save the robot's joint pose as named steps, replay them.

You move the robot however you like (keyboard teleop, web teleop, by hand with the run-stop
on); this only reads /stretch/joint_states, so the Stretch driver must be running.

    python3 pose_teach.py save F grip-top        # save the current pose as step 'grip-top' of F
    python3 pose_teach.py save F lift --gripper  # also record the gripper for this step
    python3 pose_teach.py list [F]               # show the saved steps
    python3 pose_teach.py delete F lift          # drop one step
    python3 pose_teach.py play F --dry-run       # print what would move, nothing moves
    python3 pose_teach.py play F [--step]        # replay (--step: wait for Enter before each)

Steps are stored in order in config/move_poses.json. Saving an existing step name replaces
it in place. Each step records lift, arm extension, wrist yaw/pitch/roll and head pan/tilt;
the gripper only when --gripper is given (or with --all-gripper), so a step where you only
re-positioned the arm does not accidentally re-command the fingers.

Replay moves only the joints that changed from the previous step, in a safe order:
  * gripper OPENING goes first (let go before moving away), CLOSING goes last (get into
    place, then grip);
  * if the lift goes UP it moves before the arm and wrist (clear things first); if it goes
    DOWN it moves after them (line up first, then descend).
Every command is refused if the robot is run-stopped. The base is never moved.
"""
import json
import os
import sys
import time

POSE_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                         'config', 'move_poses.json')
ARM_JOINTS = ['joint_lift', 'wrist_extension', 'joint_wrist_yaw', 'joint_wrist_pitch',
              'joint_wrist_roll', 'joint_head_pan', 'joint_head_tilt']
GRIPPER = 'joint_gripper_finger_left'
TOL = {'joint_lift': 0.003, 'wrist_extension': 0.003, GRIPPER: 0.03}   # others: 0.02 rad
SHORT = {'joint_lift': 'lift', 'wrist_extension': 'ext', 'joint_wrist_yaw': 'yaw',
         'joint_wrist_pitch': 'pitch', 'joint_wrist_roll': 'roll', 'joint_head_pan': 'pan',
         'joint_head_tilt': 'tilt', GRIPPER: 'grip'}


def load():
    try:
        with open(POSE_PATH) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def store(data):
    os.makedirs(os.path.dirname(POSE_PATH), exist_ok=True)
    tmp = POSE_PATH + '.tmp'
    with open(tmp, 'w') as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, POSE_PATH)


def fmt(joints):
    return ', '.join(f'{SHORT.get(j, j)} {v:+.3f}' for j, v in joints.items())


def changed(prev, joints):
    """Joints of `joints` that differ from `prev` (all of them if prev is None)."""
    return {j: v for j, v in joints.items()
            if prev is None or j not in prev or abs(v - prev[j]) > TOL.get(j, 0.02)}


def order_step(prev, joints):
    """Split one step's changed joints into ordered move groups (see the module doc)."""
    ch = changed(prev, joints)
    groups = []
    grip = {GRIPPER: ch.pop(GRIPPER)} if GRIPPER in ch else None
    opening = grip is not None and prev is not None and GRIPPER in prev \
        and grip[GRIPPER] > prev[GRIPPER]
    if grip and opening:
        groups.append(grip)
    lift = {'joint_lift': ch.pop('joint_lift')} if 'joint_lift' in ch else None
    up = lift is not None and (prev is None or 'joint_lift' not in prev
                               or lift['joint_lift'] > prev['joint_lift'])
    if lift and up:
        groups.append(lift)
    if ch:
        groups.append(ch)
    if lift and not up:
        groups.append(lift)
    if grip and not opening:
        groups.append(grip)
    return groups


def save_pose(move, name, now, gripper=False):
    """Save joint dict `now` as step `name` of `move` (replace if it exists). Returns text."""
    data = load()
    joints = {j: float(now[j]) for j in ARM_JOINTS if j in now}
    if gripper:
        joints[GRIPPER] = float(now[GRIPPER])
    steps = data.setdefault(move, [])
    entry = dict(name=name, joints=joints, saved=time.strftime('%Y-%m-%d %H:%M:%S'))
    for i, s in enumerate(steps):
        if s['name'] == name:
            steps[i] = entry
            verb = 'replaced'
            break
    else:
        steps.append(entry)
        verb = 'saved'
    store(data)
    k = [s['name'] for s in steps].index(name) + 1
    out = f'{move} step {k} "{name}" {verb}: {fmt(joints)}'
    if not gripper:
        out += f'\n  (gripper not recorded; it is at {now[GRIPPER]:+.3f})'
    return out


# ---------- robot I/O ----------
def read_joints(timeout=5.0):
    import rclpy
    from sensor_msgs.msg import JointState
    rclpy.init()
    node = rclpy.create_node('pose_teach_reader')
    got = []
    node.create_subscription(JointState, '/stretch/joint_states', got.append, 1)
    end = time.time() + timeout
    while not got and time.time() < end:
        rclpy.spin_once(node, timeout_sec=0.2)
    node.destroy_node()
    rclpy.shutdown()
    if not got:
        raise SystemExit('no /stretch/joint_states: is the Stretch driver running?')
    return dict(zip(got[-1].name, got[-1].position))


def play(move, steps, dry_run, step_mode):
    if dry_run:
        prev = None
        for k, s in enumerate(steps, 1):
            for g in order_step(prev, s['joints']):
                print(f'  {k}. {s["name"]:14s} move {fmt(g)}')
            prev = {**(prev or {}), **s['joints']}
        print('[dry-run] nothing moved')
        return
    import rclpy
    import hello_helpers.hello_misc as hm
    from std_srvs.srv import Trigger

    class Player(hm.HelloNode):
        def main(self):
            hm.HelloNode.main(self, 'pose_teach_play', 'pose_teach_play',
                              wait_for_first_pointcloud=False)
            self.switch_to_position_mode_service.call_async(Trigger.Request())
            time.sleep(1.0)
            prev = {j: v for j, v in zip(self.joint_state.name, self.joint_state.position)}
            for k, s in enumerate(steps, 1):
                if step_mode:
                    input(f'  Enter to run step {k} "{s["name"]}" ({fmt(s["joints"])}) ')
                for g in order_step(prev, s['joints']):
                    if getattr(self.mode, 'data', '') == 'runstopped':
                        raise RuntimeError('robot is run-stopped; stopping')
                    print(f'  {k}. {s["name"]:14s} move {fmt(g)}', flush=True)
                    self.move_to_pose(g, blocking=True)
                    if getattr(self.mode, 'data', '') == 'runstopped':
                        raise RuntimeError('robot was run-stopped; stopping')
                prev = {**prev, **s['joints']}
            print(f'{move}: all {len(steps)} steps done', flush=True)

    node = Player()
    try:
        node.main()
    except (RuntimeError, KeyboardInterrupt) as e:
        print(f'stopped: {e}', flush=True)
    finally:
        if rclpy.ok():
            rclpy.shutdown()
        node.new_thread.join()


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 1
    cmd, rest = args[0], args[1:]
    flags = {a for a in rest if a.startswith('--')}
    pos = [a for a in rest if not a.startswith('--')]
    data = load()
    if cmd == 'save':
        if len(pos) != 2:
            raise SystemExit('usage: pose_teach.py save MOVE STEP [--gripper]')
        print(save_pose(pos[0], pos[1], read_joints(), '--gripper' in flags))
    elif cmd == 'list':
        for move in (pos or sorted(data)):
            print(f'{move}:')
            for k, s in enumerate(data.get(move, []), 1):
                print(f'  {k}. {s["name"]:14s} {fmt(s["joints"])}')
    elif cmd == 'delete':
        move, name = pos
        before = len(data.get(move, []))
        data[move] = [s for s in data.get(move, []) if s['name'] != name]
        store(data)
        print(f'{move}: deleted {before - len(data[move])} step(s) named "{name}"')
    elif cmd == 'play':
        move = pos[0]
        if not data.get(move):
            raise SystemExit(f'no steps saved for {move}')
        play(move, data[move], '--dry-run' in flags, '--step' in flags)
    else:
        raise SystemExit(f'unknown command {cmd}')
    return 0


if __name__ == '__main__':
    sys.exit(main())

# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this repo is

A ROS 2 (Humble, Python 3.10) colcon workspace for a Hello Robot Stretch that will detect and handle a Rubik's cube. The git root is the workspace (`~/ament_ws`). Only two packages under `src/` are project code:

- `src/cube_vision/`: plain Python vision library (OpenCV + NumPy) that finds a cube face's 3x3 sticker grid.
- `src/stretch_joint_reader/`: an `ament_python` ROS 2 package with robot-side scripts.

Everything else in `src/` (`stretch_ros2`, `realsense-ros`, `rosbridge_suite`, `stretch_tutorials`, `stretch_web_teleop`, `audio_common`, `respeaker_ros2`, `ros2_numpy`, `sllidar_ros2`, `tf2_web_republisher_py`) is a third-party dependency repo that the root `.gitignore` excludes. Don't edit them. `build/`, `install/` and `log/` are colcon output.

## Commands

```bash
# Build (from ~/ament_ws), then source the overlay
colcon build --packages-select stretch_joint_reader
source install/setup.bash

# Run the motion script (needs the Stretch driver running)
ros2 run stretch_joint_reader run

# Live cube detector on a camera topic. It is not a console_scripts entry, so run the file directly.
# If the OpenCV window fails under a snap/VS Code terminal, `unset GTK_PATH` first.
python3 src/stretch_joint_reader/stretch_joint_reader/cube_contour.py [TOPIC] [--no-gui]
#   default TOPIC: /gripper_camera/color/image_rect_raw; also publishes /cube_detection/image

# Visual servoing: keep the gripper camera centered over the cube (needs the driver).
# It lives at the package root but does `import cube_contour`, so put the module dir on the path.
# --dry-run logs moves without sending them. It starts the D405 itself unless --no-launch-camera is given.
PYTHONPATH=src/stretch_joint_reader/stretch_joint_reader python3 src/stretch_joint_reader/cube_track.py [--dry-run] [--no-gui]

# cube_vision tests (run from src/cube_vision so the package is importable).
# PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 is required: a user-installed anyio pytest plugin
# breaks the system pytest with "No module named '_pytest.scope'".
cd src/cube_vision
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest -q test
PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python3 -m pytest -q test/test_sticker_detector.py::test_rotated_20_degrees

# Annotate still images with the detected grid (writes <name>_grid.png / <name>_mask.png)
python3 scripts/draw_grid.py IMG [IMG ...] --out debug_out [--max-dim 1000] [--sticker-px PX]
```

`stretch_joint_reader` has the stock ament linters (`test_flake8.py`, `test_pep257.py`, `test_copyright.py`). Run them with `colcon test --packages-select stretch_joint_reader && colcon test-result --verbose`.

## Robot and environment gotchas

- Every terminal needs `source /opt/ros/humble/setup.bash` and `source ~/ament_ws/install/setup.bash`.
- Driver: `ros2 launch stretch_core stretch_driver.launch.py`. Home the robot first, with `stretch_robot_home.py` (driver off) or `ros2 service call /home_the_robot std_srvs/srv/Trigger` (driver on). An unhomed robot or a wrong joint name is silently ignored.
- Gripper camera (D405): `ros2 launch stretch_core d405_basic.launch.py`, which publishes `/gripper_camera/color/image_rect_raw`. Its color/exposure parameters are under `depth_module.*`. If the feed freezes or drops frames, launch with `pointcloud.enable:=false align_depth.enable:=false` and run one camera at a time.
- GUI tools (OpenCV windows) fail in VS Code's snap terminal with a libpthread error: `unset GTK_PATH` or use a regular terminal.
- `HelloNode` scripts (`run.py`, `cube_track.py`): `wrist_extension` has no `joint_` prefix, unlike the other joints. `main()` must end with `rclpy.shutdown()` and `node.new_thread.join()`, or the process core-dumps.
- `cv_bridge.cv2_to_imgmsg` raises `KeyError: 16` because pip OpenCV in `~/.local` conflicts with the system one. `cube_contour.py` therefore builds the `Image` message by hand; keep it that way.

## Cube detection status (as of 2026-11-19)

The camera must work in dim light, so don't rely on adding light. Tuned on 50 dim frames in `cube_dataset/` (gitignored; collect more with `collect_frames.py --tag <name>`), `cube_contour.py` matches 5+ of 9 stickers in 32 of them. The gains came from `auto_gain()` (a brightness stretch); loosening the color thresholds did not help. Those numbers are tuned on the same frames, not held out.

`cube_scanner.py` scans the six faces (SPACE per face, order F R B L U D) and shows the unfolded cube. It labels each sticker by the nearest face-center chromaticity (brightness-independent), so it needs no fixed color thresholds, and outputs a 54-letter URFDLB facelet string. Tested on synthetic cubes only. The grid orientation is only resolved within +/-45 degrees, so hold faces roughly upright. Planned: a labeled held-out set, a learned detector if the geometric one stays unreliable, and the solver.

## Cube moves and fixture status (as of 2026-12-03)

All of these scripts live in `stretch_joint_reader/stretch_joint_reader/`, and import each other by plain module name (run them from that directory or with it on `PYTHONPATH`). The only drive-base motion is `CubeApproach.shift_base()`. It translates the base forward or back, never rotating it, to move the gripper sideways across the arm's line, which the arm can't reach. Each move is capped at `--max-base` (6 cm), and `--no-base` turns it off.

- `fixture_tag.py`: finds the fixture by its ArUco tag (`DICT_4X4_1000`, ID 957, 55 mm) with the wrist camera and D405 depth. The cube sits on top of the tag, so the tag is only visible while the cube is held. `--watch` prints the tag pose; `--aim` moves the empty gripper above it.
- `cube_to_fixture.py`: picks the cube wherever it is, then finds the tag and places the cube on it. Placed it 11–16 mm from the tag center on the robot.
- `cube_tumble.py`: maps all six faces by tipping the cube and reading each new top face with the wrist camera.
- `cube_moves.py --moves "U R' F2" [--restore] [--state <54>] [--dry-run]`: performs moves, built from these primitives:
  - TWIST: grip the top layer while the fixture holds the lower two, then wrist-roll it.
  - PICK: grip the whole cube from above and lift it.
  - SPIN: wrist-roll the held cube.
  - TIP: pitch the wrist from down to level, so the cube rolls 90°, then set it down.
  - LOOK: re-find the cube with the wrist camera.

  The cube's orientation is tracked rather than reset after each move, and each tip is predicted from the URDF wrist-pitch axis. `apply_moves` / `parse_moves` / `plan_reorient` are pure and tested offline.
- `head_align.py`: compares the fixture tag with the gripper's 6x6 markers in one head-camera image, so the head calibration error cancels. `--probe` runs it standalone.

Hard-won facts:
- Before a tip, the fingers must close along the wrist pitch axis. Otherwise a finger ends up under the cube after the tip, which is the likely cause of the tumble dropping the cube at tip 5. `cube_moves.py` enforces this and follows a ±90° spin with a set-down and regrip.
- The fixture is 1–3 cm off the arm line. When pitched down, the wrist yaw reaches only ±2.3 cm sideways. Once the gripper is level, a ~2° yaw moves the cube about 1 cm.
- The sideways error is fixed with the base, but only closed-loop: after every base move, the wrist camera re-measures the cube (before a grip) or the tag (before a place). Small base moves undershoot; a commanded 20 mm moved about 14 mm. When odometry was trusted on its own, the cube landed off the tag.
- When placing, `cube_to_fixture.py` measures the cube-vs-tag yaw and centers the base before any wrist roll. The camera turns with the roll, so the tag usually leaves the view afterwards. The yaw error is measured with the tag and the fingers in one wrist image, so the roll's zero error cancels. When fingertip marker 201 (6x6) matches the arm model, it refines the finger direction. The other fingertip marker is unreliable. A turn is predicted around the roll axis, because the grip is off-center.
- `position_cache.py` stores in `cube_dataset/position_cache.json` the arm extensions at which the cube and the tag were last seen, and both searches look there first.
- On 2026-12-05, `cube_to_fixture.py --rotate 90` with the base correction placed the cube 3 mm from the tag center in 34 s. Without the base correction it was 10–23 mm, and runs took about 55 s before caching.
- While the cube hovers over the fixture, the held cube and gripper hide the tag from the head camera. So far the head check has only ever seen wrist marker 133.

The post-tip set-down that failed on 2026-12-03 has worked since 2026-12-05. That day, every set-up in `cube_moves.py --setup-only` succeeded on the robot: R, F, U, B, L and D, each a 90° spin plus set-down and regrip, followed by a tip.

## Vision, moves and scan status (as of 2026-12-05)

- **Wrist camera calibration:** `wrist_cam_calib.py` views the fixture tag from about 26 arm poses and solves for the D405 mounting correction, saved to `config/wrist_camera_correction.json`. With the fixture empty it found a 6.2° rotation about the optical axis, which is the uncalibrated wrist-roll zero. Every `CubeApproach.tf()` lookup of the wrist optical frame applies it; `--no-wrist-corr` turns it off. Before it, readings of the cube from near and far differed by about 28 mm; after it, they agree within 4 mm. Redo it if the camera or roll is serviced.
- `tag_calib.py`: measures the remaining bias between the place-step tag reading and a straight-down reading, saved as `tag_bias` in `position_cache.json` and applied by `cube_to_fixture.py`. After the camera calibration the bias was about (+2, −6) mm. The table-tag step uses ID 75, which has since been removed, so that step now just reports the tag missing.
- **Pick (`cube_approach.py` / `cube_pick.py`):**
  - Grips at the middle of the top row, `--grasp-depth` 9.5 mm.
  - Centers the gripper from close range: arm extension along its line, base forward or back across it.
  - Squares the fingers to the cube faces with the wrist roll (`align_fingers`).
  - `recheck_cube()` ignores close-range readings that jump more than 15 mm, which happened when the grid fit landed on the wrong sticker.
- `held_cube.py`: measures the held cube's tilt and bottom offset from the D405 depth of its top face. `cube_to_fixture.py` aims the measured bottom at the seat.
- `cube_top_moves.py --moves "U U' U2"`: top-layer moves only. Each move reads the top face before and after and checks that the colors rotated as expected. "Turn verified, 8/8" on the robot. From above, a top-layer turn looks the same as a whole-cube spin.
- **`cube_moves.py`:**
  - `--start-colors "blue,orange"` takes the up and front colors of a solved cube and derives the rest from the Western color scheme.
  - `--setup-only` brings each face to the top without turning it.
  - After every move it compares the top face the camera sees with the predicted state.
  - A full F (tip plus turn) was verified 8/8.
  - About 70 s per set-up, 42 s when only a tip is needed.
- **`cube_scan5.py`:** reads U, R, F, L and B from above, using the tested set-ups, and infers D with `cube_map.infer_bottom`. It has a live page at http://localhost:8765 (`cube_map_ui.MapUI`). If a just-set-down face can't be detected (an all-white face on the white table), it samples colors at the predicted position. Known issues from the last scrambled run:
  - A face found only by the solid-color blob detector can fail to read.
  - Red and orange get confused. That run read two orange centers; joint color clustering, as in `cube_tumble.classify_all`, would fix it.
  - The cube drifts slowly along the arm across set-downs, because the fixture tag is not found while the cube is held.

## Architecture notes

**`cube_vision` is not a ROS package.** It has no `package.xml` or `setup.py`, so colcon ignores it and nothing on the robot side imports it yet. Tests and `scripts/draw_grid.py` find it through the cwd or `sys.path`. `color_classifier.py`, `facelet.py`, `test_detector.py` and `test_facelet.py` are empty placeholders for the planned color-classification and facelet stages.

**`sticker_detector.find_stickers` pipeline** (takes an RGB image, returns a `StickerGrid` or `None`):
1. `_sticker_mask`: HSV threshold for saturated pixels OR bright low-saturation pixels (white stickers).
2. `_square_candidates`: square-ish contours, as `[cx, cy, side]`, sized relative to the image's shorter side.
3. `_pick_size_cluster`: keep the largest group of similar-sized squares. If `expected_sticker_px` is given (e.g. from depth and intrinsics), first filter to within ±40% of it.
4. `_lattice_params`: pitch and rotation from nearest-neighbor vectors. The angle is averaged as 4θ because a square grid has 90° symmetry, so rotation is only resolved within ±45°.
5. `_fit_lattice`: try every point as the center sticker and keep the 3x3 lattice that matches the most points.

`centers[row, col] = (x, y)` follows image orientation, with NaN for missing stickers. A grid needs at least `min_stickers` (6) matches. Tests build synthetic faces with `make_face(angle, clutter, hide)` in `test_sticker_detector.py` and check center positions to within 3 px.

**Two separate detectors exist.** `stretch_joint_reader/cube_contour.py` is a standalone ROS node with its own `find_stickers`, which works differently: it runs CLAHE, then Canny edges, then solid-color square regions on **BGR** frames, and falls back to a "color blob" mask. It draws a rotated box around the face and does not use `cube_vision`. `cube_vision` expects **RGB**, so convert ROS/cv2 BGR frames before calling it. The head camera (`/camera/color/image_raw`) is mounted sideways, so `cube_contour.py` rotates any non-gripper topic 90° clockwise.

**`cube_contour` is the shared detector module.** `cube_scanner.py` and `cube_track.py` both use `cube_contour.find_face(frame, PARAMS)` and its color constants, through a plain `import cube_contour` rather than a package import. These scripts therefore only work when run from that directory or with it on `PYTHONPATH`. `cube_contour` reads `sys.argv` **at import time** to set `TOPIC`, `ROTATE` and `GUI`, so `cube_track.py` hides its own flags around the import. Keep that pattern in any new script that imports it. `find_face(...)[3]` is `(centers, pitch, n_matched)` or `None`.

**Solved (single-color) faces:** the per-sticker detectors merge same-color stickers into one blob. When they find fewer than 5 stickers, `find_face` falls back to `find_uniform_face`. It looks for a saturated square blob about 9 stickers in size, accepts it only if darker seams show at the 1/3 and 2/3 lines, and splits it into 9 synthetic stickers. It cannot find an all-white face on a white table.

**Wrist yaw zero is off on this robot.** `joint_wrist_yaw = 0` is not in line with the arm. `cube_track.WRIST_YAW_STRAIGHT` (0.769 rad, set by eye with keyboard teleop) is the straight value, overridable with `--yaw`. The wrist roll servo also uses the default `zero_t` (2048), not a calibrated value.

**`cube_track.py` control loop:** it moves to a look-down pose (lift, wrist pitch about -1.5, gripper open). Then for each new frame, it turns the face-center pixel error into meters using a 19 mm sticker pitch (no depth or intrinsics), and corrects only `wrist_extension`, with gain, deadband, max step and clipping to `EXT_LIMITS`. The base never moves, so error across the arm's axis is only displayed. When the cube is lost, the robot holds still. `--ext-axis y --ext-sign -1` was verified on the robot on 2026-11-23. Any camera it launched is stopped by killing its process group on exit.

**`run.py`** subclasses `hello_helpers.hello_misc.HelloNode` (from `stretch_ros2`). It switches the robot to position mode and then runs a hard-coded sequence of blocking `move_to_pose` calls (lift, wrist extension, wrist yaw/pitch/roll, gripper). Joint names follow the Stretch driver's conventions (`joint_lift`, `wrist_extension`, `joint_wrist_*`, `joint_gripper_finger_left`).

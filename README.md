# Kinova Gen3 Lite: Omega.7 Teleoperation & VLA Dataset Collection

ROS 2 **Jazzy** + **ros2_kortex**. A **Force Dimension Omega.7** haptic device teleoperates a
**Kinova Gen3 Lite** (6-DoF + 2-finger gripper) with Cartesian **twist** commands. A wrist
camera records demonstrations, and the recordings are converted to the **LeRobot** format
for training **ACT** (or other) policies.

### Demo: teleoperated peg-in-hole demonstration

[![Teleoperated peg-in-hole demonstration](docs/media/teleop_demo.webp)](docs/media/teleop_demo.mp4)

*33 s, real time (plays automatically; full-resolution video: [`docs/media/teleop_demo.mp4`](docs/media/teleop_demo.mp4)).
(a) the operator moves the Omega.7 haptic device, (b) the Kinova Gen3 Lite follows and inserts the peg into the
hole, (c) global camera and (d) wrist camera: the two camera views that are recorded for the dataset,
with the task instruction "insert the peg into the hole".*

### Demo: trained policy running on the robot

[![Autonomous peg-in-hole insertion by the trained SmolVLA policy](docs/media/policy_deployment.webp)](docs/media/policy_deployment.mp4)

*33 s, real time, single uncut take (full-resolution video:
[`docs/media/policy_deployment.mp4`](docs/media/policy_deployment.mp4)). The SmolVLA policy, trained on the
teleoperated demonstrations above, picks up the peg and inserts it into the hole on its own, with no human input
(`training/run_policy.sh`, §16.2). (a) third-person view, (b) close-up of the insertion. The policy's own wrist
and global camera views were not recorded in this take.*

---

## Contents
1. [System overview](#1-system-overview)
2. [Hardware](#2-hardware)
3. [Software & environments](#3-software--environments)
4. [Repository layout](#4-repository-layout)
5. [Build](#5-build)
6. [Running teleoperation](#6-running-teleoperation)
7. [How the twist teleop works](#7-how-the-twist-teleop-works)
8. [Dataset collection](#8-dataset-collection)
9. [Inspecting a recording](#9-inspecting-a-recording)
10. [Converting to LeRobot](#10-converting-to-lerobot)
11. [ROS topics reference](#11-ros-topics-reference)
12. [Tuning parameters](#12-tuning-parameters)
13. [Known limitations](#13-known-limitations)
14. [Troubleshooting](#14-troubleshooting)
15. [Training SmolVLA](#15-training-smolvla)
16. [Verifying a trained policy (offline + robot)](#16-verifying-a-trained-policy-offline--robot)

---

## 1. System overview

```
Omega.7 ──USB──> omega_stream_tcp (Force Dimension SDK, TCP :5005)
                       │
                       ▼
               omega_tcp_reader ──> /omega/pose, /omega/gripper, /omega/raw
                       │
                       ▼
               omega_twist_teleop ──> /twist_controller/commands (Twist, tool frame, deg/s)
                  ▲        │      ──> gripper action (GripperCommand)
     SPACE clutch │        │      ──> /teleop/* (ee_pose, target_pose, cmd_twist, cmd_gripper, engaged)
 (keyboard_clutch)│        ▼
                  │   ros2_control + kortex_driver ──Ethernet──> Gen3 Lite
                  │        │
                  │        └──> /joint_states, /tf
                  │
 episode_manager ──> /episode/status (start / success / fail + instruction)
 usb_cam (wrist) ──> /wrist_cam/image_raw/compressed
 realsense2_camera (global) ──> /global/cam/color/image_raw/compressed
                       │
                       ▼
              ros2 bag record (mcap)  ──>  tools/bag_to_lerobot.py  ──>  LeRobot dataset
```

---

## 2. Hardware

| Device | Connection | Notes |
|---|---|---|
| Kinova Gen3 Lite | Ethernet (USB-Ethernet adapter) | Right arm `192.168.2.10`, left arm `192.168.3.11` |
| Force Dimension Omega.7 | USB | 7 DoF: position, orientation, gripper |
| Wrist camera: Logitech C270 | USB | `/dev/v4l/by-id/usb-046d_C270_HD_WEBCAM_02DFE210-video-index0` (unit replaced 2026-11-14; old unit was `DEAE2210`) |
| Global camera: Intel RealSense D415 (serial 105422062148) | USB, via **powered** extension | Links at USB 2.1 here → **color only** (640×480 @ 30). Color + depth gives no frames |

Both cameras run together on the powered extension at 30 Hz each (tested). A passive extension
or a direct connection gave dropped/incomplete RealSense frames.

**Wrist camera image settings.** The C270 defaults (auto exposure, auto white balance, 60 Hz mains,
dynamic frame rate) caused brightness swings, color drift, flicker and drops to 15 fps. The launch
file applies these fixed settings with `v4l2-ctl` 3 s after the camera starts:

| Control | Value | Why |
|---|---|---|
| `power_line_frequency` | `1` (50 Hz) | matches the mains: no flicker / banding |
| `exposure_dynamic_framerate` | `0` | camera may not drop to 15 fps in dim light |
| `auto_exposure` / `exposure_time_absolute` | `1` (manual) / `100` (= 10 ms) | stable brightness, low motion blur |
| `gain` | `0` | least noise and clipping |
| `brightness` | `128` | default (was 50) |
| `white_balance_automatic` / `white_balance_temperature` | `0` / `4000` | stable colors |
| `backlight_compensation` | `0` | |

Settings are lost when the camera is unplugged, **and every time `usb_cam` starts** (it USB-resets
the camera and sets its own brightness / auto modes). The launch file therefore waits until
`/wrist_cam/image_raw` is publishing, then applies the settings (look for
`=== wrist camera settings applied ===`). If you start the wrist camera by hand with `ros2 run`,
run the two commands below **after** it has started.
If the camera was replugged and you don't want to restart the launch file, restore them by hand.
Use **two commands**: values like `gain` are ignored while auto exposure is still on.
```bash
D=$(realpath /dev/v4l/by-id/usb-046d_C270_HD_WEBCAM_02DFE210-video-index0)
v4l2-ctl -d $D -c auto_exposure=1 -c white_balance_automatic=0 -c exposure_dynamic_framerate=0
v4l2-ctl -d $D -c power_line_frequency=1 -c brightness=128 -c backlight_compensation=0 \
               -c exposure_time_absolute=100 -c gain=0 -c white_balance_temperature=4000
```
If it is unplugged **while the launch file runs**, `usb_cam` stops publishing and does not reconnect:
restart the launch file (and mark a running episode as fail with `f`). Secure the cable along the arm.

To re-tune live
(watch `/wrist_cam/image_raw` in rqt_image_view, then copy the values into the launch file):
```bash
D=$(realpath /dev/v4l/by-id/usb-046d_C270_HD_WEBCAM_02DFE210-video-index0)
v4l2-ctl -d $D -c exposure_time_absolute=150     # keep ≤ 330 for 30 fps; higher = brighter + more blur
v4l2-ctl -d $D --list-ctrls                      # show current values
```
Tuned with the camera facing the bench; after mounting it on the gripper, re-check exposure.

**Wrist camera timing:** its message header stamps are wrong by 0.4–1 s (varies per run, a `usb_cam`
clock issue; −0.88 s in session_20261125_154904). Never sync on them; the converter uses receive time.
Re-measured after the exposure fix (session_20261125_154904, cross-correlation of image motion with
joint speed): wrist images arrive **~20 ms**, global images **~40 ms** after the matching
`/joint_states`, both under one 20 fps frame (50 ms). (Before the exposure fix, covering both cameras
showed wrist ~100 ms later than global.) RealSense header stamps are usable (~35 ms before receive).

---

## 3. Software & environments

| Component | Where |
|---|---|
| ROS 2 Jazzy | `/opt/ros/jazzy` |
| Workspace | `~/kinova_vla_teleop` (colcon) |
| ros2_kortex (driver, bringup, description) | `src/ros2_kortex` |
| PickNik twist / fault controllers | `src/picknik_controllers` |
| Force Dimension SDK 3.17.7 | `sdk-3.17.7-linux-x86_64-gcc/sdk-3.17.7/bin` |
| usb_cam, compressed_image_transport | apt (`ros-jazzy-usb-cam`) |
| realsense2_camera 4.58 + librealsense 2.58 | apt (`ros-jazzy-realsense2-camera`) |
| rqt_image_view (camera check) | apt (`ros-jazzy-rqt-image-view`) |
| LeRobot 0.6.2 | conda env `lerobot` (source in `~/lerobot`) |
| rosbags, pinocchio, scipy, pandas (converter) | pip, inside the `lerobot` env (§3.1 step 7) |

**Shell environment** (in `~/.bashrc`):
```bash
source /opt/ros/jazzy/setup.bash
source ~/kinova_vla_teleop/install/setup.bash
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
```

> ⚠️ Don't run `ros2` commands while the `lerobot` conda env is active (`conda deactivate` first).
> Use conda only for the converter and for training.

### 3.1 Installation on a new PC

Tested on **Ubuntu 24.04**, ROS 2 **Jazzy**, NVIDIA driver 580 (GPU only needed for training).

**1. ROS 2 Jazzy + tools**: install `ros-jazzy-desktop` following
<https://docs.ros.org/en/jazzy/Installation/Ubuntu-Install-Debs.html>, then:
```bash
sudo apt install python3-colcon-common-extensions python3-rosdep python3-vcstool \
  ros-jazzy-rmw-cyclonedds-cpp ros-jazzy-xacro ros-jazzy-rosbag2-storage-mcap \
  ros-jazzy-usb-cam ros-jazzy-compressed-image-transport ros-jazzy-rqt-image-view \
  ros-jazzy-realsense2-camera v4l-utils ffmpeg
```

**2. Workspace**: this repo + the third-party packages at the recorded commits (`dependencies.repos`):
```bash
cd ~
git clone https://github.com/Saitej01/kinova_vla_teleop.git
cd kinova_vla_teleop
vcs import src < dependencies.repos
sudo rosdep init        # only once per PC (skip if it says already initialized)
rosdep update
rosdep install --from-paths src --ignore-src -r -y
source /opt/ros/jazzy/setup.bash
colcon build --symlink-install
```

**3. Shell environment**: add to `~/.bashrc`, then open a new terminal:
```bash
source /opt/ros/jazzy/setup.bash
source ~/kinova_vla_teleop/install/setup.bash
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
```

**4. Omega.7 (USB permission)**: the SDK and `omega_stream_tcp` are already in this repo:
```bash
echo 'SUBSYSTEM=="usb", ATTRS{idVendor}=="1451", MODE="0666", GROUP="plugdev"' | \
  sudo tee /etc/udev/rules.d/10-omega_3_USB.rules
sudo udevadm control --reload-rules && sudo udevadm trigger
sudo usermod -aG plugdev $USER     # log out / in afterwards
```
Rebuild the stream tool only if it does not start (`cd sdk-3.17.7-linux-x86_64-gcc/sdk-3.17.7/examples/CLI/omega_stream_tcp && make`).

**5. Robot network**: connect the Gen3 Lite by Ethernet and give the PC's Ethernet port a
static IP in the robot's subnet (robot: `192.168.2.10` right arm, `192.168.3.11` left arm).
Check with `ping 192.168.2.10`.

**6. Cameras**: plug in the C270 and the D415, then check:
```bash
v4l2-ctl --list-devices      # C270 must appear; WRIST_CAM path in the launch file uses /dev/v4l/by-id/
rs-enumerate-devices -s      # D415 must appear
```
A different C270 has a different serial: update `WRIST_CAM` in `src/omega_teleop/launch/twist_teleop.launch.py`.

**7. LeRobot env (converter + training)**: Miniconda at `~/miniconda3` (the training scripts expect this path), then the env:
```bash
sudo apt install -y git-lfs                   # without it the lerobot checkout fails half-way
wget https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh -O /tmp/miniconda.sh
bash /tmp/miniconda.sh -b -p ~/miniconda3
~/miniconda3/bin/conda init bash
~/miniconda3/bin/conda config --set auto_activate_base false   # keep conda out of ROS terminals
# open a new terminal, then:
conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/main
conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/r
conda create -y -n lerobot python=3.12
conda activate lerobot
unset PYTHONPATH                              # ROS (from ~/.bashrc) must not leak into the env
conda install -y -c conda-forge ffmpeg
git clone https://github.com/huggingface/lerobot.git ~/lerobot
cd ~/lerobot && git checkout d3793b7e        # version used here (0.6.2)
pip install -e ".[smolvla,training,dataset_viz]"   # smolvla alone has no dataset tools in 0.6.2
pip install rosbags pin scipy pandas          # bag reader, pinocchio (FK), converter deps
conda deactivate
```
Check: `env -u PYTHONPATH ~/miniconda3/envs/lerobot/bin/python -c "import lerobot, torch, pinocchio, rosbags, scipy; print(torch.cuda.is_available())"`

> ROS and conda in the same terminal: `~/.bashrc` sources ROS, which sets `PYTHONPATH`. Run the
> converter / training either with `conda activate lerobot` + `unset PYTHONPATH`, or by calling the
> env's python directly: `env -u PYTHONPATH ~/miniconda3/envs/lerobot/bin/python ...`.
> Use a separate terminal for `ros2` commands.

**8. Check the installation**
```bash
ros2 launch omega_teleop twist_teleop.launch.py      # robot, Omega, cameras come up (§6)
~/miniconda3/envs/lerobot/bin/python -c "import lerobot, torch, pinocchio, rosbags; print(torch.cuda.is_available())"
```

---

## 4. Repository layout

```
kinova_vla_teleop/
├── src/omega_teleop/
│   ├── launch/twist_teleop.launch.py      # Omega + robot + wrist & global cams + switch to twist_controller
│   └── omega_teleop/
│       ├── omega_tcp_reader.py            # Omega TCP stream -> ROS topics
│       ├── omega_twist_teleop.py          # MAIN teleop: Omega -> Cartesian twist (hardware)
│       ├── keyboard_clutch.py             # SPACE = engage / disengage
│       ├── episode_manager.py             # s / e / f / i keys -> /episode/status
│       ├── omega_velocity_teleop.py       # joint-velocity (DLS) teleop: SIMULATION ONLY
│       └── omega_position_teleop.py       # older joint-position teleop
├── tools/
│   ├── inspect_bag.py                     # plots + frame grid + video from a recording
│   ├── bag_to_lerobot.py                  # recording(s) -> LeRobot v3 dataset
│   ├── check_session.py                   # is a recorded session usable? (episodes, clutch, motion)
│   ├── check_singularity.py               # pose stuck? singularity / joint-limit check (pose or bag)
│   └── check_joint_rate.py                # real /joint_states rate (§13)
├── tests/kortex_speed_rate/               # standalone high-level command rate test (§13)
├── training/                              # SmolVLA: check dataset, train, evaluate offline (§15)
├── dependencies.repos                     # third-party packages in src/ (vcs import, §3.1)
├── start_teleop.sh                        # old multi-tab script (superseded by the launch file)
└── sdk-3.17.7-linux-x86_64-gcc/           # Force Dimension SDK (omega_stream_tcp)
```

---

## 5. Build

```bash
cd ~/kinova_vla_teleop
colcon build --packages-select omega_teleop     # after changing teleop code / launch file
source install/setup.bash
```
A full workspace build (`colcon build`) is only needed after changing `ros2_kortex` or the controllers.

---

## 6. Running teleoperation

Each block below runs in its own terminal.

**T1: Omega + robot + cameras + controller switch**
```bash
ros2 launch omega_teleop twist_teleop.launch.py robot_ip:=192.168.3.11 launch_rviz:=false
# options: robot_ip:=192.168.3.11 (left arm)   use_wrist_cam:=false   use_global_cam:=false   launch_rviz:=false
```
This launch file:
1. starts `omega_stream_tcp` (Force Dimension SDK) and, 2 s later, `omega_tcp_reader`;
2. includes `kortex_bringup/gen3_lite.launch.py` (driver, controllers, RViz);
3. starts the wrist camera (`/wrist_cam/...`, 640×480 @ 30 fps);
4. starts the global RealSense, color only (`/global/cam/color/...`, 640×480 @ 30 fps);
5. waits until `joint_trajectory_controller` is active, then calls:
   ```bash
   ros2 service call /controller_manager/switch_controller controller_manager_msgs/srv/SwitchController \
     "{activate_controllers: [twist_controller], deactivate_controllers: [joint_trajectory_controller], strictness: 1, activate_asap: true}"
   ```
   Wait for `=== twist_controller switch requested ===` and check that the response above it says `ok=True`.
6. then sets `robot_state_publisher` `publish_frequency` to 100. Wait for
   `=== robot_state_publisher: publish_frequency 100 ===`. With the default (20) it skips joint
   states that arrive < 50 ms apart, so TF is only ~12 Hz in twist mode; with 100, TF follows every
   joint state (~20 Hz).

**Check the camera feeds** (optional):
```bash
ros2 run rqt_image_view rqt_image_view
# pick /wrist_cam/image_raw or /global/cam/color/image_raw (raw or compressed)
ros2 topic hz /global/cam/color/image_raw          # expect ~30 Hz
```
Don't pick the `compressedDepth` transport for a color image: it floods
`Compression requires single-channel 32bit-floating point or 16bit raw depth images` errors.

**T2: teleop node**
```bash
ros2 run omega_teleop omega_twist_teleop --ros-args -p position_scale:=2.0
# first test without rotation:  --ros-args -p use_orientation:=false
# tool-frame teleop:            --ros-args -p motion_frame:=tool   (see §12)
```

**T3: clutch** (this terminal must have keyboard focus)
```bash
ros2 run omega_teleop keyboard_clutch
```
| Key | Action |
|---|---|
| `SPACE` | engage: the robot follows the Omega's motion from now on. Press again to disengage (robot stops) |
| `q` | quit |

**Stopping:** press Ctrl+C in **T2 first** (the teleop sends a zero twist when it exits), then the other terminals.

> ⚠️ The twist controller has **no timeout**: the robot keeps the last velocity it received.
> Always stop the teleop node cleanly, and keep the e-stop within reach.

---

## 7. How the twist teleop works

`omega_twist_teleop.py` runs at 100 Hz:

1. **Clutch-in** stores the Omega pose and the robot tool pose as "anchors".
2. **Target position** = robot anchor + `position_scale × axis_map × (Omega position − Omega anchor)`,
   smoothed (`ema_tau`) and limited to `max_offset` from the anchor.
3. **Target orientation** = `dR × robot_R0`, where `dR = A · (omega_R · omega_R0⁻¹) · Aᵀ`.
   The tool turns by the same amount and about the same base axis as the Omega handle.
4. **P-control:** `v = kp × (target − current)`, limited by `max_lin_vel`/`max_ang_vel`,
   with acceleration limits `max_lin_acc`/`max_ang_acc`.
5. The twist is converted to the **tool frame** and angular velocity to **deg/s**,
   because the Kortex driver interprets twists in the tool frame with angular in deg/s.
6. The gripper follows the Omega gripper: normalized command 0..1 → joint target
   `0.0 + s × 0.8` rad, sent with the `GripperCommand` action.

Current tool pose comes from TF (`base_link` → `tool_frame`), updated at the joint-state rate:
~20 Hz in twist mode (needs `publish_frequency 100`, set by the launch file; ~12 Hz without it).

---

## 8. Dataset collection

### 8.1 Before a session
- Lighting: the wrist view under the arm is dark. Add a lamp over the workspace.
- Keep the camera mount and the scene layout identical across sessions.
- Plan for **≥ 50 successful demos** per task. Vary the hole position slightly between episodes.

### 8.2 Terminals
Run T1–T3 from [section 6](#6-running-teleoperation), plus:

**T4: episode manager** (needs keyboard focus while recording)
```bash
ros2 run omega_teleop episode_manager --ros-args -p instruction:="insert the peg into the hole"
```
| Key | Action |
|---|---|
| `s` | start episode |
| `e` | end episode: **success** |
| `f` | end episode: **fail** (a real failed attempt; kept in the bag, converted only with `--include-fail`) |
| `d` | end episode: **discard** (bad take: wrong move, slip, fault, started by mistake; never converted) |
| `h` | robot to **home** (only moves the robot; does not change the episode). Clutch must be off |
| `x` | stop the home motion (robot holds where it is) |
| `i` | type a new instruction |
| `q` | quit |

**Home pose** (`h`, or `ros2 run omega_teleop go_home`): switches to `joint_trajectory_controller`, moves
smoothly to the home joints (max 20°/s, at least 3 s), then switches back to `twist_controller` so the
teleop works again (same switch request as the launch file, §6 step 5, then a check that
`twist_controller` is really active). Wait for `home: done - twist_controller active` before engaging. Home angles are in
degrees as shown in the Kinova web app (0–360), default `[358.799, 0.169, 120.361, 320.507, 307.892, 37.219]`.
Change them or the speed with parameters, e.g.
`--ros-args -p home_deg:="[...]" -p home_speed_deg:=15.0`; `-p home_open_gripper:=true` also opens the gripper.
Code: `src/omega_teleop/omega_teleop/go_home.py`.

**T5: recorder** (Ctrl+C to stop)
```bash
mkdir -p ~/vla_data
ros2 bag record -o ~/vla_data/session_$(date +%Y%m%d_%H%M%S) \
  /joint_states /dynamic_joint_states /tf /tf_static /robot_description \
  /teleop/ee_pose /teleop/target_pose /teleop/cmd_twist /teleop/cmd_gripper /teleop/engaged \
  /twist_controller/commands \
  /omega/pose /omega/gripper /omega/raw \
  /episode/status \
  /wrist_cam/image_raw/compressed /wrist_cam/camera_info \
  /global/cam/color/image_raw/compressed /global/cam/color/camera_info
```
Record the `compressed` (JPEG) image topics, not `image_raw`: raw 640×480 RGB at 30 Hz is ~28 MB/s per camera.

### 8.3 Per episode
```
reset scene → press s (T4) → SPACE (T3) to engage
→ perform the task (clutch on/off as needed) → SPACE to disengage → press e (success), f (fail) or d (discard)
→ press h (T4): robot goes home → wait for "home: done" → next episode
```
- **Start the bag first.** `episode_manager` only publishes the episode state; only `ros2 bag record` saves data.
  If no recorder is running, `episode_manager` prints `WARNING: ros2 bag record is NOT running` (at start, on `s`,
  and every 3 s during an episode). Those episodes are lost; press `d`, start the bag, and redo them.
- **Keep recording continuously.** Don't stop the recorder between episodes; episodes are cut later using `/episode/status`.
- **Clutch freely.** Frames with the clutch off are removed automatically during conversion.
- An episode that never gets `e`/`f`/`d` is skipped by the converter.
- **`f` vs `d`:** `f` = an honest attempt that failed (useful failure data, kept separately); `d` = a take you
  want to throw away (operator mistake, robot fault, wrong start). `d` episodes are never converted.
- **Wrong key pressed?** The bag cannot be edited; add a correction file to the session folder instead,
  e.g. `~/vla_data/session_XXXX/episode_labels.json` with `{"11": "fail"}` (episode number from
  `tools/check_session.py`; labels `success` / `fail` / `discard`). The converter and `check_session.py` use it.
  Do this **before** converting the session; already converted episodes must be removed from the dataset.

### 8.4 Where the data goes
```
~/vla_data/session_YYYYMMDD_HHMMSS/
├── metadata.yaml                  # topics, counts, duration
└── session_..._0.mcap             # all messages (images + robot data), timestamped
```
Roughly 1.5 MB/s per camera (about 2 GB per 10 min with both). Check a recording with:
```bash
ros2 bag info ~/vla_data/session_...
```
Expected rates: wrist and global cameras ~30 Hz each, `/joint_states` and `/tf` ~20 Hz (twist mode),
teleop topics 100 Hz. Bags recorded before 2026-11-18 have `/tf` at only ~12 Hz.

---

## 9. Inspecting a recording

System python (not conda):
```bash
source /opt/ros/jazzy/setup.bash
python3 tools/inspect_bag.py ~/vla_data/session_... ~/vla_data/session_..._view
```
Outputs in the `_view` folder:
| File | Content |
|---|---|
| `signals.png` | joints, gripper (command vs joint), EE position, commanded speed, clutch, camera frame gaps; episodes shaded green (success) / red (fail) |
| `frames.jpg` | grid of wrist frames with timestamps |
| `wrist_full.mp4` | full wrist video |

Mcap files can also be opened directly in **Foxglove Studio**.

---

## 10. Converting to LeRobot

**One-time setup:** the `lerobot` env from [§3.1 step 7](#31-installation-on-a-new-pc).

**Convert** (dry run first):
```bash
conda activate lerobot
unset PYTHONPATH                 # drop the ROS python path (this terminal only)
cd ~/kinova_vla_teleop
python tools/bag_to_lerobot.py ~/vla_data/session_* --out ~/vla_data/lerobot_datasets/peg_in_hole --fps 20 --dry-run
python tools/bag_to_lerobot.py ~/vla_data/session_* --out ~/vla_data/lerobot_datasets/peg_in_hole --fps 20 --overwrite
```
**Add new sessions to an existing dataset** (`--append`):
```bash
python tools/bag_to_lerobot.py ~/vla_data/session_* --out ~/vla_data/lerobot_datasets/peg_in_hole --fps 20 --append
```
- The converted session names are kept in `<out>/converted_sessions.txt`. With `--append`, sessions already
  listed there are skipped, so `session_*` can be passed every time and only new sessions are added.
- The dataset's fps and cameras must match the run (`--fps`, `--cams`), otherwise it stops with an error.
- Datasets made before `--append` existed have no `converted_sessions.txt`: pass only the NEW sessions the
  first time (or rebuild once with `--overwrite`).
- Without `--append` or `--overwrite`, an existing `--out` is never touched (the converter stops).
| Option | Default | Meaning |
|---|---|---|
| `--fps` | 20 | dataset frame rate (keep ≤ 20, see [§13](#13-known-limitations)) |
| `--cams` | `wrist,global` | cameras to include. Bags missing one are skipped; use `--cams wrist` for recordings made before the RealSense was added |
| `--action` | `target` | `target` = pose the controller was driving to; `ee_next` = actual next-frame pose |
| `--include-fail` | off | also keep failed episodes |
| `--keep-clutch` | off | keep frames with the clutch off |
| `--state-mode` | `interp` | `interp` = joints interpolated to the frame time, EE pose computed from the joints (forward kinematics); `latest` = old method (latest sample, EE pose from TF) |
| `--task` | from recording | override the instruction text |
| `--min-frames` | 20 | skip shorter episodes |
| `--overwrite` | off | delete `--out` first, then build it from the given sessions |
| `--append` | off | add episodes to the existing `--out` (sessions already in it are skipped) |
| `--repo-id` | `local/peg_in_hole` | dataset id |

**What the converter does:**
1. Splits episodes using `/episode/status`. Keeps **success** only by default.
2. Builds a fixed `--fps` frame clock over each episode.
3. Drops frames where `/teleop/engaged == false` (idle start/end and clutch pauses).
4. For each frame: nearest image from **each** camera (within half a frame period, otherwise the frame is dropped), latest command, and the robot state **interpolated to the frame time**:
   - joints and gripper: linear interpolation between the two `/joint_states` messages around the frame time, so a 20 fps clock never repeats or skips a robot sample;
   - EE pose: forward kinematics (pinocchio) from the interpolated joints, using the `/robot_description` stored in the bag (identical to TF: 0.0 mm / 0.0° difference), so it is 20 Hz even in old bags with 12 Hz TF.

**Dataset features:**
| Key | Shape | Contents |
|---|---|---|
| `observation.images.wrist` | 480×640×3 video | wrist RGB (C270) |
| `observation.images.global` | 480×640×3 video | global RGB (RealSense D415 color) |
| `observation.state` | 14 | joint_1..6 [rad], gripper joint [rad], EE x y z [m], EE qx qy qz qw |
| `action` | 8 | EE x y z, qx qy qz qw (target pose), gripper command [rad, 0.0 open … 0.8 closed] |
| `extra.joint_vel` / `extra.joint_effort` | 6 / 6 | joint velocities / efforts |
| `extra.cmd_twist` | 6 | commanded twist (base frame, m/s, rad/s) |
| `extra.ee_vel` | 6 | actual EE twist = J(q)·joint_vel (base frame, m/s, rad/s; zeros with `--state-mode latest`) |
| `extra.ee_next` / `extra.target_pose` | 7 / 7 | next-frame EE pose / controller target |
| `extra.omega_pose` / `extra.omega_gripper` | 7 / 1 | raw operator input |
| `task` | text | instruction |

Policies only use `observation.*` and `action`. The `extra.*` columns are stored for later experiments and are ignored by ACT.
Poses are in `base_link`. Quaternion signs are kept continuous within each episode.

**View the dataset:**
```bash
lerobot-dataset-viz --repo-id local/peg_in_hole --root ~/vla_data/lerobot_datasets/peg_in_hole --episode-index 0
```

**Output layout (LeRobot v3.0):**
```
~/vla_data/lerobot_datasets/peg_in_hole/
├── data/chunk-000/file-000.parquet
├── videos/observation.images.wrist/chunk-000/file-000.mp4
├── videos/observation.images.global/chunk-000/file-000.mp4
└── meta/ (info.json, stats.json, tasks.parquet, episodes/)
```

---

## 11. ROS topics reference

| Topic | Type | Rate | Published by |
|---|---|---|---|
| `/omega/pose` | PoseStamped | ~500 Hz | omega_tcp_reader |
| `/omega/gripper` | Float64 | ~500 Hz | omega_tcp_reader |
| `/omega/raw` | Float64MultiArray | ~500 Hz | omega_tcp_reader |
| `/twist_controller/commands` | Twist (tool frame, m/s + **deg/s**) | 100 Hz | omega_twist_teleop |
| `/teleop/ee_pose` | PoseStamped (base, stamp = TF stamp) | 100 Hz (republished; new data only at the /tf rate) | omega_twist_teleop |
| `/teleop/target_pose` | PoseStamped (base) | 100 Hz while engaged | omega_twist_teleop |
| `/teleop/cmd_twist` | TwistStamped (base, m/s + rad/s) | 100 Hz | omega_twist_teleop |
| `/teleop/cmd_gripper` | Float64 (0..1) | 100 Hz | omega_twist_teleop |
| `/teleop/engaged` | Bool | 100 Hz | omega_twist_teleop |
| `/omega_teleop/toggle_clutch` | Trigger (service) | – | omega_twist_teleop |
| `/episode/status` | String (JSON) | 2 Hz + on change | episode_manager |
| `/joint_states` | JointState | ~20 Hz (twist mode) | joint_state_broadcaster |
| `/tf` | TFMessage | ~20 Hz in twist mode (~12 Hz before the `publish_frequency` fix) | robot_state_publisher |
| `/wrist_cam/image_raw/compressed` | CompressedImage | 30 Hz | usb_cam |
| `/global/cam/color/image_raw/compressed` | CompressedImage | 30 Hz | realsense2_camera |

---

## 12. Tuning parameters

Pass with `--ros-args -p name:=value` to `omega_twist_teleop`:

| Parameter | Default | Meaning |
|---|---|---|
| `position_scale` | 1.0 | Omega → robot motion scale |
| `orientation_scale` | 1.0 | Omega → gripper rotation scale: handle rotation since clutch-in × this (same axis). `0.5` = finer rotation (handle 30° → gripper 15°), `2.0` = larger. Keep one value per dataset |
| `axis_map` | identity | 3×3 Omega → robot axis mapping (row-major) |
| `use_orientation` | true | follow Omega rotation |
| `motion_frame` | `base` | `base`: Omega axes move the gripper along `base_link` axes. `tool`: along the **tool** axes as they were at clutch-in (re-clutch to follow a new gripper orientation). Recorded poses stay in `base_link` either way |
| `ema_tau` | 0.2 s | smoothing of Omega motion |
| *(robot stops at one spot, also in the web app)* | | singularity or joint limit: `python tools/check_singularity.py <6 web-app joint angles>` or `--bag <session>`. Gen3 Lite singular when joint 5 ≈ 0° (wrist), joint 3 ≈ −8° (arm straight), or wrist above the base axis (shoulder). Avoid these poses; plan the task so they are not crossed |
| `max_offset` | 0.25 m | max distance from the clutch-in point (= `max_offset / position_scale` of handle motion). When hit, the teleop prints `REACH LIMIT ...`: re-clutch |
| `kp_lin` / `kp_rot` | 3.0 / 2.0 | P gains |
| `max_lin_vel` / `max_ang_vel` | 0.15 m/s / 0.5 rad/s | speed limits |
| `max_lin_acc` / `max_ang_acc` | 0.5 m/s² / 2.0 rad/s² | acceleration limits |
| `pose_timeout` | 0.3 s | stop if Omega data is older than this |
| `omega_grip_open` / `omega_grip_closed` | 0.5 / 0.0 | Omega gripper range |
| `robot_grip_open` / `robot_grip_closed` | 0.0 / 0.8 rad | robot gripper range (keep in sync with `bag_to_lerobot.py`) |

---

## 13. Known limitations

**Robot rate by control type** (Gen3 Lite, stock Kinova API, measured 2026-11-25):

| Control | Rate | Measured with |
|---|---|---|
| Low level (joint position, 1 kHz servoing) | **1000 Hz** loop (848 Hz `/joint_states`, 0.7 % repeated values) | `tools/check_joint_rate.py`, joint_trajectory_controller active |
| High level: joint velocity (`SendJointSpeedsCommand`) or twist | **40 Hz** (25.0 ms per call) | `tests/kortex_speed_rate` `--mode zero` / `--mode jog` |
| High level + gripper command every cycle | **20 Hz** (25 ms + 25 ms per cycle) | `tests/kortex_speed_rate` `--mode zero_gripper` |

Every high-level call (twist, joint speed, gripper) takes exactly ~25 ms, whether the arm moves or
not. This is a robot-side limit of the high-level command channel, not of the PC or the network,
so the stock driver is kept as is: twist teleop with the gripper runs at **20 Hz**, and that is the
rate of the recorded robot state and control (cameras stay at 30 fps).

Re-run the measurements (stop the ROS driver first for the `tests/` program):
```bash
python3 tools/check_joint_rate.py --secs 10                      # with the robot launch running
cd tests/kortex_speed_rate && cmake -B build -DCMAKE_BUILD_TYPE=Release && cmake --build build
./build/test_joint_speed_rate --ip 192.168.2.10 --mode zero         # also: zero_gripper, jog --speed 5
```

**Twist mode limits the control loop to ~20 Hz.**
The driver sends each twist and gripper command with a blocking network call (~25 ms each)
inside the 1 kHz loop. Measured values:
| Mode | `/joint_states` | write() time |
|---|---|---|
| joint trajectory | ~1000 Hz | ~0.5 ms |
| twist + gripper controller | ~20 Hz | ~50 ms |
| twist, gripper controller off | ~40 Hz | ~25 ms |

The gripper is needed, so twist mode runs at 20 Hz. A recorded test showed:
| Dataset fps | Repeated states while moving |
|---|---|
| 15 | 0 % |
| **20** | ~1 % |
| 30 | ~33 % ❌ |

**→ Use `--fps 20` (or 15). Never 30.** The table above was measured with the old `latest` method.
The converter now interpolates the robot state to each frame time (§10): 0 repeated states at
20 fps (session_20261117_113300: 193 → 0 joint repeats, 729 → 0 EE repeats). Above 20 fps the
values in between real samples would only be interpolated, so keep ≤ 20. Deploy the trained policy
with the same driver setup so the timing matches.

**Other notes:**
- **Joint velocity control on hardware:** the modified driver switches the actuators to VELOCITY mode, and the arm loses holding torque and drops. **Use `omega_velocity_teleop` in simulation only.**
- **Angular twist units:** the Kortex driver passes angular twist through as **deg/s**. The teleop converts rad/s → deg/s; any other node publishing to `/twist_controller/commands` must do the same.
- **Twist frame:** twists are interpreted in the **tool frame** (hard-coded in the driver).
- **RealSense on USB 2:** the D415 links at USB 2.1 through the extension, so only the color stream is used. Depth needs a real USB 3 link (5000M in `lsusb -t`).

---

## 14. Troubleshooting

| Symptom | Fix |
|---|---|
| `TF not available ... two or more unconnected trees` once at startup | Harmless; TF hasn't arrived yet. If it repeats, check that the robot launch is running |
| Robot doesn't move after SPACE | Check `ros2 control list_controllers`: `twist_controller` must be active and the switch response `ok=True`. Check the driver log for faults |
| Rotation doesn't work / is far too slow | Make sure the teleop converts angular to deg/s (it does by default) |
| `usb_cam`: `not a valid V4L2 device: /dev/../../video0` | Pass the real device path (the launch file already resolves the by-id link) |
| `camera calibration file not found` | Harmless for recording |
| Wrist image flickers, changes brightness/color, or drops to ~15 fps | Camera settings were reset (e.g. replugged without the launch file). Re-run the `v4l2-ctl` settings from [§2](#2-hardware) |
| `usb_cam`: `not a valid V4L2 device: /dev/v4l/by-id/...` after swapping the camera | The by-id name contains the serial. Check `ls /dev/v4l/by-id/` and update `WRIST_CAM` in the launch file |
| RealSense looks black & white in Cheese | Cheese shows the infrared camera. Use the ROS driver + `rqt_image_view` (`/global/cam/color/image_raw`) |
| RealSense: `Frames didn't arrive within 5 seconds` / `Incomplete video frame` / `Hardware Error` | Bad USB link: use the powered extension, keep depth off on USB 2. Check with `lsusb -t` |
| `compressed_depth_image_transport ... input format is: rgb8` | Wrong transport picked in rqt_image_view; choose raw or `compressed` |
| `ros2 run omega_teleop episode_manager`: `No executable found` | Rebuild: `colcon build --packages-select omega_teleop && source install/setup.bash` |
| Converter: `paths are missing: .../session_*` | No folder matches the pattern; check `ls ~/vla_data` |
| Converter: `... exists` | Use a new `--out`, `--append` to add to it, or `--overwrite` to rebuild |
| `ros2` errors inside the conda env | `conda deactivate` before running ROS commands |
| Check the real hardware loop rate | `ros2 topic hz /joint_states` or `ros2 topic echo /controller_manager/statistics/full \| grep -A1 current_value` |

---

## 15. Training SmolVLA

Fine-tunes the pretrained **`lerobot/smolvla_base`** (450M parameters, 100M trained) on a
converted dataset. Everything runs in the `lerobot` conda env; the scripts call it directly.

| File | Purpose |
|---|---|
| `training/check_dataset.py` | checks a dataset before training (episodes, NaN, timing, quaternions, gripper, video decoding) |
| `training/train_smolvla.sh` | one command around `lerobot-train` (new run or resume) |
| `training/run_policy.sh` / `run_policy.py` | runs a trained policy on the robot (dry run or real, safety limits) |
| `training/plot_metrics.py` | plots loss / grad norm / lr from the training log (also while training) |
| `training/eval_offline.py` | evaluates a checkpoint on recorded episodes, no robot needed |

**What the model learns:**
- **inputs:** wrist camera (as `camera1`) + global camera (as `camera2`) + `observation.state` (14) + task text;
- **output:** a chunk of 50 future actions (2.5 s at 20 fps), each = target EE pose (x y z qx qy qz qw) + gripper [rad].
  On the robot the target pose goes to the same P-controller as teleop (twist control).

**1. Check the dataset**
```bash
~/miniconda3/envs/lerobot/bin/python training/check_dataset.py ~/vla_data/lerobot_datasets/peg_in_hole --sheet sheet.png
```
Fix every `FAIL`. `--sheet` saves the first / middle / last camera frame of every episode to spot bad episodes.

**2. Train**
```bash
training/train_smolvla.sh ~/vla_data/lerobot_datasets/peg_in_hole peg_v1
```
- Output: `~/vla_data/runs/peg_v1/` (checkpoints every 2000 steps in `checkpoints/`, `last` = newest).
- Defaults: batch 16, 20000 steps, 10% of episodes held out (`EVAL_SPLIT`). Change with environment variables:
  `BATCH=32 STEPS=30000 training/train_smolvla.sh ...` (see the top of the script).
- Datasets with fewer than 10 episodes: `EVAL_SPLIT=0`.
- Extra `lerobot-train` options can be added at the end, e.g. `--policy.optimizer_lr=5e-5`.
- Stopped (Ctrl+C, crash)? Continue from the last checkpoint: `training/train_smolvla.sh --resume peg_v1`.

**Watching the training metrics** (loss, gradient norm, learning rate, speed):
- **Weights & Biases** (live charts in the browser). One-time: create a free account at wandb.ai, then
  `~/miniconda3/envs/lerobot/bin/wandb login` (paste the API key from wandb.ai/authorize). Then train with
  `WANDB=true training/train_smolvla.sh ~/vla_data/lerobot_datasets/peg_in_hole peg_v1`; the terminal prints the
  run link. Project `kinova_peg_in_hole` (`WANDB_PROJECT=...` to change). Only metrics + config are uploaded,
  no checkpoints and no dataset.
- **Without W&B:** the console output is also saved to `~/vla_data/runs/<run_name>.log`. Plot it any time:
  `~/miniconda3/envs/lerobot/bin/python training/plot_metrics.py peg_v1` → `~/vla_data/runs/peg_v1.png`.

Measured on the RTX 5060 Ti (16 GB), batch 16: **4.6 GB GPU memory, ~2.6 steps/s → 20000 steps ≈ 2.2 h.**
Measured on the RTX 3060 (12 GB), batch 16: **~5.6 GB GPU memory, ~1.44 steps/s → 20000 steps ≈ 3.9 h.**
Loss in the log should fall steadily (smoke test: 1.7 → 0.18 in 200 steps).

**3. Verify the model:** offline first, then on the robot. See [§16](#16-verifying-a-trained-policy-offline--robot).

**Data:** the SmolVLA authors found 25 episodes not enough and used 50 (5 start positions × 10).
Vary peg / block positions, keep cameras, lighting and start pose fixed (§8).

---

## 16. Verifying a trained policy (offline + robot)

Two stages, always in this order:

| Stage | Needs the robot? | Answers | Time |
|---|---|---|---|
| **A. Offline evaluation** | no | Does the model predict the operator's motion on episodes it never saw? | ~5 min |
| **B. Robot test** (dry run, then real runs) | yes | Does it actually insert the peg, how often, how fast? | ~1 h for 10 runs |

Passing A is necessary but not enough: only B tells you if the policy works. Skip B only if A already fails.

### 16.1 Offline evaluation (no robot)

**Run it** (`lerobot` conda env python; the run folder from §15):
```bash
cd ~/kinova_vla_teleop
~/miniconda3/envs/lerobot/bin/python training/eval_offline.py ~/vla_data/runs/peg_v2
```
- **Episodes:** by default the **held-out** episodes (the last 10 % of the dataset that training never saw,
  `EVAL_SPLIT`). The terminal prints which, e.g. `held-out (eval_split 0.1): [108, ..., 119]`.
- **Checkpoint:** `last` by default. Another one: `--checkpoint 020000`.
- **Results:** `~/vla_data/runs/peg_v2/eval_offline/<checkpoint>/`
  - `summary.txt`: the error table (also printed in the terminal);
  - `episode_XXX.png`: real vs predicted x / y / z / gripper for each episode;
  - `samples.csv`: every prediction, for your own analysis.

**What it does:** for every 5th frame of each episode the model gets the recorded cameras + state + task,
predicts its 50-action chunk, and the chunk is compared with what the operator really did in the next 50 frames.

**Reading the table** (example: peg_v2 on its 12 held-out episodes):
```
 horizon     | pos err mm rot err deg grip err | stand-still: pos mm rot deg
   1 (0.05s) |       17.2        3.72    0.036 |                20.5    4.27
  10 (0.50s) |       26.0        4.93    0.040 |                36.9    6.47
  50 (2.50s) |       43.5        7.77    0.088 |                76.1   10.16
     all     |       32.1        6.03    0.060 |                53.1    8.10
```
- **horizon:** how far into the future the prediction is. On the robot a new chunk is predicted every 0.5 s,
  so **horizons 1–10 matter most**.
- **stand-still baseline:** the error of a "model" that always says *the robot stays where it is*.
  **The model must be clearly below it**, otherwise it has not learned the task.
- **pos / rot / grip err:** mean distance between predicted and real gripper position [mm], rotation [deg] and
  gripper opening [rad].

| Result | Meaning | Next |
|---|---|---|
| model clearly below baseline (e.g. 26 vs 37 mm at 0.5 s) | learned the task | go to the robot test |
| model ≈ baseline | predicts "stay put" | more / more varied data, more steps, check the dataset (§15) |
| low error on training episodes, high on held-out | memorised, does not generalise | more data with more varied positions |

**Comparing two models (e.g. peg_v1 vs peg_v2):** evaluate both on **the same episodes**, preferably ones neither
was trained on (the new model's held-out episodes are new for the old model too):
```bash
~/miniconda3/envs/lerobot/bin/python training/eval_offline.py ~/vla_data/runs/peg_v1 \
    --dataset ~/vla_data/lerobot_datasets/peg_in_hole \
    --episodes 108 109 110 111 112 113 114 115 116 117 118 119 \
    --out ~/vla_data/runs/peg_v1/eval_offline/on_v2_heldout
```
Result for these 12 episodes: peg_v1 32.2 mm / peg_v2 26.0 mm at 0.5 s; overall 41.5 / 32.1 mm.

**Other checks:**
- **Which checkpoint is best?** Run with `--checkpoint 010000`, `020000`, ... and compare the `all` row. If an
  earlier one is as good, the later steps did not help (peg_v1: 10000 ≈ 20000 steps).
- **Did training itself work?** `--episodes 0 1 2` (training episodes) should give a much lower error than the
  held-out ones. That only shows the model fitted the data, not that it generalises.
- **Plots:** open a few `episode_XXX.png`. The predicted curves should follow the real ones, especially the z
  drop at the insertion and the gripper close / open.

### 16.2 Robot test (`training/run_policy.sh`)

A successful run is shown in the [policy demo video](#demo-trained-policy-running-on-the-robot) at the top.
Tip: record the policy's camera views too, so a failed run can be checked afterwards: start
`ros2 bag record` with the camera topics (§8) before `run_policy.sh`.

**How it works:** closed loop, like a human teleoperator: latest wrist + global image + state → SmolVLA →
chunk of 50 target poses (+ gripper) → the **same P-controller as the teleop** (twist control), with lower speed
limits. A new chunk is predicted every 10 actions (0.5 s); inference takes ~0.3–0.4 s on the RTX 3060 and is
skipped automatically (the chunk is followed from the time the images were taken).

**Smooth re-planning (against oscillation):** SmolVLA builds every chunk from random noise (flow matching), so
two chunks for the same scene differ by ~13 mm. Switching to such a chunk every 0.5 s made the robot wobble.
Two fixes, on by default:
- `--noise-seed 0`: every chunk starts from the **same** noise, so consecutive chunks only differ where the scene
  differs (target jump at a re-plan: ~14 → ~5 mm). `--noise-seed -1` = old behaviour (new noise each chunk).
- `--blend 0.25`: after a re-plan the target **fades** from the old chunk to the new one over 0.25 s instead of
  jumping. `--blend 0` = old behaviour.

Replaying 3 held-out episodes through the control loop: the largest target jump in one 10 ms control step went
from 59 mm to 5.5 mm, and the 99th-percentile target acceleration from 197 to 15 m/s².

**Setup**
1. T1: robot launch as for recording (§6), cameras running.
2. **Do not run `omega_twist_teleop`.** It also publishes twist commands; the script refuses to start while
   another publisher exists. `episode_manager` is not needed either (the script has its own home key).
3. Scene as in the training data: same camera positions, lighting, peg, hole block; robot at home (`h`).
4. **E-stop in reach.**

**Step 1: dry run (robot does NOT move)**
```bash
training/run_policy.sh ~/vla_data/runs/peg_v2 --dry-run
```
Press `SPACE`. The model runs on the live cameras and publishes its targets but no twist is sent.
- In RViz add `/policy/target_pose` (Pose) and `/policy/chunk` (Path, the 2.5 s plan).
- The plan should point from the gripper towards the peg / hole. Move the peg or the block by hand: the plan
  should follow it.
- The status line every second shows `inference ... ms` (should be ~300–400) and `target ... mm away`.
- Plan points somewhere random or jumps around → do not do the real run; go back to 16.1 / more data.

**Step 2: real run**
```bash
# first runs: slow (defaults 0.05 m/s, 0.3 rad/s, 90 s)
training/run_policy.sh ~/vla_data/runs/peg_v2
# after a few good runs: faster, closer to the teleop speed (teleop: 0.15 m/s, 0.5 rad/s)
training/run_policy.sh ~/vla_data/runs/peg_v2 --max-lin-vel 0.10 --max-ang-vel 0.4 --max-time 150
```
The script starts **paused**. `SPACE` starts; watch the robot with a hand on the e-stop.

| Key | Action |
|---|---|
| `SPACE` | start / pause (pause = zero twist, arm holds its pose) |
| `h` | pause + robot to home (same home as the episode manager) |
| `x` | stop homing |
| `r` | re-plan now |
| `q` | quit (zero twist sent) |

Safety built in: starts paused; pauses itself on stale camera / joint data (> 0.3 s), a target more than
`--abort-dist` (0.15 m) away, after `--max-time` seconds, or when `twist_controller` is not active at start.
Targets are clipped to the training workspace box (`meta/stats.json` action min/max + 3 cm, never below the
lowest training z) and to 5 cm from the current pose (`--max-target-dist`).

**Step 3: test protocol (the number you report)**

Do **10 trials** per model / setting, each one the same way:
1. `h` → robot home, wait for `home: done`. Put the peg (and block) in a position **from the training range**;
   use the same set of positions for every model you compare. Note which position.
2. `SPACE` → start. Read the time from the status line (`run 42.3s | ...`).
3. Stop with `SPACE` when the peg is inserted (**success**), or when it is clearly stuck, keeps retrying
   without progress, collides, or hits `--max-time` (**fail**). Note the time and what went wrong.
4. `h` → home, next trial.

Write the results in a table:

| Trial | Model | Peg / hole position | Result | Time [s] | Notes |
|---|---|---|---|---|---|
| 1 | peg_v2 | pos 1 (left) | success | 48 | small correction above hole |
| 2 | peg_v2 | pos 2 (centre) | fail | 90 | missed grasp, gripper closed early |
| ... | | | | | |

Report: **success rate** (e.g. 7 / 10), **mean time of the successful trials**, and the most common failure.
Compare with the teleop time for the same task (episode length from the dataset) and with the previous model.

**What to try when it fails**

| Symptom | Try |
|---|---|
| right path but very slow | `--max-lin-vel 0.10 --max-ang-vel 0.4` (up to teleop 0.15 / 0.5) |
| reaches `--max-time` while still making progress | `--max-time 150` |
| oscillates / wobbles | check the start line says `noise fixed` and `blend 0.25 s`; try `--blend 0.4` |
| hesitates above the hole | `r` to re-plan; more demonstrations of the insertion at that position |
| pauses with "target ... away" | model unsure about the scene: check camera positions / lighting vs training |
| fails only at some positions | record more episodes at those positions, retrain |
| an older checkpoint behaves better | `--checkpoint 020000` |

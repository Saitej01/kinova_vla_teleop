#!/usr/bin/env python3
"""Run a trained SmolVLA policy on the Gen3 Lite (closed loop, twist control like the teleop).

Start with training/run_policy.sh (sources ROS, uses the lerobot conda env):

    training/run_policy.sh ~/vla_data/runs/peg_v1 --dry-run     # 1. model runs, robot does NOT move
    training/run_policy.sh ~/vla_data/runs/peg_v1               # 2. real run (slow speed limits)

Needs: the robot launch (twist_teleop.launch.py: driver, cameras, twist_controller active).
The Omega teleop node (omega_twist_teleop) must NOT run: it also publishes on /twist_controller/commands.

Keys (this terminal):  SPACE = start / pause    h = robot to home (pauses first)    x = stop homing
                       r = re-plan now          q = quit (robot stops)

How it works
  inference thread : latest wrist + global image + state (6 joints, gripper, ee pose from FK) + task
                     -> SmolVLA -> chunk of 50 actions (target ee pose + gripper [rad]) at the dataset fps.
                     A new chunk is predicted after --exec-steps actions (default 10 = 0.5 s at 20 fps).
                     Every chunk starts from the same flow-matching noise (--noise-seed), so consecutive
                     chunks agree; after a re-plan the target fades from the old to the new chunk (--blend).
  control (100 Hz) : target = chunk interpolated at (now - time of the observation) -> the inference
                     latency is skipped automatically. Same P-controller + acceleration limits as the
                     teleop (kp_lin 3, kp_rot 2), but lower speed limits (--max-lin-vel, --max-ang-vel).
  gripper          : GripperCommand goal when the predicted gripper target changes by > 0.04 rad.

Safety
  - starts paused; SPACE to start. Pauses itself on: stale camera / joint data (> 0.3 s), a predicted
    target more than --abort-dist away from the robot, --max-time reached, missing twist_controller.
  - target clipped to the workspace box of the training actions (meta/stats.json) + --box-margin,
    never below the lowest training z; and at most --max-target-dist from the current pose.
  - pause = zero twist (the arm holds its pose). Keep the e-stop in reach.

Topics for RViz / recording:  /policy/target_pose (PoseStamped), /policy/chunk (Path), /policy/enabled (Bool)
"""
import argparse
import json
import math
import select
import sys
import termios
import threading
import time
import tty
from pathlib import Path

import numpy as np
import torch                                    # before rclpy (library load order)
import cv2
import rclpy
from control_msgs.action import GripperCommand
from controller_manager_msgs.srv import ListControllers
from geometry_msgs.msg import PoseStamped, Twist
from nav_msgs.msg import Path as PathMsg
from rclpy.action import ActionClient
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, qos_profile_sensor_data
from scipy.spatial.transform import Rotation, Slerp
from sensor_msgs.msg import CompressedImage, JointState
from std_msgs.msg import Bool, String

JOINTS = ['joint_1', 'joint_2', 'joint_3', 'joint_4', 'joint_5', 'joint_6']
GRIPPER_JOINT = 'right_finger_bottom_joint'
CAMERAS = {'wrist': '/wrist_cam/image_raw/compressed',          # same as tools/bag_to_lerobot.py
           'global': '/global/cam/color/image_raw/compressed'}
TWIST_TOPIC = '/twist_controller/commands'
GRIPPER_ACTION = '/gen3_lite_2f_gripper_controller/gripper_cmd'
URDF_FALLBACK = Path.home() / ('kinova_vla_teleop/install/kortex_description/share/kortex_description/'
                               'robots/gen3_lite.urdf')
STALE_S = 0.3


def clamp_norm(v, max_norm):
    n = np.linalg.norm(v)
    return v * (max_norm / n) if n > max_norm else v


def make_pose(stamp, p, q, frame='base_link'):
    m = PoseStamped()
    m.header.stamp, m.header.frame_id = stamp, frame
    m.pose.position.x, m.pose.position.y, m.pose.position.z = map(float, p)
    m.pose.orientation.x, m.pose.orientation.y, m.pose.orientation.z, m.pose.orientation.w = map(float, q)
    return m


# ---------------------------------------------------------------------------------------- policy
class Policy:
    """Loads a checkpoint exactly like training/eval_offline.py and predicts action chunks."""

    def __init__(self, run, checkpoint, task, noise_seed=0):
        from lerobot.configs.policies import PreTrainedConfig
        from lerobot.policies.factory import get_policy_class, make_pre_post_processors
        from lerobot.processor.rename_processor import rename_batch_keys
        self.rename_batch_keys = rename_batch_keys

        run = Path(run).expanduser().resolve()
        self.ckpt = run if (run / 'config.json').exists() else run / 'checkpoints' / checkpoint / 'pretrained_model'
        tcfg = json.load(open(self.ckpt / 'train_config.json'))
        self.rename_map = tcfg.get('rename_map') or {}
        self.dataset_root = Path(tcfg['dataset']['root']).expanduser()
        info = json.load(open(self.dataset_root / 'meta' / 'info.json'))
        self.fps = info['fps']
        self.stats = json.load(open(self.dataset_root / 'meta' / 'stats.json'))
        if task is None:
            import pandas as pd
            task = str(pd.read_parquet(self.dataset_root / 'meta' / 'tasks.parquet').index[0])
        self.task = task

        cfg = PreTrainedConfig.from_pretrained(self.ckpt)
        self.device = cfg.device
        self.policy = get_policy_class(cfg.type).from_pretrained(self.ckpt)
        self.policy.to(self.device).eval()
        self.pre, self.post = make_pre_post_processors(self.policy.config, pretrained_path=self.ckpt)
        self.policy.reset()
        # Fixed start noise for flow matching: every prediction starts from the same noise, so consecutive
        # chunks only differ where the images / state differ (random noise: ~14 mm target jump per
        # re-plan, fixed: ~5 mm, measured on peg_v2 held-out episodes). noise_seed < 0 = new noise each time.
        self.noise = None
        if noise_seed >= 0:
            c = self.policy.config
            g = torch.Generator().manual_seed(noise_seed)
            self.noise = torch.randn((1, c.chunk_size, c.max_action_dim), generator=g).to(self.device)

    def predict(self, images, state):
        """images: {'wrist': HxWx3 uint8 RGB, 'global': ...}, state: (14,) -> chunk (N, 8) float64."""
        batch = {f'observation.images.{c}': torch.from_numpy(im).permute(2, 0, 1).float().div(255.0)[None]
                 for c, im in images.items()}
        batch['observation.state'] = torch.from_numpy(state.astype(np.float32))[None]
        batch['task'] = [self.task]
        batch = self.pre(self.rename_batch_keys(batch, self.rename_map))
        with torch.no_grad():
            chunk = self.policy.predict_action_chunk(batch, noise=self.noise)
        chunk = self.post(chunk)
        chunk = chunk[0] if chunk.ndim == 3 else chunk
        return chunk.float().cpu().numpy().astype(np.float64)


class FK:
    """base_link -> tool_frame, same as the converter (tools/bag_to_lerobot.py EeFK)."""

    def __init__(self, urdf_xml):
        import pinocchio as pin
        self.pin = pin
        self.model = pin.buildModelFromXML(urdf_xml)
        self.data = self.model.createData()
        self.base, self.tool = self.model.getFrameId('base_link'), self.model.getFrameId('tool_frame')
        if self.base >= self.model.nframes or self.tool >= self.model.nframes:
            raise ValueError('base_link / tool_frame not in the robot description')
        self.idx_q = [self.model.joints[self.model.getJointId(j)].idx_q for j in JOINTS]

    def __call__(self, joints6):
        q = self.pin.neutral(self.model)
        q[self.idx_q] = joints6
        self.pin.framesForwardKinematics(self.model, self.data, q)
        T = self.data.oMf[self.base].inverse() * self.data.oMf[self.tool]
        return np.array(T.translation), Rotation.from_matrix(T.rotation)


def chunk_target(ch, now, fps):
    """Target (position, Rotation, gripper) of a chunk at time `now` (chunk clock starts at ch['t_obs'])."""
    t = float(np.clip(now - ch['t_obs'], 0.0, ch['times'][-1]))
    i = min(int(t * fps), len(ch['times']) - 2)
    a = (t - ch['times'][i]) * fps
    p = (1 - a) * ch['pos'][i] + a * ch['pos'][i + 1]
    g = (1 - a) * ch['grip'][i] + a * ch['grip'][i + 1]
    return p, ch['slerp']([t])[0], g


def blend_targets(old, new, w):
    """w = 0 -> old target, w = 1 -> new target (position / gripper linear, rotation slerp)."""
    (p0, R0, g0), (p1, R1, g1) = old, new
    R = Slerp([0.0, 1.0], Rotation.concatenate([R0, R1]))([w])[0]
    return (1 - w) * p0 + w * p1, R, (1 - w) * g0 + w * g1


# ------------------------------------------------------------------------------------------ node
class PolicyRunner(Node):
    def __init__(self, a, pol):
        super().__init__('policy_runner')
        self.a, self.pol = a, pol
        self.dt = 0.01
        self.lock = threading.Lock()

        # workspace box from the training actions
        amin, amax = np.array(pol.stats['action']['min'][:3]), np.array(pol.stats['action']['max'][:3])
        self.box_lo = amin - a.box_margin
        self.box_hi = amax + a.box_margin
        self.box_lo[2] = amin[2]                         # never lower than the lowest training target
        smean = np.array(pol.stats['observation.state']['mean'])
        self.q_ref = smean[10:14] / np.linalg.norm(smean[10:14])   # quaternion hemisphere of the dataset

        # inputs
        self.js = None                                   # (pos7, time)
        self.img = {}                                    # name -> (jpeg bytes, time)
        self.fk = None
        self.create_subscription(JointState, '/joint_states', self.js_cb, qos_profile_sensor_data)
        for c, topic in CAMERAS.items():
            self.create_subscription(CompressedImage, topic, lambda m, c=c: self.img_cb(c, m),
                                     qos_profile_sensor_data)
        latched = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self.create_subscription(String, '/robot_description', self.urdf_cb, latched)

        # outputs
        self.twist_pub = self.create_publisher(Twist, TWIST_TOPIC, 10)
        self.target_pub = self.create_publisher(PoseStamped, '/policy/target_pose', 10)
        self.chunk_pub = self.create_publisher(PathMsg, '/policy/chunk', 10)
        self.enabled_pub = self.create_publisher(Bool, '/policy/enabled', 10)
        self.grip_ac = ActionClient(self, GripperCommand, GRIPPER_ACTION)
        self.list_cli = self.create_client(ListControllers, '/controller_manager/list_controllers')

        from omega_teleop.go_home import HomeSequence  # same home pose / switching as episode_manager
        self.home = HomeSequence(self, log=self.say)

        # state
        self.enabled = False
        self.run_t0 = None
        self.chunk = None            # (times relative to t_obs [s], positions (N,3), Slerp, grip (N,)) + t_obs
        self.replan = threading.Event()
        self.last_twist = np.zeros(6)
        self.grip_sent, self.grip_sent_t = None, 0.0
        self.infer_ms = float('nan')
        self.target = None           # (p, Rotation, grip) currently commanded
        self.create_timer(self.dt, self.control)
        self.create_timer(1.0, self.status)

    # ------------------------------------------------------------------ helpers
    def say(self, s):
        print(f'\r{s}', flush=True)

    def js_cb(self, m):
        idx = {n: i for i, n in enumerate(m.name)}
        if all(j in idx for j in JOINTS + [GRIPPER_JOINT]):
            self.js = (np.array([m.position[idx[j]] for j in JOINTS + [GRIPPER_JOINT]]), time.monotonic())

    def img_cb(self, name, m):
        self.img[name] = (bytes(m.data), time.monotonic())

    def urdf_cb(self, m):
        if self.fk is None:
            self.fk = FK(m.data)
            self.say('robot description received (FK ready)')

    def robot_pose(self):
        js = self.js
        if js is None or self.fk is None:
            return None, None
        return self.fk(js[0][:6])

    def stale(self):
        now = time.monotonic()
        if self.js is None or now - self.js[1] > STALE_S:
            return 'joint states'
        for c in CAMERAS:
            if c not in self.img or now - self.img[c][1] > STALE_S:
                return f'{c} camera'
        return None

    def observation(self):
        """Model input from the latest data, built like the converter does it."""
        pos7, _ = self.js
        p, R = self.fk(pos7[:6])
        q = R.as_quat()
        if np.dot(q, self.q_ref) < 0:                    # same quaternion sign convention as the dataset
            q = -q
        state = np.concatenate([pos7, p, q])
        images = {}
        for c in CAMERAS:
            im = cv2.imdecode(np.frombuffer(self.img[c][0], np.uint8), cv2.IMREAD_COLOR)
            images[c] = cv2.cvtColor(im, cv2.COLOR_BGR2RGB)
        return images, state

    def set_enabled(self, on, why=''):
        if on == self.enabled:
            return
        self.enabled = on
        if on:
            self.run_t0 = time.monotonic()
            self.chunk = None
            self.last_twist[:] = 0.0
            self.replan.set()
            self.say('=== RUNNING' + (' (dry run: robot does not move)' if self.a.dry_run else '')
                     + ' - SPACE to pause')
        else:
            self.twist_pub.publish(Twist())
            self.last_twist[:] = 0.0
            self.say(f'=== PAUSED{": " + why if why else ""}')
        self.enabled_pub.publish(Bool(data=on))

    def can_start(self):
        if self.fk is None:
            return 'no /robot_description yet'
        s = self.stale()
        if s:
            return f'no fresh {s} data'
        if self.home.busy:
            return 'robot is homing'
        if not self.a.dry_run:
            if self.count_publishers(TWIST_TOPIC) > 1:
                return (f'another node publishes on {TWIST_TOPIC} (stop omega_twist_teleop first): '
                        f'{self.count_publishers(TWIST_TOPIC)} publishers')
            ctrl = self.controller_state('twist_controller')
            if ctrl != 'active':
                return f'twist_controller is {ctrl} (press h to home, it switches back, or check the launch)'
        return None

    def controller_state(self, name):
        if not self.list_cli.wait_for_service(timeout_sec=1.0):
            return 'unknown (no controller_manager)'
        fut = self.list_cli.call_async(ListControllers.Request())
        t = time.monotonic()
        while not fut.done() and time.monotonic() - t < 2.0:
            time.sleep(0.01)
        if not fut.done():
            return 'unknown (no answer)'
        return {c.name: c.state for c in fut.result().controller}.get(name, 'missing')

    # ------------------------------------------------------------------ inference thread
    def set_chunk(self, chunk, t_obs, p_now):
        # sanity: how far is the first predicted target from the robot?
        d0 = float(np.linalg.norm(chunk[0, :3] - p_now))
        if d0 > self.a.abort_dist:
            self.set_enabled(False, f'first predicted target {d0 * 1000:.0f} mm away (> --abort-dist)')
            return
        quats = chunk[:, 3:7] / np.linalg.norm(chunk[:, 3:7], axis=1, keepdims=True)
        times = np.arange(len(chunk)) / self.pol.fps
        new = {'t_obs': t_obs, 'times': times, 'pos': chunk[:, :3],
               'slerp': Slerp(times, Rotation.from_quat(quats)), 'grip': chunk[:, 7],
               't_switch': time.monotonic(), 'prev': None}
        with self.lock:
            old = self.chunk
            if old is not None and self.a.blend > 0:
                # fade from the old chunk to the new one over --blend seconds (no target step at re-plan);
                # if the old chunk is itself still fading in, target_of() follows that fade as the start
                new['prev'] = old
            self.chunk = new
        path = PathMsg()
        path.header.stamp, path.header.frame_id = self.get_clock().now().to_msg(), 'base_link'
        path.poses = [make_pose(path.header.stamp, c[:3], q) for c, q in zip(chunk, quats)]
        self.chunk_pub.publish(path)

    def inference_loop(self, stop):
        while not stop.is_set():
            if not self.enabled:
                time.sleep(0.02)
                continue
            with self.lock:
                ch = self.chunk
            if ch is not None and not self.replan.is_set():
                elapsed_steps = (time.monotonic() - ch['t_obs']) * self.pol.fps
                lat_steps = (self.infer_ms / 1000 * self.pol.fps) if not math.isnan(self.infer_ms) else 0
                if elapsed_steps < self.a.exec_steps - lat_steps:     # start the next one in time
                    time.sleep(0.005)
                    continue
            self.replan.clear()
            if self.stale():
                continue                                  # control loop pauses with the reason
            t_obs = time.monotonic()
            images, state = self.observation()
            t0 = time.perf_counter()
            try:
                chunk = self.pol.predict(images, state)
            except Exception as e:                        # never leave the arm moving on an error
                self.set_enabled(False, f'inference error: {e}')
                continue
            self.infer_ms = (time.perf_counter() - t0) * 1000
            if self.enabled:
                self.set_chunk(chunk, t_obs, state[7:10])

    # ------------------------------------------------------------------ control loop (100 Hz)
    def current_target(self):
        with self.lock:
            ch = self.chunk
        if ch is None:
            return None
        return self.target_of(ch, time.monotonic())

    def target_of(self, ch, now):
        """Target of a chunk, faded in from the previous chunk during the first --blend seconds."""
        tg = chunk_target(ch, now, self.pol.fps)
        if ch['prev'] is None or self.a.blend <= 0:
            return tg
        w = (now - ch['t_switch']) / self.a.blend
        if w >= 1.0:
            ch['prev'] = None                             # blend finished, drop the old chunk
            return tg
        w = 0.5 - 0.5 * math.cos(math.pi * max(w, 0.0))   # smooth start and end of the fade
        return blend_targets(self.target_of(ch['prev'], now), tg, w)

    def control(self):
        if self.home.busy:
            return                                        # homing owns the robot
        if not self.enabled:
            return
        why = self.stale()
        if why:
            self.set_enabled(False, f'{why} stale (> {STALE_S} s)')
            return
        if time.monotonic() - self.run_t0 > self.a.max_time:
            self.set_enabled(False, f'--max-time {self.a.max_time:.0f} s reached')
            return
        p, R = self.robot_pose()
        tg = self.current_target()
        if p is None or tg is None:                       # waiting for the first chunk: hold still
            if not self.a.dry_run:
                self.twist_pub.publish(Twist())
            return
        tp, tR, g = tg

        # safety: workspace box + max distance from the current pose
        tp = np.clip(tp, self.box_lo, self.box_hi)
        dist = np.linalg.norm(tp - p)
        if dist > self.a.abort_dist:
            self.set_enabled(False, f'target {dist * 1000:.0f} mm away (> --abort-dist)')
            return
        tp = p + clamp_norm(tp - p, self.a.max_target_dist)
        self.target = (tp, tR, g)
        self.target_pub.publish(make_pose(self.get_clock().now().to_msg(), tp, tR.as_quat()))
        if self.a.dry_run:
            return

        # same P-controller as omega_twist_teleop, lower speed limits
        v_lin = clamp_norm(self.a.kp_lin * (tp - p), self.a.max_lin_vel)
        v_ang = clamp_norm(self.a.kp_rot * (tR * R.inv()).as_rotvec(), self.a.max_ang_vel)
        v = np.concatenate([v_lin, v_ang])
        dv = v - self.last_twist
        dv[:3] = clamp_norm(dv[:3], self.a.max_lin_acc * self.dt)
        dv[3:] = clamp_norm(dv[3:], self.a.max_ang_acc * self.dt)
        self.last_twist = self.last_twist + dv
        Rt = R.as_matrix().T                              # base -> tool, angular in deg/s (Kortex)
        lin, ang = Rt @ self.last_twist[:3], np.degrees(Rt @ self.last_twist[3:])
        msg = Twist()
        msg.linear.x, msg.linear.y, msg.linear.z = map(float, lin)
        msg.angular.x, msg.angular.y, msg.angular.z = map(float, ang)
        self.twist_pub.publish(msg)

        # gripper
        g = float(np.clip(g, 0.0, 0.8))
        now = time.monotonic()
        if (self.grip_sent is None or abs(g - self.grip_sent) > 0.04) and now - self.grip_sent_t > 0.1 \
                and self.grip_ac.server_is_ready():
            goal = GripperCommand.Goal()
            goal.command.position, goal.command.max_effort = g, 50.0
            self.grip_ac.send_goal_async(goal)
            self.grip_sent, self.grip_sent_t = g, now

    def status(self):
        self.enabled_pub.publish(Bool(data=self.enabled))
        if not self.enabled or self.target is None:
            return
        p, _ = self.robot_pose()
        if p is None:
            return
        tp, _, g = self.target
        self.say(f'run {time.monotonic() - self.run_t0:5.1f}s | inference {self.infer_ms:4.0f} ms | '
                 f'target {np.linalg.norm(tp - p) * 1000:5.1f} mm away | ee [{p[0]:.3f} {p[1]:.3f} {p[2]:.3f}] | '
                 f'gripper {g:.2f} rad')

    def stop_robot(self):
        self.enabled = False
        self.twist_pub.publish(Twist())


# ------------------------------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('run', help='run folder (~/vla_data/runs/<name>) or a pretrained_model folder')
    ap.add_argument('--checkpoint', default='last')
    ap.add_argument('--task', default=None, help='instruction (default: the dataset task)')
    ap.add_argument('--dry-run', action='store_true', help='run the model, publish targets, do NOT move')
    ap.add_argument('--exec-steps', type=int, default=10, help='actions executed per chunk before re-planning')
    ap.add_argument('--max-lin-vel', type=float, default=0.05, help='[m/s] (teleop: 0.15)')
    ap.add_argument('--max-ang-vel', type=float, default=0.3, help='[rad/s] (teleop: 0.5)')
    ap.add_argument('--max-lin-acc', type=float, default=0.5, help='[m/s^2] (teleop: 0.5)')
    ap.add_argument('--max-ang-acc', type=float, default=2.0, help='[rad/s^2] (teleop: 2.0)')
    ap.add_argument('--kp-lin', type=float, default=3.0, help='(teleop: 3.0)')
    ap.add_argument('--kp-rot', type=float, default=2.0, help='(teleop: 2.0)')
    ap.add_argument('--max-target-dist', type=float, default=0.05,
                    help='[m] target clamped to this distance from the robot')
    ap.add_argument('--abort-dist', type=float, default=0.15, help='[m] pause if a target is further away')
    ap.add_argument('--box-margin', type=float, default=0.03,
                    help='[m] workspace = training action box + this margin (z never below training min)')
    ap.add_argument('--max-time', type=float, default=90.0, help='[s] pause after this long')
    ap.add_argument('--noise-seed', type=int, default=0,
                    help='fixed flow-matching start noise (same for every chunk); -1 = new random noise each time')
    ap.add_argument('--blend', type=float, default=0.25,
                    help='[s] fade from the old to the new chunk after a re-plan; 0 = switch at once')
    a = ap.parse_args()

    print('loading policy ...', flush=True)
    pol = Policy(a.run, a.checkpoint, a.task, a.noise_seed)
    print(f'checkpoint {pol.ckpt}\ntask       "{pol.task}"   fps {pol.fps}   device {pol.device}')
    print(f'noise      {"fixed (seed " + str(a.noise_seed) + ")" if a.noise_seed >= 0 else "random each chunk"}'
          f'   blend {a.blend:.2f} s   re-plan every {a.exec_steps} actions')

    rclpy.init()
    node = PolicyRunner(a, pol)
    ex = MultiThreadedExecutor(num_threads=4)
    ex.add_node(node)
    spin_thread = threading.Thread(target=ex.spin, daemon=True)
    spin_thread.start()

    # URDF fallback if no /robot_description arrives
    t = time.monotonic()
    while node.fk is None and time.monotonic() - t < 3.0:
        time.sleep(0.05)
    if node.fk is None:
        node.fk = FK(URDF_FALLBACK.read_text())
        node.say(f'no /robot_description: FK from {URDF_FALLBACK}')

    # warm-up: first inference is slow (CUDA init)
    t = time.monotonic()
    while node.stale() and time.monotonic() - t < 5.0:
        time.sleep(0.05)
    if node.stale():
        node.say(f'WARNING: no fresh {node.stale()} data yet - is the robot launch running?')
    else:
        images, state = node.observation()
        for _ in range(2):
            t0 = time.perf_counter()
            pol.predict(images, state)
            node.infer_ms = (time.perf_counter() - t0) * 1000
        node.say(f'model warm-up done: inference {node.infer_ms:.0f} ms')
    print(f'box   x {node.box_lo[0]:.3f}..{node.box_hi[0]:.3f}  y {node.box_lo[1]:.3f}..{node.box_hi[1]:.3f}  '
          f'z {node.box_lo[2]:.3f}..{node.box_hi[2]:.3f} m   speed <= {a.max_lin_vel} m/s, {a.max_ang_vel} rad/s')
    print('SPACE = start / pause   h = home   x = stop homing   r = re-plan   q = quit'
          + ('   [DRY RUN: robot does not move]' if a.dry_run else ''))

    stop = threading.Event()
    infer_thread = threading.Thread(target=node.inference_loop, args=(stop,), daemon=True)
    infer_thread.start()

    def shutdown():
        """Stop the arm first, then the threads, then ROS (in this order: no C++ thread left running)."""
        stop.set()
        node.stop_robot()
        infer_thread.join(timeout=5.0)
        node.stop_robot()
        time.sleep(0.1)
        ex.shutdown(timeout_sec=2.0)
        spin_thread.join(timeout=3.0)
        node.destroy_node()
        rclpy.try_shutdown()

    if not sys.stdin.isatty():
        # no keyboard (test with a replayed bag): only allowed as a dry run, starts by itself
        if not a.dry_run:
            node.say('no terminal keyboard: only --dry-run can run without keys')
        else:
            node.set_enabled(True)
            try:
                while rclpy.ok() and (node.enabled or time.monotonic() - node.run_t0 < 1.0):
                    time.sleep(0.1)
            except KeyboardInterrupt:
                pass
        shutdown()
        return

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        while rclpy.ok():
            if not select.select([sys.stdin], [], [], 0.05)[0]:
                continue
            ch = sys.stdin.read(1)
            if ch in ('q', '\x03'):
                break
            if ch == ' ':
                if node.enabled:
                    node.set_enabled(False, 'SPACE')
                else:
                    why = node.can_start()
                    node.say(f'cannot start: {why}') if why else node.set_enabled(True)
            elif ch == 'h':
                node.set_enabled(False, 'homing')
                node.home.start()
            elif ch == 'x':
                node.home.stop()
            elif ch == 'r':
                node.replan.set()
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        shutdown()
        print('\nstopped (zero twist sent)')


if __name__ == '__main__':
    main()

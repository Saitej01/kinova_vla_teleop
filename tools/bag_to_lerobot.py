#!/usr/bin/env python3
"""Convert teleop ROS 2 bags (mcap) into a LeRobot v3 dataset.

Run in the `lerobot` conda env (needs: pip install rosbags):

    conda activate lerobot
    python tools/bag_to_lerobot.py ~/vla_data/session_* \
        --out ~/lerobot_datasets/peg_in_hole --fps 20

    # later: add new sessions to the same dataset (sessions already in it are skipped)
    python tools/bag_to_lerobot.py ~/vla_data/session_* --out ~/lerobot_datasets/peg_in_hole --fps 20 --append

What it does per bag:
  1. Splits episodes using /episode/status (s ... e/f/d in episode_manager).
     Only 'success' episodes are kept (add --include-fail to keep failures).
     'discard' (key d) episodes are always skipped.
     Wrong key pressed? Put <session>/episode_labels.json, e.g. {"11": "fail"}, to correct labels.
  2. Builds a fixed-rate frame clock (--fps) over each episode.
  3. Drops frames where the clutch is off (/teleop/engaged == False): removes the idle
     start/end and the pauses while the Omega is repositioned.
  4. For each frame: nearest image of each camera (--cams), robot state interpolated to the
     frame time, latest action.
     Joints (/joint_states, ~20 Hz in twist mode) are linearly interpolated between the two
     messages around the frame time, so a 20 fps frame clock never repeats or skips a sample.
     The ee pose is computed from these joints by forward kinematics (pinocchio, using the
     /robot_description stored in the bag), not taken from TF (/tf is only ~12 Hz).
     --state-mode latest restores the old behaviour (latest sample, ee pose from TF).

Dataset columns:
  observation.images.wrist   video  480x640x3 (RGB)  wrist C270
  observation.images.global  video  480x640x3 (RGB)  RealSense D415 color
                             (--cams wrist  for old bags recorded without the global camera)
  observation.state          14     joint_1..6 [rad], gripper [rad], ee x y z [m], ee qx qy qz qw
  action                     8      see --action (default 'target': the pose the teleop
                                    controller was driving to) + gripper command [rad]
                                    0.0 (open) .. 0.8 (closed), same units as the gripper joint
  extra.*                    stored but NOT used by policies (ACT ignores them):
                                    joint_vel, joint_effort, cmd_twist, ee_vel, ee_next, target_pose,
                                    omega_pose, omega_gripper
"""
import argparse
import json
import shutil
from pathlib import Path

import cv2
import numpy as np
from rosbags.highlevel import AnyReader
from scipy.spatial.transform import Rotation

JOINTS = ['joint_1', 'joint_2', 'joint_3', 'joint_4', 'joint_5', 'joint_6']
GRIPPER_JOINT = 'right_finger_bottom_joint'
CAMERAS = {'wrist': '/wrist_cam/image_raw/compressed',          # name -> compressed image topic
           'global': '/global/cam/color/image_raw/compressed'}
SESSIONS_LOG = 'converted_sessions.txt'   # in --out: session folders already converted (for --append)
POSE_NAMES = ['x', 'y', 'z', 'qx', 'qy', 'qz', 'qw']
# /teleop/cmd_gripper is normalized 0..1; the hardware target for right_finger_bottom_joint is
# robot_grip_open + s * (robot_grip_closed - robot_grip_open)  (omega_twist_teleop params)
ROBOT_GRIP_OPEN, ROBOT_GRIP_CLOSED = 0.0, 0.8


# ------------------------------------------------------------------ bag reading
class Series:
    """Timestamped samples of one signal; lookup of the latest sample at time t."""

    def __init__(self):
        self.t, self.v = [], []

    def add(self, t, v):
        self.t.append(t)
        self.v.append(v)

    def finish(self):
        order = np.argsort(self.t, kind='stable')
        self.t = np.asarray(self.t)[order]
        self.v = [self.v[i] for i in order]
        return self

    def latest(self, t):
        """Last sample with time <= t (None if none yet)."""
        i = np.searchsorted(self.t, t, side='right') - 1
        return self.v[i] if i >= 0 else None

    def interp(self, t):
        """Linear interpolation at time t between the samples around it (values: arrays or
        dicts of arrays). Before the first / after the last sample: that sample."""
        i = int(np.searchsorted(self.t, t, side='right'))
        if i == 0:
            return self.v[0] if len(self.v) else None
        if i >= len(self.t):
            return self.v[-1]
        t0, t1, v0, v1 = self.t[i - 1], self.t[i], self.v[i - 1], self.v[i]
        a = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
        if isinstance(v0, dict):
            return {k: v0[k] + a * (v1[k] - v0[k]) for k in v0}
        return v0 + a * (v1 - v0)

    def nearest(self, t):
        """(index, |dt|) of the sample closest to t."""
        i = int(np.clip(np.searchsorted(self.t, t), 1, len(self.t) - 1))
        if abs(self.t[i - 1] - t) <= abs(self.t[i] - t):
            i -= 1
        return i, abs(self.t[i] - t)


def pose7(pose):
    p, q = pose.position, pose.orientation
    return np.array([p.x, p.y, p.z, q.x, q.y, q.z, q.w], dtype=np.float64)


class EeFK:
    """Forward kinematics base_frame -> tool_frame from the bag's URDF (same frames as
    /teleop/ee_pose; checked against it: 0.0 mm / 0.0 deg difference)."""

    def __init__(self, urdf, base='base_link', tool='tool_frame'):
        import pinocchio as pin
        self.pin = pin
        self.model = pin.buildModelFromXML(urdf)
        self.data = self.model.createData()
        self.base, self.tool = self.model.getFrameId(base), self.model.getFrameId(tool)
        if self.base >= self.model.nframes or self.tool >= self.model.nframes:
            raise ValueError(f'frames {base}/{tool} not in robot_description')
        self.idx_q = [self.model.joints[self.model.getJointId(j)].idx_q for j in JOINTS]

    def __call__(self, joints6):
        q = self.pin.neutral(self.model)
        q[self.idx_q] = joints6
        self.pin.framesForwardKinematics(self.model, self.data, q)
        T = self.data.oMf[self.base].inverse() * self.data.oMf[self.tool]
        x, y, z, w = Rotation.from_matrix(T.rotation).as_quat()
        return np.array([*T.translation, x, y, z, w], dtype=np.float64)

    def velocity(self, joints6, vel6):
        """Actual EE twist [vx vy vz wx wy wz] in base frame (m/s, rad/s) = J(q) * qdot."""
        pin = self.pin
        q, v = pin.neutral(self.model), np.zeros(self.model.nv)
        q[self.idx_q] = joints6
        v[[self.model.joints[self.model.getJointId(j)].idx_v for j in JOINTS]] = vel6
        pin.computeJointJacobians(self.model, self.data, q)
        pin.framesForwardKinematics(self.model, self.data, q)
        J = pin.getFrameJacobian(self.model, self.data, self.tool, pin.LOCAL_WORLD_ALIGNED)
        Rb = self.data.oMf[self.base].rotation.T          # world -> base_link (identity here)
        tw = J @ v
        return np.concatenate([Rb @ tw[:3], Rb @ tw[3:]])


def read_bag(path):
    """Read every topic the converter needs. Times = bag receive time [s]."""
    s = {k: Series() for k in ['js', 'ee', 'target', 'grip', 'engaged', 'twist',
                               'omega', 'omega_grip', 'status'] + ['img_' + c for c in CAMERAS]}
    topics = {'/joint_states': 'js', '/teleop/ee_pose': 'ee', '/teleop/target_pose': 'target',
              '/teleop/cmd_gripper': 'grip', '/teleop/engaged': 'engaged',
              '/teleop/cmd_twist': 'twist', '/omega/pose': 'omega',
              '/omega/gripper': 'omega_grip', '/episode/status': 'status',
              '/robot_description': 'urdf'}
    s['urdf'] = Series()
    topics.update({topic: 'img_' + c for c, topic in CAMERAS.items()})
    with AnyReader([Path(path)]) as reader:
        conns = [c for c in reader.connections if c.topic in topics]
        missing = set(topics) - {c.topic for c in conns}
        if missing:
            print(f'  warning: topics not in bag: {sorted(missing)}')
        last_ee_stamp = None
        for conn, t_ns, raw in reader.messages(connections=conns):
            key, t = topics[conn.topic], t_ns * 1e-9
            if key.startswith('img_'):             # keep JPEG bytes, decode only used frames
                s[key].add(t, bytes(reader.deserialize(raw, conn.msgtype).data))
                continue
            m = reader.deserialize(raw, conn.msgtype)
            if key == 'js':
                idx = {n: i for i, n in enumerate(m.name)}
                if not all(j in idx for j in JOINTS + [GRIPPER_JOINT]):
                    continue
                sel = lambda arr, names: np.array([arr[idx[n]] for n in names]) if len(arr) else np.zeros(len(names))
                s[key].add(t, {'pos': sel(m.position, JOINTS + [GRIPPER_JOINT]),
                               'vel': sel(m.velocity, JOINTS), 'eff': sel(m.effort, JOINTS)})
            elif key == 'ee':
                # teleop republishes the same TF sample at 100 Hz; keep only new robot states
                stamp = (m.header.stamp.sec, m.header.stamp.nanosec)
                if stamp != last_ee_stamp:
                    s[key].add(t, pose7(m.pose))
                    last_ee_stamp = stamp
            elif key in ('target', 'omega'):
                s[key].add(t, pose7(m.pose))
            elif key == 'twist':
                tw = m.twist
                s[key].add(t, np.array([tw.linear.x, tw.linear.y, tw.linear.z,
                                        tw.angular.x, tw.angular.y, tw.angular.z]))
            elif key in ('grip', 'omega_grip'):
                s[key].add(t, float(m.data))
            elif key == 'engaged':
                s[key].add(t, bool(m.data))
            elif key == 'status':
                s[key].add(t, json.loads(m.data))
            elif key == 'urdf':
                s[key].add(t, m.data)
    return {k: v.finish() for k, v in s.items()}


LABELS_FILE = 'episode_labels.json'   # in a session folder: corrections, e.g. {"11": "fail"}
LABELS = ('success', 'fail', 'discard')


def load_labels(bag):
    """Label corrections for a session: {episode number: 'success' | 'fail' | 'discard'}."""
    f = Path(bag).expanduser() / LABELS_FILE
    if not f.exists():
        return {}
    fixes = {int(k): v for k, v in json.loads(f.read_text()).items()}
    bad = {k: v for k, v in fixes.items() if v not in LABELS}
    if bad:
        raise SystemExit(f'{f}: unknown labels {bad} (use {LABELS})')
    return fixes


def find_episodes(status, fixes=None):
    """[(start, end, result, instruction)] from /episode/status state changes.
    fixes: {episode number: label} from episode_labels.json overrides the recorded result."""
    fixes = fixes or {}
    eps, cur = [], None
    for t, st in zip(status.t, status.v):
        if st['state'] == 'recording' and (cur is None or cur['ep'] != st['episode']):
            cur = {'ep': st['episode'], 'start': t, 'instr': st['instruction']}
        elif st['state'] in LABELS and cur and cur['ep'] == st['episode']:
            result = st['state']
            if cur['ep'] in fixes and fixes[cur['ep']] != result:
                print(f'  episode {cur["ep"]}: recorded "{result}" -> "{fixes[cur["ep"]]}" ({LABELS_FILE})')
                result = fixes[cur['ep']]
            eps.append((cur['start'], t, result, cur['instr'] or st['instruction']))
            cur = None
    if cur:
        print(f'  warning: episode {cur["ep"]} never ended (no e/f) -> skipped')
    return eps


# ------------------------------------------------------------------ helpers
def fix_quat_sign(q, prev):
    """q and -q are the same rotation; keep the sign continuous so actions don't jump."""
    if prev is not None and np.dot(q[3:], prev[3:]) < 0:
        q = q.copy()
        q[3:] *= -1
    return q


def features(shapes):
    """shapes: {camera name: (h, w)}"""
    f32 = lambda n, names: {'dtype': 'float32', 'shape': (n,), 'names': names}
    cams = {f'observation.images.{c}': {'dtype': 'video', 'shape': (h, w, 3),
                                        'names': ['height', 'width', 'channels']}
            for c, (h, w) in shapes.items()}
    return {
        **cams,
        'observation.state': f32(14, JOINTS + ['gripper'] + ['ee_' + n for n in POSE_NAMES]),
        'action': f32(8, ['ee_' + n for n in POSE_NAMES] + ['gripper_cmd_rad']),
        'extra.joint_vel': f32(6, JOINTS),
        'extra.joint_effort': f32(6, JOINTS),
        'extra.cmd_twist': f32(6, ['vx', 'vy', 'vz', 'wx', 'wy', 'wz']),
        'extra.ee_vel': f32(6, ['vx', 'vy', 'vz', 'wx', 'wy', 'wz']),
        'extra.ee_next': f32(7, POSE_NAMES),
        'extra.target_pose': f32(7, POSE_NAMES),
        'extra.omega_pose': f32(7, POSE_NAMES),
        'extra.omega_gripper': f32(1, ['omega_gripper']),
    }


# ------------------------------------------------------------------ conversion
def episode_frames(d, start, end, fps, keep_clutch, cams, fk=None):
    """Frame clock for one episode -> list of per-frame raw values (before action shift).
    fk given: joints interpolated to t, ee pose = fk(joints). fk None: latest samples (old)."""
    dt = 1.0 / fps
    frames = []
    for t in np.arange(start, end, dt):
        engaged = d['engaged'].latest(t)
        if not keep_clutch and not engaged:
            continue                                   # clutch off: robot idle -> drop
        if d['js'].latest(t) is None:
            continue                                   # no robot state yet
        if fk is not None:
            js = d['js'].interp(t)
            ee = fk(js['pos'][:len(JOINTS)])
            ee_vel = fk.velocity(js['pos'][:len(JOINTS)], js['vel'][:len(JOINTS)])
        else:
            js, ee = d['js'].latest(t), d['ee'].latest(t)
            ee_vel = np.zeros(6)
            if ee is None:
                continue
        img_idx = {}
        for c in cams:                                 # every camera needs an image close to t
            i, gap = d['img_' + c].nearest(t)
            if gap > dt / 2:
                break
            img_idx[c] = i
        if len(img_idx) < len(cams):
            continue
        frames.append({
            't': t, 'img_idx': img_idx, 'js': js, 'ee': ee, 'ee_vel': ee_vel,
            'target': d['target'].latest(t), 'grip': d['grip'].latest(t),
            'twist': d['twist'].latest(t), 'omega': d['omega'].latest(t),
            'omega_grip': d['omega_grip'].latest(t),
        })
    return frames


def build_rows(frames, action_mode):
    """Turn raw frames into dataset rows. Action uses the *next* frame where needed."""
    rows, prev_ee, prev_tg = [], None, None
    for k, f in enumerate(frames):
        nxt = frames[min(k + 1, len(frames) - 1)]
        ee = fix_quat_sign(f['ee'], prev_ee)
        ee_next = fix_quat_sign(nxt['ee'], ee)
        tg = f['target'] if f['target'] is not None else ee
        tg = fix_quat_sign(tg, prev_tg if prev_tg is not None else ee)
        prev_ee, prev_tg = ee, tg
        s = f['grip'] if f['grip'] is not None else 0.0          # 0..1 normalized command
        grip = ROBOT_GRIP_OPEN + s * (ROBOT_GRIP_CLOSED - ROBOT_GRIP_OPEN)  # -> joint target [rad]

        if action_mode == 'target':        # pose the teleop controller was driving to
            act_pose = tg
        else:                              # 'ee_next': where the robot actually was next frame
            act_pose = ee_next

        omega = f['omega'] if f['omega'] is not None else np.zeros(7)
        rows.append({
            'img_idx': f['img_idx'],
            'observation.state': np.concatenate([f['js']['pos'], ee]).astype(np.float32),
            'action': np.concatenate([act_pose, [grip]]).astype(np.float32),
            'extra.joint_vel': f['js']['vel'].astype(np.float32),
            'extra.joint_effort': f['js']['eff'].astype(np.float32),
            'extra.cmd_twist': (f['twist'] if f['twist'] is not None else np.zeros(6)).astype(np.float32),
            'extra.ee_vel': f['ee_vel'].astype(np.float32),
            'extra.ee_next': ee_next.astype(np.float32),
            'extra.target_pose': tg.astype(np.float32),
            'extra.omega_pose': omega.astype(np.float32),
            'extra.omega_gripper': np.array([f['omega_grip'] or 0.0], dtype=np.float32),
        })
    return rows


def decode(jpeg):
    return cv2.cvtColor(cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR), cv2.COLOR_BGR2RGB)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('bags', nargs='+', help='bag folders (each contains metadata.yaml)')
    ap.add_argument('--out', required=True, help='dataset folder to create')
    ap.add_argument('--repo-id', default='local/peg_in_hole')
    ap.add_argument('--fps', type=int, default=20)
    ap.add_argument('--cams', default='wrist,global',
                    help=f'comma list of cameras to include, from {list(CAMERAS)}')
    ap.add_argument('--action', choices=['target', 'ee_next'], default='target')
    ap.add_argument('--task', default=None, help='override the instruction text')
    ap.add_argument('--include-fail', action='store_true', help='also keep failed episodes')
    ap.add_argument('--keep-clutch', action='store_true', help='keep frames with clutch off')
    ap.add_argument('--state-mode', choices=['interp', 'latest'], default='interp',
                    help="interp: joints interpolated to the frame time + ee pose by FK (default); "
                         "latest: old behaviour (latest joint sample, ee pose from TF)")
    ap.add_argument('--min-frames', type=int, default=20, help='skip shorter episodes')
    ap.add_argument('--overwrite', action='store_true', help='delete --out if it exists')
    ap.add_argument('--append', action='store_true',
                    help='add the episodes to an existing --out dataset (sessions already in it are skipped)')
    ap.add_argument('--dry-run', action='store_true', help='only report, write nothing')
    args = ap.parse_args()
    if args.append and args.overwrite:
        raise SystemExit('use either --append or --overwrite, not both')

    out = Path(args.out).expanduser()
    log_file = out / SESSIONS_LOG
    appending = args.append and out.exists()
    if out.exists() and not args.dry_run and not args.append:
        if not args.overwrite:
            raise SystemExit(f'{out} exists. Use a new --out, --append to add to it, or --overwrite.')
        shutil.rmtree(out)

    done_sessions = set()
    if appending:
        info = json.loads((out / 'meta' / 'info.json').read_text())
        old_cams = sorted(k.split('.')[-1] for k, f in info['features'].items() if f['dtype'] == 'video')
        if info['fps'] != args.fps:
            raise SystemExit(f'--append: dataset is {info["fps"]} fps, this run --fps {args.fps}')
        new_cams = sorted(c.strip() for c in args.cams.split(',') if c.strip())
        if old_cams != new_cams:
            raise SystemExit(f'--append: dataset cameras {old_cams}, this run --cams {new_cams}')
        if log_file.exists():
            done_sessions = set(log_file.read_text().split())
        else:
            print(f'warning: {log_file} not found (dataset made before --append existed): cannot tell '
                  f'which sessions are already in it - make sure you only pass NEW sessions')
        print(f'appending to {out}: {info["total_episodes"]} episodes, {info["total_frames"]} frames '
              f'already in it')

    cams = [c.strip() for c in args.cams.split(',') if c.strip()]
    unknown = set(cams) - set(CAMERAS)
    if unknown or not cams:
        raise SystemExit(f'--cams: unknown {sorted(unknown)}; choose from {list(CAMERAS)}')

    ds, total, new_sessions = None, 0, []
    for bag in args.bags:
        print(f'\n== {bag}')
        session = Path(bag).expanduser().resolve().name
        if session in done_sessions:
            print(f'  already in {out.name} ({SESSIONS_LOG}) -> skipped')
            continue
        d = read_bag(bag)
        new_sessions.append(session)
        no_imgs = [c for c in cams if len(d['img_' + c].t) < 2]
        if no_imgs:
            print(f'  no {no_imgs} images -> skipped (use --cams to choose cameras)')
            continue
        fk = None
        if args.state_mode == 'interp':
            if not len(d['urdf'].v):
                raise SystemExit('  no /robot_description in this bag: use --state-mode latest')
            fk = EeFK(d['urdf'].v[0])
        t0 = d['img_' + cams[0]].t[0]
        for start, end, result, instr in find_episodes(d['status'], load_labels(bag)):
            task = args.task or instr or 'peg in hole'
            tag = f'  episode {start - t0:7.1f}-{end - t0:7.1f} s [{result}]'
            if result == 'discard':
                print(f'{tag} skipped (discarded with d)')
                continue
            if result != 'success' and not args.include_fail:
                print(f'{tag} skipped (not success)')
                continue
            frames = episode_frames(d, start, end, args.fps, args.keep_clutch, cams, fk)
            n_all = int((end - start) * args.fps)
            if len(frames) < args.min_frames:
                print(f'{tag} skipped: only {len(frames)} frames')
                continue
            rows = build_rows(frames, args.action)
            print(f'{tag} -> {len(rows)} frames ({len(rows) / args.fps:.1f} s) '
                  f'| dropped {n_all - len(rows)} clutch/idle frames | task "{task}"')
            if args.dry_run:
                continue
            if ds is None:
                from lerobot.datasets.lerobot_dataset import LeRobotDataset
                if appending:
                    ds = LeRobotDataset.resume(repo_id=args.repo_id, root=out)
                else:
                    shapes = {c: decode(d['img_' + c].v[0]).shape[:2] for c in cams}
                    ds = LeRobotDataset.create(repo_id=args.repo_id, fps=args.fps, root=out,
                                               features=features(shapes), robot_type='kinova_gen3_lite',
                                               use_videos=True)
            for r in rows:
                frame = {k: v for k, v in r.items() if k != 'img_idx'}
                for c, i in r['img_idx'].items():
                    frame[f'observation.images.{c}'] = decode(d['img_' + c].v[i])
                frame['task'] = task
                ds.add_frame(frame)
            ds.save_episode()
            total += 1

    if ds is not None:
        ds.finalize()
        # remember which sessions are in the dataset, so a later --append does not add them twice
        with open(log_file, 'a') as f:
            f.writelines(s + '\n' for s in new_sessions)
        print(f'\nDone: {total} new episodes; dataset now {ds.meta.total_episodes} episodes, '
              f'{ds.meta.total_frames} frames -> {out}')
    elif not args.dry_run:
        print('\nNo episodes written.')


if __name__ == '__main__':
    main()

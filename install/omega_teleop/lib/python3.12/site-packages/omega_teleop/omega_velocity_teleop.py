#!/usr/bin/env python3
"""Omega.7 -> Gen3 Lite 6-DoF teleop using DLS joint-velocity control.

/omega/pose -> anchored, scaled, smoothed target pose
-> (pose error + feed-forward) -> task velocity -> damped least squares
-> joint velocities -> /joint_group_velocity_controller/commands

No MoveIt IK and no trajectory messages. Kinematics come from /robot_description.
Double-click is replaced by the same Trigger service as before:
/omega_teleop/toggle_clutch (use keyboard_clutch.py, SPACE).
"""
import time
import xml.etree.ElementTree as ET

import numpy as np
import rclpy
from control_msgs.action import GripperCommand
from geometry_msgs.msg import PoseStamped
from rclpy.action import ActionClient
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from scipy.spatial.transform import Rotation
from sensor_msgs.msg import JointState
from std_msgs.msg import Bool, Float64, Float64MultiArray, String
from std_srvs.srv import Trigger


# ---------------------------------------------------------------- kinematics
def _rpy_to_R(r, p, y):
    return Rotation.from_euler('xyz', [r, p, y]).as_matrix()


class Chain:
    """Serial chain base_link -> ee_frame read from a URDF string."""

    def __init__(self, urdf_xml, base, ee, joint_names):
        root = ET.fromstring(urdf_xml)
        by_child = {}
        for j in root.findall('joint'):
            by_child[j.find('child').get('link')] = j
        seq = []
        link = ee
        while link != base:
            if link not in by_child:
                raise ValueError(f'No URDF path from {base} to {ee} (stuck at {link})')
            j = by_child[link]
            seq.append(j)
            link = j.find('parent').get('link')
        seq.reverse()

        self.items = []     # (T_origin, axis, joint_index or None)
        self.lo = np.full(len(joint_names), -np.inf)
        self.hi = np.full(len(joint_names), np.inf)
        found = set()
        for j in seq:
            name = j.get('name')
            o = j.find('origin')
            xyz = [float(v) for v in (o.get('xyz', '0 0 0').split() if o is not None else '0 0 0'.split())]
            rpy = [float(v) for v in (o.get('rpy', '0 0 0').split() if o is not None else '0 0 0'.split())]
            T = np.eye(4)
            T[:3, :3] = _rpy_to_R(*rpy)
            T[:3, 3] = xyz
            idx = None
            axis = np.array([0.0, 0.0, 1.0])
            if j.get('type') in ('revolute', 'continuous') and name in joint_names:
                idx = joint_names.index(name)
                a = j.find('axis')
                if a is not None:
                    axis = np.array([float(v) for v in a.get('xyz').split()])
                axis = axis / np.linalg.norm(axis)
                lim = j.find('limit')
                if j.get('type') == 'revolute' and lim is not None:
                    self.lo[idx] = float(lim.get('lower', -np.inf))
                    self.hi[idx] = float(lim.get('upper', np.inf))
                found.add(name)
            self.items.append((T, axis, idx))
        missing = [n for n in joint_names if n not in found]
        if missing:
            raise ValueError(f'Joints not in chain {base}->{ee}: {missing}')
        self.n = len(joint_names)

    def fk_jac(self, q):
        """Return position p, rotation R (3x3), geometric Jacobian J (6xn) in base frame.
        J rows: linear (0:3), angular (3:6)."""
        T = np.eye(4)
        zs = [None] * self.n
        ps = [None] * self.n
        for T_o, axis, idx in self.items:
            T = T @ T_o
            if idx is not None:
                zs[idx] = T[:3, :3] @ axis
                ps[idx] = T[:3, 3].copy()
                c, s = np.cos(q[idx]), np.sin(q[idx])
                K = np.array([[0, -axis[2], axis[1]],
                              [axis[2], 0, -axis[0]],
                              [-axis[1], axis[0], 0]])
                Rj = np.eye(3) + s * K + (1 - c) * (K @ K)
                Tj = np.eye(4)
                Tj[:3, :3] = Rj
                T = T @ Tj
        p_e = T[:3, 3]
        J = np.zeros((6, self.n))
        for i in range(self.n):
            J[:3, i] = np.cross(zs[i], p_e - ps[i])
            J[3:, i] = zs[i]
        return p_e, T[:3, :3], J


def dls_solve(J, v, lam_max, sing_eps):
    """Damped least squares with SVD and adaptive damping. Returns qdot, smin."""
    U, s, Vt = np.linalg.svd(J)
    smin = s[-1]
    lam2 = 1e-6
    if smin < sing_eps:
        lam2 += (1.0 - (smin / sing_eps) ** 2) * lam_max ** 2
    f = s / (s ** 2 + lam2)
    qdot = Vt.T @ (f * (U.T @ v))
    return qdot, smin


# ---------------------------------------------------------------------- node
class OmegaVelocityTeleop(Node):
    def __init__(self):
        super().__init__('omega_teleop')   # same name: keeps /omega_teleop/toggle_clutch

        d = self.declare_parameter
        d('base_frame', 'base_link')
        d('ee_frame', 'tool_frame')
        d('joint_names', ['joint_1', 'joint_2', 'joint_3', 'joint_4', 'joint_5', 'joint_6'])
        d('joint_states_topic', '/joint_states')
        d('robot_description_topic', '/robot_description')
        d('urdf_file', '')                      # optional: read URDF from a file instead
        d('velocity_topic', '/joint_group_velocity_controller/commands')
        d('rate_hz', 100.0)
        d('start_engaged', False)
        # --- mapping ---
        d('position_scale', 1.0)
        d('axis_map', [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0])
        d('use_orientation', True)
        d('rotation_scale', 1.0)
        d('rotation_frame', 'base')
        d('rotation_transpose', False)
        # --- target shaping (time based, independent of rate) ---
        d('ema_tau', 0.08)                      # [s] low-pass time constant on Omega motion
        d('max_offset', 0.25)                   # [m] max distance from anchor
        d('max_rot_offset', 1.5)                # [rad]
        d('max_target_speed', 0.25)             # [m/s] max speed of the target point
        d('max_target_rot_speed', 1.0)          # [rad/s]
        # --- task-space controller ---
        d('kp_lin', 4.0)
        d('kp_rot', 3.0)
        d('ff_gain', 1.0)                       # feed-forward of target linear velocity
        d('max_lin_vel', 0.25)                  # [m/s]
        d('max_ang_vel', 1.0)                   # [rad/s]
        # --- DLS ---
        d('dls_lambda_max', 0.08)
        d('sing_eps', 0.05)                     # smallest singular value below which damping grows
        # --- joint level limits ---
        d('max_joint_vel', 1.0)                 # [rad/s]
        d('max_joint_acc', 4.0)                 # [rad/s^2]
        d('limit_margin', 0.05)                 # [rad] hard stop distance from URDF limit
        d('limit_zone', 0.20)                   # [rad] velocity ramps down inside this zone
        # --- watchdog ---
        d('pose_timeout', 0.3)                  # [s]
        d('joint_state_timeout', 0.3)           # [s]
        # --- gripper (unchanged) ---
        d('use_gripper', True)
        d('gripper_action', '/gen3_lite_2f_gripper_controller/gripper_cmd')
        d('omega_grip_open', 0.5)
        d('omega_grip_closed', 0.0)
        d('robot_grip_open', 0.0)
        d('robot_grip_closed', 0.8)
        d('grip_max_effort', 50.0)
        d('grip_min_change', 0.03)
        d('grip_rate_hz', 20.0)

        g = lambda n: self.get_parameter(n).value
        self.base = g('base_frame')
        self.ee = g('ee_frame')
        self.joint_names = list(g('joint_names'))
        self.n = len(self.joint_names)
        self.rate = float(g('rate_hz'))
        self.dt = 1.0 / self.rate
        self.want_engage = bool(g('start_engaged'))
        self.scale = float(g('position_scale'))
        self.A = np.array(g('axis_map'), dtype=float).reshape(3, 3)
        self.use_orientation = bool(g('use_orientation'))
        self.rot_scale = float(g('rotation_scale'))
        self.rot_frame = str(g('rotation_frame'))
        self.rot_transpose = bool(g('rotation_transpose'))
        self.ema_tau = float(g('ema_tau'))
        self.alpha = self.dt / (self.ema_tau + self.dt)
        self.max_offset = float(g('max_offset'))
        self.max_rot_offset = float(g('max_rot_offset'))
        self.max_tgt_speed = float(g('max_target_speed'))
        self.max_tgt_rot_speed = float(g('max_target_rot_speed'))
        self.kp_lin = float(g('kp_lin'))
        self.kp_rot = float(g('kp_rot'))
        self.ff_gain = float(g('ff_gain'))
        self.max_lin_vel = float(g('max_lin_vel'))
        self.max_ang_vel = float(g('max_ang_vel'))
        self.lam_max = float(g('dls_lambda_max'))
        self.sing_eps = float(g('sing_eps'))
        self.max_jv = float(g('max_joint_vel'))
        self.max_ja = float(g('max_joint_acc'))
        self.lim_margin = float(g('limit_margin'))
        self.lim_zone = float(g('limit_zone'))
        self.pose_timeout = float(g('pose_timeout'))
        self.js_timeout = float(g('joint_state_timeout'))

        self.use_gripper = bool(g('use_gripper'))
        self.og_open = float(g('omega_grip_open'))
        self.og_closed = float(g('omega_grip_closed'))
        self.rg_open = float(g('robot_grip_open'))
        self.rg_closed = float(g('robot_grip_closed'))
        self.grip_effort = float(g('grip_max_effort'))
        self.grip_min_change = float(g('grip_min_change'))
        self.grip_rate = float(g('grip_rate_hz'))

        if abs(np.linalg.det(self.A) - 1.0) > 1e-3:
            self.get_logger().warn('axis_map is not a proper rotation (det != +1)')
        if self.rot_frame not in ('base', 'tool'):
            self.get_logger().warn("rotation_frame must be 'base' or 'tool'; using 'base'")
            self.rot_frame = 'base'

        # state
        self.chain = None
        self.omega_p = None
        self.omega_R = None
        self.pose_time = 0.0
        self.omega_anchor = None
        self.omega_R0 = None
        self.robot_anchor_p = None
        self.robot_R0 = None
        self.ema = np.zeros(3)
        self.rv_ema = np.zeros(3)
        self.last_target = None
        self.last_rv = np.zeros(3)
        self.engaged = False
        self.joint_state = None
        self.js_time = 0.0
        self.last_cmd = np.zeros(self.n)
        self.grip_s = None
        self.grip_last_sent = None
        self.grip_last_time = 0.0

        # URDF
        urdf_file = str(g('urdf_file'))
        if urdf_file:
            with open(urdf_file) as f:
                self.build_chain(f.read())
        else:
            qos = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL,
                             reliability=ReliabilityPolicy.RELIABLE)
            self.create_subscription(String, g('robot_description_topic'), self.urdf_cb, qos)

        # ROS interfaces
        self.create_subscription(PoseStamped, '/omega/pose', self.pose_cb, 10)
        self.create_subscription(JointState, g('joint_states_topic'), self.joint_cb, 10)
        self.vel_pub = self.create_publisher(Float64MultiArray, g('velocity_topic'), 10)
        self.cmd_pose_pub = self.create_publisher(PoseStamped, '/teleop/cmd_pose', 10)
        self.cmd_grip_pub = self.create_publisher(Float64, '/teleop/cmd_gripper', 10)
        self.engaged_pub = self.create_publisher(Bool, '/teleop/engaged', 10)
        self.grip_ac = ActionClient(self, GripperCommand, g('gripper_action'))
        self.create_subscription(Float64, '/omega/gripper', self.grip_cb, 10)
        self.create_service(Trigger, '~/toggle_clutch', self.clutch_srv)
        self.create_timer(self.dt, self.loop)

        self.get_logger().info(
            f'DLS velocity teleop ready (base={self.base}, ee={self.ee}, rate={self.rate} Hz, '
            f'orientation={self.use_orientation}, rotation_frame={self.rot_frame})')

    # ------------------------------------------------------------ callbacks
    def urdf_cb(self, msg):
        if self.chain is None:
            self.build_chain(msg.data)

    def build_chain(self, xml):
        try:
            self.chain = Chain(xml, self.base, self.ee, self.joint_names)
        except Exception as e:
            self.get_logger().error(f'URDF chain build failed: {e}')
            return
        self.get_logger().info(
            f'Kinematic chain ready. Joint limits lo={np.round(self.chain.lo, 2).tolist()} '
            f'hi={np.round(self.chain.hi, 2).tolist()}')

    def pose_cb(self, msg):
        p, q = msg.pose.position, msg.pose.orientation
        self.omega_p = np.array([p.x, p.y, p.z])
        R = Rotation.from_quat([q.x, q.y, q.z, q.w])
        self.omega_R = R.inv() if self.rot_transpose else R
        self.pose_time = time.monotonic()

    def joint_cb(self, msg):
        self.joint_state = msg
        self.js_time = time.monotonic()

    def toggle_clutch(self):
        if self.engaged:
            self.engaged = False
            self.want_engage = False
            self.get_logger().info('CLUTCHED: arm stopped (SPACE to re-engage)')
        else:
            self.want_engage = True
            self.get_logger().info('Re-engaging...')

    def clutch_srv(self, request, response):
        self.toggle_clutch()
        response.success = True
        response.message = 'engaged' if self.engaged or self.want_engage else 'clutched'
        return response

    def grip_cb(self, msg):
        span = self.og_closed - self.og_open
        if abs(span) > 1e-6:
            self.grip_s = float(np.clip((float(msg.data) - self.og_open) / span, 0.0, 1.0))
        if not self.use_gripper or abs(span) < 1e-6:
            return
        now = time.monotonic()
        if now - self.grip_last_time < 1.0 / self.grip_rate:
            return
        s = self.grip_s
        if self.grip_last_sent is not None and abs(s - self.grip_last_sent) < self.grip_min_change:
            return
        if not self.grip_ac.server_is_ready():
            self.get_logger().warn('Gripper action server not available', throttle_duration_sec=2.0)
            return
        goal = GripperCommand.Goal()
        goal.command.position = self.rg_open + s * (self.rg_closed - self.rg_open)
        goal.command.max_effort = self.grip_effort
        self.grip_ac.send_goal_async(goal)
        self.grip_last_sent = s
        self.grip_last_time = now

    # -------------------------------------------------------------- helpers
    def get_q(self):
        cur = dict(zip(self.joint_state.name, self.joint_state.position))
        try:
            return np.array([cur[j] for j in self.joint_names])
        except KeyError as e:
            self.get_logger().error(f'Joint {e} missing from joint states',
                                    throttle_duration_sec=2.0)
            return None

    def send_velocity(self, qdot):
        self.last_cmd = np.array(qdot, dtype=float)
        self.vel_pub.publish(Float64MultiArray(data=[float(x) for x in self.last_cmd]))

    def stop(self, reason=None):
        """Ramp-limited stop: decelerate with the acceleration limit instead of a hard jump."""
        if reason:
            self.get_logger().warn(reason, throttle_duration_sec=1.0)
        max_dv = self.max_ja * self.dt
        self.send_velocity(np.clip(0.0 - self.last_cmd, -max_dv, max_dv) + self.last_cmd)

    # -------------------------------------------------------------- control
    def try_engage(self, q):
        if self.omega_p is None or self.omega_R is None:
            self.get_logger().warn('Waiting for /omega/pose ...', throttle_duration_sec=2.0)
            return
        p, R, _ = self.chain.fk_jac(q)
        self.robot_anchor_p = p.copy()
        self.robot_R0 = Rotation.from_matrix(R)
        self.omega_anchor = self.omega_p.copy()
        self.omega_R0 = self.omega_R
        self.ema[:] = 0.0
        self.rv_ema[:] = 0.0
        self.last_rv[:] = 0.0
        self.last_target = p.copy()
        self.engaged = True
        self.get_logger().info(f'ENGAGED at ({p[0]:.3f}, {p[1]:.3f}, {p[2]:.3f}) in {self.base}')

    def loop(self):
        self.engaged_pub.publish(Bool(data=self.engaged))
        if self.grip_s is not None:
            self.cmd_grip_pub.publish(Float64(data=self.grip_s))

        if self.chain is None or self.joint_state is None:
            return
        now = time.monotonic()
        if now - self.js_time > self.js_timeout:
            self.stop('joint_states stale: stopping')
            return
        q = self.get_q()
        if q is None:
            return

        if not self.engaged:
            if self.want_engage:
                self.try_engage(q)
            self.stop()
            return

        if now - self.pose_time > self.pose_timeout:
            self.stop('/omega/pose stale: stopping')
            return

        # ---- target position (time-based filters) ----
        delta = self.scale * (self.A @ (self.omega_p - self.omega_anchor))
        self.ema = self.alpha * delta + (1.0 - self.alpha) * self.ema
        n = np.linalg.norm(self.ema)
        offset = self.ema if n <= self.max_offset else self.ema * (self.max_offset / n)
        target = self.robot_anchor_p + offset
        step = target - self.last_target
        sn = np.linalg.norm(step)
        max_step = self.max_tgt_speed * self.dt
        if sn > max_step:
            step *= max_step / sn
            target = self.last_target + step
        v_ff = step / self.dt
        self.last_target = target

        # ---- target orientation ----
        R_target = None
        rot_deg = 0.0
        if self.use_orientation and self.omega_R is not None:
            if self.rot_frame == 'tool':
                Rd_m = (self.omega_R0.inv() * self.omega_R).as_matrix()
            else:
                Rd_m = (self.omega_R * self.omega_R0.inv()).as_matrix()
            Rd = self.A @ Rd_m @ self.A.T
            rv = Rotation.from_matrix(Rd).as_rotvec() * self.rot_scale
            self.rv_ema = self.alpha * rv + (1.0 - self.alpha) * self.rv_ema
            rv = self.rv_ema.copy()
            rn = np.linalg.norm(rv)
            if rn > self.max_rot_offset:
                rv *= self.max_rot_offset / rn
            rstep = rv - self.last_rv
            rsn = np.linalg.norm(rstep)
            max_rstep = self.max_tgt_rot_speed * self.dt
            if rsn > max_rstep:
                rv = self.last_rv + rstep * (max_rstep / rsn)
            self.last_rv = rv
            Rt = Rotation.from_rotvec(rv)
            R_target = self.robot_R0 * Rt if self.rot_frame == 'tool' else Rt * self.robot_R0
            rot_deg = float(np.degrees(np.linalg.norm(rv)))

        # ---- task-space velocity ----
        p, R, J = self.chain.fk_jac(q)
        e_p = target - p
        v_lin = self.kp_lin * e_p + self.ff_gain * v_ff
        ln = np.linalg.norm(v_lin)
        if ln > self.max_lin_vel:
            v_lin *= self.max_lin_vel / ln
        if R_target is not None:
            e_r = (R_target * Rotation.from_matrix(R).inv()).as_rotvec()
            v_ang = self.kp_rot * e_r
            an = np.linalg.norm(v_ang)
            if an > self.max_ang_vel:
                v_ang *= self.max_ang_vel / an
            q_t = R_target.as_quat()
        else:
            v_ang = np.zeros(3)
            q_t = Rotation.from_matrix(R).as_quat()
        v = np.concatenate([v_lin, v_ang])

        # ---- DLS: task velocity -> joint velocities ----
        qdot, smin = dls_solve(J, v, self.lam_max, self.sing_eps)

        # per-joint factor: slows motion toward a URDF joint limit
        f = np.ones(self.n)
        for i in range(self.n):
            up = self.chain.hi[i] - q[i] - self.lim_margin
            lo = q[i] - self.chain.lo[i] - self.lim_margin
            if qdot[i] > 0.0:
                f[i] = float(np.clip(up / self.lim_zone, 0.0, 1.0))
            elif qdot[i] < 0.0:
                f[i] = float(np.clip(lo / self.lim_zone, 0.0, 1.0))

        qdot = qdot * f
        m = np.max(np.abs(qdot))
        if m > self.max_jv:
            qdot *= self.max_jv / m
        max_dv = self.max_ja * self.dt
        qdot = self.last_cmd + np.clip(qdot - self.last_cmd, -max_dv, max_dv)
        self.send_velocity(qdot)

        # ---- debug ----
        cmd = PoseStamped()
        cmd.header.stamp = self.get_clock().now().to_msg()
        cmd.header.frame_id = self.base
        cmd.pose.position.x, cmd.pose.position.y, cmd.pose.position.z = (float(x) for x in target)
        cmd.pose.orientation.x, cmd.pose.orientation.y = float(q_t[0]), float(q_t[1])
        cmd.pose.orientation.z, cmd.pose.orientation.w = float(q_t[2]), float(q_t[3])
        self.cmd_pose_pub.publish(cmd)
        self.get_logger().info(
            f'offset [m]: ({offset[0]:+.3f}, {offset[1]:+.3f}, {offset[2]:+.3f}) | '
            f'rot: {rot_deg:.1f} deg | pos err: {np.linalg.norm(e_p) * 1000:.1f} mm | '
            f'sigma_min: {smin:.3f} | max qdot: {np.max(np.abs(qdot)):.2f}',
            throttle_duration_sec=1.0)

    def shutdown_stop(self):
        try:
            self.vel_pub.publish(Float64MultiArray(data=[0.0] * self.n))
        except Exception:
            pass


def main():
    rclpy.init()
    node = OmegaVelocityTeleop()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.shutdown_stop()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
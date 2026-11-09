#!/usr/bin/env python3
"""Omega.7 -> Gen3 Lite 6-DoF teleop in simulation (position + orientation).

/omega/pose -> anchored, scaled, smoothed target pose -> MoveIt /compute_ik
-> JointTrajectory to the arm's joint_trajectory_controller.
Double-click the Omega button to toggle the clutch. Position AND orientation are
re-anchored every time you engage.
"""
import time

import numpy as np
import rclpy
from builtin_interfaces.msg import Duration as DurationMsg
from geometry_msgs.msg import PoseStamped
from moveit_msgs.srv import GetPositionIK
from rclpy.node import Node
from rclpy.time import Time
from scipy.spatial.transform import Rotation
from sensor_msgs.msg import JointState
from control_msgs.action import GripperCommand
from rclpy.action import ActionClient
# from std_msgs.msg import Float64
from std_msgs.msg import Bool, Float64
from std_srvs.srv import Trigger
from tf2_ros import Buffer, TransformListener
from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint


class OmegaTeleop(Node):
    def __init__(self):
        super().__init__('omega_teleop')

        self.declare_parameter('group_name', 'arm')
        self.declare_parameter('base_frame', 'base_link')
        self.declare_parameter('ee_frame', 'tool_frame')
        self.declare_parameter('joint_names', ['joint_1', 'joint_2', 'joint_3', 'joint_4', 'joint_5', 'joint_6'])
        self.declare_parameter('trajectory_topic', '/joint_trajectory_controller/joint_trajectory')
        self.declare_parameter('joint_states_topic', '/joint_states')
        self.declare_parameter('ik_service', '/compute_ik')
        self.declare_parameter('position_scale', 1.0)
        # Row i says which Omega axis (with sign) drives robot axis i. Must be a proper rotation.
        self.declare_parameter('axis_map', [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0])
        self.declare_parameter('rate_hz', 20.0)
        self.declare_parameter('ema_alpha', 0.3)
        self.declare_parameter('blend', 0.3)
        self.declare_parameter('max_step', 0.01)        # max target position change per cycle [m]
        self.declare_parameter('max_offset', 0.25)      # max distance from the anchor [m]
        self.declare_parameter('start_engaged', True)
        # self.declare_parameter('double_click_s', 0.4)
        # --- orientation ---
        self.declare_parameter('use_orientation', True)
        self.declare_parameter('rotation_scale', 1.0)
        self.declare_parameter('rotation_frame', 'base')     # 'base' or 'tool'
        self.declare_parameter('rotation_transpose', False)  # flip if rotations go the wrong way
        self.declare_parameter('max_rot_step', 0.05)         # max target rotation change per cycle [rad]
        self.declare_parameter('max_rot_offset', 1.5)        # max rotation from the anchor [rad]
        # --- gripper ---
        self.declare_parameter('use_gripper', True)
        self.declare_parameter('gripper_action', '/gen3_lite_2f_gripper_controller/gripper_cmd')
        self.declare_parameter('omega_grip_open', 0.5)     # from B3
        self.declare_parameter('omega_grip_closed', 0.0)   # from B3
        self.declare_parameter('robot_grip_open', 0.0)     # from Part A
        self.declare_parameter('robot_grip_closed', 0.8)   # from Part A
        self.declare_parameter('grip_max_effort', 50.0)
        self.declare_parameter('grip_min_change', 0.03)    # ignore changes under 3% of the range
        self.declare_parameter('grip_rate_hz', 20.0)
        # self.declare_parameter('use_button_clutch', False) # see the note below
        # --- Joint limits ---
        self.declare_parameter('limit_joints', True)
        self.declare_parameter('joint_lower', [-2.68, -2.61, -2.61, -2.6, -2.53, -2.6])
        self.declare_parameter('joint_upper', [2.68, 2.61, 2.61, 2.6, 2.53, 2.6])
        self.declare_parameter('limit_margin', 0.05)    # rad kept away from each limit
        self.declare_parameter('max_joint_step', 0.2)

        g = lambda n: self.get_parameter(n).value
        self.group = g('group_name')
        self.base = g('base_frame')
        self.ee = g('ee_frame')
        self.joint_names = list(g('joint_names'))
        self.scale = float(g('position_scale'))
        self.A = np.array(g('axis_map'), dtype=float).reshape(3, 3)
        self.alpha = float(g('ema_alpha'))
        self.blend = float(g('blend'))
        self.max_step = float(g('max_step'))
        self.max_offset = float(g('max_offset'))
        # self.double_click = float(g('double_click_s'))
        self.want_engage = bool(g('start_engaged'))
        self.use_orientation = bool(g('use_orientation'))
        self.rot_scale = float(g('rotation_scale'))
        self.rot_frame = str(g('rotation_frame'))
        self.rot_transpose = bool(g('rotation_transpose'))
        self.max_rot_step = float(g('max_rot_step'))
        self.max_rot_offset = float(g('max_rot_offset'))
        self.use_gripper = bool(g('use_gripper'))
        self.og_open = float(g('omega_grip_open'))
        self.og_closed = float(g('omega_grip_closed'))
        self.rg_open = float(g('robot_grip_open'))
        self.rg_closed = float(g('robot_grip_closed'))
        self.grip_effort = float(g('grip_max_effort'))
        self.grip_min_change = float(g('grip_min_change'))
        self.grip_rate = float(g('grip_rate_hz'))
        # self.use_button_clutch = bool(g('use_button_clutch'))

        self.limit_joints = bool(g('limit_joints'))
        self.j_lo = np.array(g('joint_lower'), dtype=float)
        self.j_hi = np.array(g('joint_upper'), dtype=float)
        self.limit_margin = float(g('limit_margin'))
        self.max_joint_step = float(g('max_joint_step'))
        if self.limit_joints and (len(self.j_lo) != len(self.joint_names)
                                  or np.any(self.j_hi <= self.j_lo)):
            print(f"joint names : {np.any(self.j_hi <= self.j_lo)}")
            raise ValueError('limit_joints is on, but joint_lower/joint_upper are missing or invalid')

        if abs(np.linalg.det(self.A) - 1.0) > 1e-3:
            self.get_logger().warn('axis_map is not a proper rotation (determinant != +1); '
                                   'orientation mapping will be wrong')
        if self.rot_frame not in ('base', 'tool'):
            self.get_logger().warn("rotation_frame must be 'base' or 'tool'; using 'base'")
            self.rot_frame = 'base'

        self.omega_p = None
        self.omega_R = None
        self.omega_anchor = None
        self.omega_R0 = None
        self.robot_anchor_p = None
        self.robot_anchor_q = None
        self.robot_R0 = None
        self.ema = np.zeros(3)
        self.rv_ema = np.zeros(3)
        self.last_target = None
        self.last_rv = np.zeros(3)
        self.engaged = False
        self.joint_state = None
        # self.prev_btn = False
        # self.last_rise = 0.0
        self.ik_pending = False

        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, self)

        self.create_subscription(PoseStamped, '/omega/pose', self.pose_cb, 10)
        # self.create_subscription(Bool, '/omega/button', self.button_cb, 10)
        self.create_subscription(JointState, g('joint_states_topic'), self.joint_cb, 10)
        self.traj_pub = self.create_publisher(JointTrajectory, g('trajectory_topic'), 10)
        self.ik_client = self.create_client(GetPositionIK, g('ik_service'))
        self.create_timer(1.0 / float(g('rate_hz')), self.loop)

        self.grip_s = None
        self.cmd_pose_pub = self.create_publisher(PoseStamped, '/teleop/cmd_pose', 10)
        self.cmd_grip_pub = self.create_publisher(Float64, '/teleop/cmd_gripper', 10)
        self.engaged_pub = self.create_publisher(Bool, '/teleop/engaged', 10)

        self.grip_last_sent = None
        self.grip_last_time = 0.0
        self.grip_ac = ActionClient(self, GripperCommand, g('gripper_action'))
        self.create_subscription(Float64, '/omega/gripper', self.grip_cb, 10)
        self.create_service(Trigger, '~/toggle_clutch', self.clutch_srv)

        self.get_logger().info(
            f'6-DoF teleop ready (group={self.group}, base={self.base}, ee={self.ee}, '
            f'orientation={self.use_orientation}, rotation_frame={self.rot_frame}). ')

    # ---------------- callbacks ----------------
    def pose_cb(self, msg):
        p, q = msg.pose.position, msg.pose.orientation
        self.omega_p = np.array([p.x, p.y, p.z])
        R = Rotation.from_quat([q.x, q.y, q.z, q.w])
        self.omega_R = R.inv() if self.rot_transpose else R

    def joint_cb(self, msg):
        self.joint_state = msg

    # def button_cb(self, msg):
    #     if not self.use_button_clutch:
    #         return
    #     pressed = bool(msg.data)
    #     rising = pressed and not self.prev_btn
    #     self.prev_btn = pressed
    #     if not rising:
    #         return
    #     now = time.monotonic()
    #     if now - self.last_rise < self.double_click:
    #         self.last_rise = 0.0
    #         self.toggle_clutch()
    #     else:
    #         self.last_rise = now

    def toggle_clutch(self):
        if self.engaged:
            self.engaged = False
            self.want_engage = False
            self.get_logger().info('CLUTCHED: robot holds pose (double-click to re-engage)')
        else:
            self.want_engage = True
            self.get_logger().info('Re-engaging...')

    def grip_cb(self, msg):
        span = self.og_closed - self.og_open
        if abs(span) > 1e-6:
            self.grip_s = float(np.clip((float(msg.data) - self.og_open) / span, 0.0, 1.0))

        if not self.use_gripper:
            return
        now = time.monotonic()
        if now - self.grip_last_time < 1.0 / self.grip_rate:
            return
        # span = self.og_closed - self.og_open
        if abs(span) < 1e-6:
            return
        s = float(np.clip((float(msg.data) - self.og_open) / span, 0.0, 1.0))   # 0 = open, 1 = closed
        if self.grip_last_sent is not None and abs(s - self.grip_last_sent) < self.grip_min_change:
            return
        if not self.grip_ac.server_is_ready():
            self.get_logger().warn('Gripper action server not available',
                                   throttle_duration_sec=2.0)
            return
        goal = GripperCommand.Goal()
        goal.command.position = self.rg_open + s * (self.rg_closed - self.rg_open)
        goal.command.max_effort = self.grip_effort
        self.grip_ac.send_goal_async(goal)
        self.grip_last_sent = s
        self.grip_last_time = now

    def clutch_srv(self, request, response):
        self.toggle_clutch()
        response.success = True
        response.message = 'engaged' if self.engaged or self.want_engage else 'clutched'
        return response

    # ---------------- control ----------------
    def try_engage(self):
        if self.omega_p is None or self.omega_R is None:
            self.get_logger().warn(
                'Waiting for /omega/pose (needs the updated server and reader) ...',
                throttle_duration_sec=2.0)
            return
        try:
            tf = self.tf_buffer.lookup_transform(self.base, self.ee, Time())
        except Exception as e:
            self.get_logger().warn(f'Waiting for TF {self.base} -> {self.ee}: {e}',
                                   throttle_duration_sec=2.0)
            return
        t, q = tf.transform.translation, tf.transform.rotation
        self.robot_anchor_p = np.array([t.x, t.y, t.z])
        self.robot_anchor_q = (q.x, q.y, q.z, q.w)
        self.robot_R0 = Rotation.from_quat(self.robot_anchor_q)
        self.omega_anchor = self.omega_p.copy()
        self.omega_R0 = self.omega_R
        self.ema[:] = 0.0
        self.rv_ema[:] = 0.0
        self.last_rv[:] = 0.0
        self.last_target = self.robot_anchor_p.copy()
        self.engaged = True
        self.get_logger().info(
            f'ENGAGED at robot position ({t.x:.3f}, {t.y:.3f}, {t.z:.3f}) in {self.base}')

    def loop(self):
        self.engaged_pub.publish(Bool(data=self.engaged))
        if self.grip_s is not None:
            self.cmd_grip_pub.publish(Float64(data=self.grip_s))

        if not self.engaged:
            if self.want_engage:
                self.try_engage()
            return
        if self.omega_p is None or self.joint_state is None or self.ik_pending:
            return

        # ---- position ----
        delta = self.scale * (self.A @ (self.omega_p - self.omega_anchor))
        self.ema = self.alpha * delta + (1.0 - self.alpha) * self.ema
        n = np.linalg.norm(self.ema)
        offset = self.ema if n <= self.max_offset else self.ema * (self.max_offset / n)
        target = self.robot_anchor_p + offset
        step = target - self.last_target
        sn = np.linalg.norm(step)
        if sn > self.max_step:
            target = self.last_target + step * (self.max_step / sn)
        self.last_target = target

        # ---- orientation ----
        q_target = self.robot_anchor_q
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
            if rsn > self.max_rot_step:
                rv = self.last_rv + rstep * (self.max_rot_step / rsn)
            self.last_rv = rv
            Rt = Rotation.from_rotvec(rv)
            R_target = self.robot_R0 * Rt if self.rot_frame == 'tool' else Rt * self.robot_R0
            qa = R_target.as_quat()
            q_target = (float(qa[0]), float(qa[1]), float(qa[2]), float(qa[3]))
            rot_deg = float(np.degrees(np.linalg.norm(rv)))

        self.get_logger().info(
            f'offset [m]: ({offset[0]:+.3f}, {offset[1]:+.3f}, {offset[2]:+.3f}) | '
            f'rotation from anchor: {rot_deg:.1f} deg',
            throttle_duration_sec=1.0)

        cmd = PoseStamped()
        cmd.header.stamp = self.get_clock().now().to_msg()
        cmd.header.frame_id = self.base
        cmd.pose.position.x = float(target[0])
        cmd.pose.position.y = float(target[1])
        cmd.pose.position.z = float(target[2])
        cmd.pose.orientation.x = q_target[0]
        cmd.pose.orientation.y = q_target[1]
        cmd.pose.orientation.z = q_target[2]
        cmd.pose.orientation.w = q_target[3]
        self.cmd_pose_pub.publish(cmd)
        
        self.request_ik(target, q_target)

    def request_ik(self, target, q_target):
        if not self.ik_client.service_is_ready():
            self.get_logger().warn('IK service not available. Is move_group running?',
                                   throttle_duration_sec=2.0)
            return
        req = GetPositionIK.Request()
        r = req.ik_request
        r.group_name = self.group
        r.robot_state.joint_state = self.joint_state
        r.avoid_collisions = False
        r.ik_link_name = self.ee
        r.pose_stamped.header.frame_id = self.base
        r.pose_stamped.pose.position.x = float(target[0])
        r.pose_stamped.pose.position.y = float(target[1])
        r.pose_stamped.pose.position.z = float(target[2])
        r.pose_stamped.pose.orientation.x = q_target[0]
        r.pose_stamped.pose.orientation.y = q_target[1]
        r.pose_stamped.pose.orientation.z = q_target[2]
        r.pose_stamped.pose.orientation.w = q_target[3]
        r.timeout = DurationMsg(sec=0, nanosec=50_000_000)
        self.ik_pending = True
        self.ik_client.call_async(req).add_done_callback(self.ik_done)

    def ik_done(self, fut):
        self.ik_pending = False
        try:
            res = fut.result()
        except Exception as e:
            self.get_logger().warn(f'IK call failed: {e}', throttle_duration_sec=2.0)
            return
        if res.error_code.val != 1:
            self.get_logger().warn(
                f'IK failed (MoveIt error code {res.error_code.val}); target may be unreachable',
                throttle_duration_sec=1.0)
            return
        sol = dict(zip(res.solution.joint_state.name, res.solution.joint_state.position))
        cur = dict(zip(self.joint_state.name, self.joint_state.position))
        try:
            cmd = [cur[j] + self.blend * (sol[j] - cur[j]) for j in self.joint_names]
        except KeyError as e:
            self.get_logger().error(
                f'Joint {e} missing from IK solution or joint states; check the joint_names parameter',
                throttle_duration_sec=2.0)
            return

        if self.limit_joints:
            cmd = [float(np.clip(c, lo + self.limit_margin, hi - self.limit_margin))
                   for c, lo, hi in zip(cmd, self.j_lo, self.j_hi)]
        if self.max_joint_step > 0.0:
            jump = max(abs(c - cur[j]) for c, j in zip(cmd, self.joint_names))
            if jump > self.max_joint_step:
                self.get_logger().warn(
                    f'IK step rejected: a joint would move {jump:.3f} rad in one cycle',
                    throttle_duration_sec=1.0)
                return
        
        traj = JointTrajectory()
        traj.joint_names = list(self.joint_names)
        pt = JointTrajectoryPoint()
        pt.positions = cmd
        pt.time_from_start = DurationMsg(sec=0, nanosec=200_000_000)
        traj.points.append(pt)
        self.traj_pub.publish(traj)


def main():
    rclpy.init()
    node = OmegaTeleop()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()

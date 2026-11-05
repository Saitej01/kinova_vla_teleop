#!/usr/bin/env python3
"""Position-only Omega.7 teleop for the Gen3 Lite in simulation (orientation held fixed).

Omega /omega/raw -> anchored, scaled, smoothed target position -> MoveIt /compute_ik
-> JointTrajectory to the arm's joint_trajectory_controller.
Double-click the Omega button to toggle the clutch.
"""
import time

import numpy as np
import rclpy
from builtin_interfaces.msg import Duration as DurationMsg
from moveit_msgs.srv import GetPositionIK
from rclpy.node import Node
from rclpy.time import Time
from sensor_msgs.msg import JointState
from std_msgs.msg import Bool, Float64MultiArray
from tf2_ros import Buffer, TransformListener
from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint


class OmegaPositionTeleop(Node):
    def __init__(self):
        super().__init__('omega_position_teleop')

        self.declare_parameter('group_name', 'manipulator')
        self.declare_parameter('base_frame', 'base_link')
        self.declare_parameter('ee_frame', 'tool_frame')
        self.declare_parameter('joint_names',
                               ['joint_1', 'joint_2', 'joint_3', 'joint_4', 'joint_5', 'joint_6'])
        self.declare_parameter('trajectory_topic', '/joint_trajectory_controller/joint_trajectory')
        self.declare_parameter('joint_states_topic', '/joint_states')
        self.declare_parameter('ik_service', '/compute_ik')
        self.declare_parameter('position_scale', 1.0)
        # Row i says which Omega axis (with sign) drives robot axis i. Use decimals.
        self.declare_parameter('axis_map', [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0])
        self.declare_parameter('rate_hz', 20.0)
        self.declare_parameter('ema_alpha', 0.3)
        self.declare_parameter('blend', 0.3)
        self.declare_parameter('max_step', 0.01)     # max target change per cycle [m]
        self.declare_parameter('max_offset', 0.25)   # max distance from the anchor [m]
        self.declare_parameter('start_engaged', True)
        self.declare_parameter('double_click_s', 0.4)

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
        self.double_click = float(g('double_click_s'))
        self.want_engage = bool(g('start_engaged'))

        self.omega_p = None
        self.omega_anchor = None
        self.robot_anchor_p = None
        self.robot_anchor_q = None
        self.ema = np.zeros(3)
        self.last_target = None
        self.engaged = False
        self.joint_state = None
        self.prev_btn = False
        self.last_rise = 0.0
        self.ik_pending = False

        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, self)

        self.create_subscription(Float64MultiArray, '/omega/raw', self.raw_cb, 10)
        self.create_subscription(Bool, '/omega/button', self.button_cb, 10)
        self.create_subscription(JointState, g('joint_states_topic'), self.joint_cb, 10)
        self.traj_pub = self.create_publisher(JointTrajectory, g('trajectory_topic'), 10)
        self.ik_client = self.create_client(GetPositionIK, g('ik_service'))
        self.create_timer(1.0 / float(g('rate_hz')), self.loop)

        self.get_logger().info(
            f'Position-only teleop ready (group={self.group}, base={self.base}, ee={self.ee}, '
            f'scale={self.scale}). Double-click the Omega button to toggle the clutch.')

    # ---------------- callbacks ----------------
    def raw_cb(self, msg):
        if len(msg.data) >= 3:
            self.omega_p = np.array(msg.data[:3], dtype=float)

    def joint_cb(self, msg):
        self.joint_state = msg

    def button_cb(self, msg):
        pressed = bool(msg.data)
        rising = pressed and not self.prev_btn
        self.prev_btn = pressed
        if not rising:
            return
        now = time.monotonic()
        if now - self.last_rise < self.double_click:
            self.last_rise = 0.0
            self.toggle_clutch()
        else:
            self.last_rise = now

    def toggle_clutch(self):
        if self.engaged:
            self.engaged = False
            self.want_engage = False
            self.get_logger().info('CLUTCHED: robot holds position (double-click to re-engage)')
        else:
            self.want_engage = True
            self.get_logger().info('Re-engaging...')

    # ---------------- control ----------------
    def try_engage(self):
        if self.omega_p is None:
            self.get_logger().warn('Waiting for /omega/raw ...', throttle_duration_sec=2.0)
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
        self.omega_anchor = self.omega_p.copy()
        self.ema[:] = 0.0
        self.last_target = self.robot_anchor_p.copy()
        self.engaged = True
        self.get_logger().info(
            f'ENGAGED at robot position ({t.x:.3f}, {t.y:.3f}, {t.z:.3f}) in {self.base}')

    def loop(self):
        if not self.engaged:
            if self.want_engage:
                self.try_engage()
            return
        if self.omega_p is None or self.joint_state is None or self.ik_pending:
            return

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

        self.get_logger().info(
            f'offset from anchor [m]: ({offset[0]:+.3f}, {offset[1]:+.3f}, {offset[2]:+.3f})',
            throttle_duration_sec=1.0)
        self.request_ik(target)

    def request_ik(self, target):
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
        qx, qy, qz, qw = self.robot_anchor_q
        r.pose_stamped.pose.orientation.x = qx
        r.pose_stamped.pose.orientation.y = qy
        r.pose_stamped.pose.orientation.z = qz
        r.pose_stamped.pose.orientation.w = qw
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
        traj = JointTrajectory()
        traj.joint_names = list(self.joint_names)
        pt = JointTrajectoryPoint()
        pt.positions = cmd
        pt.time_from_start = DurationMsg(sec=0, nanosec=200_000_000)
        traj.points.append(pt)
        self.traj_pub.publish(traj)


def main():
    rclpy.init()
    node = OmegaPositionTeleop()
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

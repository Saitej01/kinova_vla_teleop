#!/usr/bin/env python3
"""Omega.7 -> Gen3 Lite teleop using Cartesian twist commands.

Loop (100 Hz):
  1. Omega motion since clutch-in  -> target pose (anchored at the robot pose)
  2. P-control on pose error         -> twist in base frame [m/s, rad/s]
  3. Speed + acceleration limits
  4. Rotate into tool frame, angular rad/s -> deg/s (Kortex driver expects this)
  5. Publish geometry_msgs/Twist on /twist_controller/commands

Clutch: /omega_teleop/toggle_clutch (keyboard_clutch.py, SPACE).
"""
import time

import numpy as np
import rclpy
from control_msgs.action import GripperCommand
from geometry_msgs.msg import PoseStamped, Twist
from rclpy.action import ActionClient
from rclpy.node import Node
from rclpy.time import Time
from scipy.spatial.transform import Rotation
from std_msgs.msg import Bool, Float64
from std_srvs.srv import Trigger
from tf2_ros import Buffer, TransformListener


def clamp_norm(v, max_norm):
    n = np.linalg.norm(v)
    return v * (max_norm / n) if n > max_norm else v


class OmegaTwistTeleop(Node):
    def __init__(self):
        super().__init__('omega_teleop')  # keeps /omega_teleop/toggle_clutch

        p = {
            'base_frame': 'base_link',
            'tool_frame': 'tool_frame',
            'twist_topic': '/twist_controller/commands',
            'rate_hz': 100.0,
            'position_scale': 1.0,
            'axis_map': [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
            'use_orientation': True,
            'ema_tau': 0.08,        # [s] smoothing of Omega motion
            'max_offset': 0.25,     # [m] max distance from clutch-in point
            'kp_lin': 3.0,
            'kp_rot': 2.0,
            'max_lin_vel': 0.15,    # [m/s]
            'max_ang_vel': 0.5,     # [rad/s]
            'max_lin_acc': 0.5,     # [m/s^2]
            'max_ang_acc': 2.0,     # [rad/s^2]
            'pose_timeout': 0.3,    # [s] stop if /omega/pose is older than this
            'use_gripper': True,
            'gripper_action': '/gen3_lite_2f_gripper_controller/gripper_cmd',
            'omega_grip_open': 0.5,
            'omega_grip_closed': 0.0,
            'robot_grip_open': 0.0,
            'robot_grip_closed': 0.8,
        }
        for k, v in p.items():
            self.declare_parameter(k, v)
        self.P = {k: self.get_parameter(k).value for k in p}
        self.dt = 1.0 / self.P['rate_hz']
        self.A = np.array(self.P['axis_map'], dtype=float).reshape(3, 3)
        self.alpha = self.dt / (self.P['ema_tau'] + self.dt)

        # state
        self.omega_p = self.omega_R = None
        self.pose_time = 0.0
        self.engaged = False
        self.want_engage = False
        self.last_twist = np.zeros(6)
        self.grip_last = None

        # ROS interfaces
        self.tf_buf = Buffer()
        TransformListener(self.tf_buf, self)
        self.twist_pub = self.create_publisher(Twist, self.P['twist_topic'], 10)
        self.engaged_pub = self.create_publisher(Bool, '/teleop/engaged', 10)
        self.create_subscription(PoseStamped, '/omega/pose', self.pose_cb, 10)
        self.create_subscription(Float64, '/omega/gripper', self.grip_cb, 10)
        self.create_service(Trigger, '~/toggle_clutch', self.clutch_cb)
        self.grip_ac = ActionClient(self, GripperCommand, self.P['gripper_action'])
        self.create_timer(self.dt, self.loop)
        self.get_logger().info('Twist teleop ready. Press SPACE (keyboard_clutch) to engage.')

    # ------------------------------------------------------------ callbacks
    def pose_cb(self, msg):
        q = msg.pose.orientation
        self.omega_p = np.array([msg.pose.position.x, msg.pose.position.y, msg.pose.position.z])
        self.omega_R = Rotation.from_quat([q.x, q.y, q.z, q.w])
        self.pose_time = time.monotonic()

    def clutch_cb(self, _req, res):
        if self.engaged:
            self.engaged = self.want_engage = False
            self.get_logger().info('CLUTCHED: arm stopped')
        else:
            self.want_engage = True
        res.success = True
        res.message = 'engaging' if self.want_engage else 'clutched'
        return res

    def grip_cb(self, msg):
        P = self.P
        if not P['use_gripper'] or not self.grip_ac.server_is_ready():
            return
        s = np.clip((msg.data - P['omega_grip_open'])
                    / (P['omega_grip_closed'] - P['omega_grip_open']), 0.0, 1.0)
        if self.grip_last is not None and abs(s - self.grip_last) < 0.02:
            return
        goal = GripperCommand.Goal()
        goal.command.position = P['robot_grip_open'] + s * (P['robot_grip_closed'] - P['robot_grip_open'])
        goal.command.max_effort = 50.0
        self.grip_ac.send_goal_async(goal)
        self.grip_last = s

    # -------------------------------------------------------------- helpers
    def robot_pose(self):
        """Current tool pose in base frame from TF, or None."""
        try:
            t = self.tf_buf.lookup_transform(self.P['base_frame'], self.P['tool_frame'], Time())
        except Exception as e:
            self.get_logger().warn(f'TF not available: {e}', throttle_duration_sec=2.0)
            return None, None
        tr, r = t.transform.translation, t.transform.rotation
        return np.array([tr.x, tr.y, tr.z]), Rotation.from_quat([r.x, r.y, r.z, r.w])

    def publish_twist(self, v_base, R_tool):
        """Limit acceleration, convert base->tool frame and rad->deg, publish."""
        dv = v_base - self.last_twist
        dv[:3] = clamp_norm(dv[:3], self.P['max_lin_acc'] * self.dt)
        dv[3:] = clamp_norm(dv[3:], self.P['max_ang_acc'] * self.dt)
        self.last_twist = self.last_twist + dv

        Rt = R_tool.as_matrix().T                   # base -> tool
        lin = Rt @ self.last_twist[:3]              # [m/s]
        ang = np.degrees(Rt @ self.last_twist[3:])  # [deg/s]

        msg = Twist()
        msg.linear.x, msg.linear.y, msg.linear.z = map(float, lin)
        msg.angular.x, msg.angular.y, msg.angular.z = map(float, ang)
        self.twist_pub.publish(msg)

    # -------------------------------------------------------------- control
    def loop(self):
        self.engaged_pub.publish(Bool(data=self.engaged))
        p, R = self.robot_pose()
        if p is None:
            return

        stale = time.monotonic() - self.pose_time > self.P['pose_timeout']

        # engage: remember where Omega and robot are right now
        if self.want_engage and not self.engaged and self.omega_p is not None and not stale:
            self.omega_p0, self.omega_R0 = self.omega_p.copy(), self.omega_R
            self.robot_p0, self.robot_R0 = p.copy(), R
            self.offset = np.zeros(3)
            self.engaged = True
            self.last_twist[:] = 0.0
            self.get_logger().info(f'ENGAGED at {np.round(p, 3)}')

        if not self.engaged or stale:
            if self.engaged:
                self.get_logger().warn('/omega/pose stale: stopping', throttle_duration_sec=1.0)
            self.publish_twist(np.zeros(6), R)      # ramps down to zero
            return

        # 1. target position: smoothed, scaled Omega offset added to robot anchor
        delta = self.P['position_scale'] * (self.A @ (self.omega_p - self.omega_p0))
        self.offset = self.alpha * delta + (1.0 - self.alpha) * self.offset
        target_p = self.robot_p0 + clamp_norm(self.offset, self.P['max_offset'])

        # 2. linear velocity from position error
        v_lin = clamp_norm(self.P['kp_lin'] * (target_p - p), self.P['max_lin_vel'])

        # 3. angular velocity from orientation error (base frame)
        v_ang = np.zeros(3)
        if self.P['use_orientation']:
            dR = Rotation.from_matrix(
                self.A @ (self.omega_R * self.omega_R0.inv()).as_matrix() @ self.A.T)
            target_R = dR * self.robot_R0
            err = (target_R * R.inv()).as_rotvec()
            v_ang = clamp_norm(self.P['kp_rot'] * err, self.P['max_ang_vel'])

        self.publish_twist(np.concatenate([v_lin, v_ang]), R)

        self.get_logger().info(
            f'pos err {np.linalg.norm(target_p - p) * 1000:.1f} mm | '
            f'v_lin {np.linalg.norm(v_lin):.3f} m/s | v_ang {np.linalg.norm(v_ang):.2f} rad/s',
            throttle_duration_sec=1.0)

    def stop(self):
        self.twist_pub.publish(Twist())  # zero twist: driver holds last command otherwise


def main():
    rclpy.init()
    node = OmegaTwistTeleop()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.stop()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()

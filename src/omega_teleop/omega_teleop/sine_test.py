#!/usr/bin/env python3
"""Smooth sine test through the joint trajectory controller.
mode:=single  one position-only point per message (teleop style)
mode:=multi   several look-ahead points with velocities per message"""
import math
import time

import rclpy
from builtin_interfaces.msg import Duration
from rclpy.executors import ExternalShutdownException
from rclpy.node import Node
from sensor_msgs.msg import JointState
from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint


def dur(t):
    sec = int(t)
    return Duration(sec=sec, nanosec=int((t - sec) * 1e9))


class SineTest(Node):
    def __init__(self):
        super().__init__('sine_test')
        self.declare_parameter('topic', '/joint_trajectory_controller/joint_trajectory')
        self.declare_parameter('joint_names',
                               ['joint_1', 'joint_2', 'joint_3', 'joint_4', 'joint_5', 'joint_6'])
        self.declare_parameter('joints', ['joint_1'])      # the joints that move
        self.declare_parameter('amplitude', 0.05)          # rad
        self.declare_parameter('freq', 0.2)                # Hz
        self.declare_parameter('rate_hz', 20.0)
        self.declare_parameter('duration', 20.0)           # s
        self.declare_parameter('mode', 'single')           # single | multi
        self.declare_parameter('horizon', 0.5)             # s, multi mode only
        g = lambda n: self.get_parameter(n).value
        self.names = list(g('joint_names'))
        self.moving = set(g('joints'))
        self.A = float(g('amplitude'))
        self.f = float(g('freq'))
        self.dt = 1.0 / float(g('rate_hz'))
        self.T = float(g('duration'))
        self.mode = str(g('mode'))
        self.H = float(g('horizon'))
        self.ramp = 2.0
        self.q0 = None
        self.t0 = None
        self.finished = False
        self.pub = self.create_publisher(JointTrajectory, g('topic'), 10)
        self.create_subscription(JointState, '/joint_states', self.js_cb, 10)
        self.timer = self.create_timer(self.dt, self.tick)
        self.get_logger().info(f'waiting for /joint_states ... mode={self.mode}, '
                               f'joints={sorted(self.moving)}, amp={self.A} rad, f={self.f} Hz')

    def js_cb(self, msg):
        if self.q0 is not None:
            return
        pos = dict(zip(msg.name, msg.position))
        if not all(n in pos for n in self.names):
            self.get_logger().warn('joint_names not all present in /joint_states',
                                   throttle_duration_sec=2.0)
            return
        self.q0 = [pos[n] for n in self.names]
        self.t0 = time.monotonic()
        self.get_logger().info(f'start pose captured, running for {self.T} s')

    def pos_vel(self, t):
        r = min(1.0, t / self.ramp)
        rd = 1.0 / self.ramp if t < self.ramp else 0.0
        w = 2.0 * math.pi * self.f
        s, c = math.sin(w * t), math.cos(w * t)
        return self.A * r * s, self.A * (rd * s + r * w * c)

    def tick(self):
        if self.q0 is None or self.finished:
            return
        t = time.monotonic() - self.t0
        if t > self.T:
            self.send_home()
            return
        msg = JointTrajectory()
        msg.joint_names = list(self.names)
        if self.mode == 'multi':
            n = max(1, int(round(self.H / 0.05)))
            times = [0.05 * (k + 1) for k in range(n)]
        else:
            times = [0.2]
        for tk in times:
            d, v = self.pos_vel(min(t + tk, self.T))
            pt = JointTrajectoryPoint()
            pt.positions = [q + (d if nm in self.moving else 0.0)
                            for q, nm in zip(self.q0, self.names)]
            if self.mode == 'multi':
                pt.velocities = [(v if nm in self.moving else 0.0) for nm in self.names]
            pt.time_from_start = dur(tk)
            msg.points.append(pt)
        if self.mode == 'multi':
            last = msg.points[-1]
            stop = JointTrajectoryPoint()
            stop.positions = list(last.positions)
            stop.velocities = [0.0] * len(self.names)
            stop.time_from_start = dur(times[-1] + 0.1)
            msg.points.append(stop)
        self.pub.publish(msg)

    def send_home(self):
        self.finished = True
        msg = JointTrajectory()
        msg.joint_names = list(self.names)
        pt = JointTrajectoryPoint()
        pt.positions = list(self.q0)
        pt.time_from_start = dur(3.0)
        msg.points.append(pt)
        self.pub.publish(msg)
        self.get_logger().info('finished; returning to the start pose')
        self.timer.cancel()
        self.done_timer = self.create_timer(3.5, self.done)

    def done(self):
        self.done_timer.cancel()
        rclpy.shutdown()


def main():
    rclpy.init()
    node = SineTest()
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()

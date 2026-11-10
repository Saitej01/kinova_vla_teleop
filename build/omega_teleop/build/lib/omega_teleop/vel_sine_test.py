#!/usr/bin/env python3
"""Smooth sine VELOCITY test for joint_group_velocity_controller.
Publishes zeros for start_delay seconds (switch controllers during that time), then a
ramped sine velocity, then zeros. Ctrl+C also sends zeros."""
import math
import time

import rclpy
from rclpy.executors import ExternalShutdownException
from rclpy.node import Node
from std_msgs.msg import Float64MultiArray


class VelSine(Node):
    def __init__(self):
        super().__init__('vel_sine_test')
        self.declare_parameter('topic', '/joint_group_velocity_controller/commands')
        self.declare_parameter('joint_names',
                               ['joint_1', 'joint_2', 'joint_3', 'joint_4', 'joint_5', 'joint_6'])
        self.declare_parameter('joints', ['joint_1'])   # joints that move
        self.declare_parameter('amplitude', 0.05)       # rad, peak position excursion
        self.declare_parameter('freq', 0.2)             # Hz
        self.declare_parameter('duration', 10.0)        # s of sine (must exceed 2 * ramp)
        self.declare_parameter('ramp', 2.0)             # s fade in and fade out
        self.declare_parameter('start_delay', 6.0)      # s of zeros before the sine starts
        self.declare_parameter('rate_hz', 100.0)
        g = lambda n: self.get_parameter(n).value
        self.names = list(g('joint_names'))
        self.moving = set(g('joints'))
        self.A = float(g('amplitude'))
        self.f = float(g('freq'))
        self.T = float(g('duration'))
        self.ramp = float(g('ramp'))
        self.delay = float(g('start_delay'))
        if self.T <= 2.0 * self.ramp:
            raise ValueError('duration must be larger than 2 * ramp')
        self.pub = self.create_publisher(Float64MultiArray, g('topic'), 10)
        self.t_start = time.monotonic()
        self.timer = self.create_timer(1.0 / float(g('rate_hz')), self.tick)
        self.get_logger().info(f'order: {self.names}, moving: {sorted(self.moving)}. '
                               f'Zeros for {self.delay} s: switch the controller now.')

    def send(self, vel):
        self.pub.publish(Float64MultiArray(data=[float(v) for v in vel]))

    def zeros(self):
        return [0.0] * len(self.names)

    def tick(self):
        now = time.monotonic() - self.t_start
        if now < self.delay:
            self.send(self.zeros())
            return
        t = now - self.delay
        if t > self.T:
            self.timer.cancel()
            for _ in range(20):
                self.send(self.zeros())
                time.sleep(0.01)
            self.get_logger().info('finished: zero velocity sent. Switch controllers back.')
            rclpy.shutdown()
            return
        r = max(0.0, min(1.0, t / self.ramp, (self.T - t) / self.ramp))
        if t < self.ramp:
            rd = 1.0 / self.ramp
        elif t > self.T - self.ramp:
            rd = -1.0 / self.ramp
        else:
            rd = 0.0
        w = 2.0 * math.pi * self.f
        v = self.A * (rd * math.sin(w * t) + r * w * math.cos(w * t))
        self.send([v if n in self.moving else 0.0 for n in self.names])


def main():
    rclpy.init()
    node = VelSine()
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        try:
            for _ in range(20):
                node.send(node.zeros())
                time.sleep(0.01)
        except Exception:
            pass
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()

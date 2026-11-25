#!/usr/bin/env python3
"""Measure the real robot feedback rate from /joint_states.

Reports the message rate AND the rate of messages whose arm joint positions
actually changed (a topic can arrive at 1 kHz with repeated values).
Move the arm during the test, otherwise every sample repeats.

  python3 tools/check_joint_rate.py            # 10 s
  python3 tools/check_joint_rate.py --secs 20
"""
import argparse

import numpy as np
import rclpy
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import JointState

ARM = [f'joint_{i}' for i in range(1, 7)]


class Checker(Node):
    def __init__(self, secs):
        super().__init__('check_joint_rate')
        self.secs = secs
        self.t, self.q = [], []
        self.create_subscription(JointState, '/joint_states', self.cb, qos_profile_sensor_data)

    def cb(self, msg):
        idx = [msg.name.index(n) for n in ARM if n in msg.name]
        if len(idx) != len(ARM):
            return
        self.t.append(self.get_clock().now().nanoseconds * 1e-9)
        self.q.append([msg.position[i] for i in idx])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--secs', type=float, default=10.0)
    a = ap.parse_args()
    rclpy.init()
    node = Checker(a.secs)
    end = None
    print('waiting for /joint_states ...')
    try:
        while rclpy.ok():
            rclpy.spin_once(node, timeout_sec=0.1)
            if node.t and end is None:
                end = node.t[0] + a.secs
                print(f'receiving, measuring {a.secs:.0f} s ... move the arm')
            if end is not None and node.t and node.t[-1] >= end:
                break
    except (KeyboardInterrupt, rclpy.executors.ExternalShutdownException):
        pass
    t, q = np.array(node.t), np.array(node.q)
    node.destroy_node()
    if rclpy.ok():
        rclpy.shutdown()
    if len(t) < 3:
        print('not enough /joint_states messages')
        return
    dur = t[-1] - t[0]
    changed = np.any(np.abs(np.diff(q, axis=0)) > 1e-7, axis=1)
    gaps = np.diff(t) * 1000
    tc = t[1:][changed]
    print(f'messages        : {len(t)} in {dur:.2f} s -> {len(t) / dur:.1f} Hz')
    print(f'new joint values: {changed.sum()} -> {changed.sum() / dur:.1f} Hz '
          f'({100 * (1 - changed.mean()):.1f} % repeated)')
    print(f'message gap ms  : median {np.median(gaps):.2f}, p99 {np.percentile(gaps, 99):.2f}, '
          f'max {gaps.max():.2f}')
    if len(tc) > 2:
        cg = np.diff(tc) * 1000
        print(f'new-value gap ms: median {np.median(cg):.2f}, p99 {np.percentile(cg, 99):.2f}, '
              f'max {cg.max():.2f}')


if __name__ == '__main__':
    main()

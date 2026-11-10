#!/usr/bin/env python3
"""Episode manager. Keys: s=start  e=end (success)  f=end (fail)  i=instruction  q=quit.
Publishes /episode/status (std_msgs/String, JSON) on every change and at 2 Hz."""
import json
import select
import sys
import termios
import tty

import rclpy
from rclpy.node import Node
from std_msgs.msg import String


class EpisodeManager(Node):
    def __init__(self):
        super().__init__('episode_manager')
        self.declare_parameter('instruction', '')
        self.instruction = str(self.get_parameter('instruction').value)
        self.episode = 0
        self.state = 'idle'          # idle | recording | success | fail
        self.pub = self.create_publisher(String, '/episode/status', 10)
        self.create_timer(0.5, self.publish)

    def publish(self):
        self.pub.publish(String(data=json.dumps({
            'episode': self.episode, 'state': self.state,
            'instruction': self.instruction,
            'stamp_ns': self.get_clock().now().nanoseconds})))

    def key(self, ch):
        if ch == 's' and self.state != 'recording':
            self.episode += 1
            self.state = 'recording'
        elif ch == 'e' and self.state == 'recording':
            self.state = 'success'
        elif ch == 'f' and self.state == 'recording':
            self.state = 'fail'
        else:
            return
        print(f'episode {self.episode}: {self.state}  | "{self.instruction}"')
        self.publish()


def main():
    rclpy.init()
    node = EpisodeManager()
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    print('s=start  e=end(success)  f=end(fail)  i=instruction  q=quit')
    try:
        tty.setcbreak(fd)
        while rclpy.ok():
            rclpy.spin_once(node, timeout_sec=0.05)
            if select.select([sys.stdin], [], [], 0)[0]:
                ch = sys.stdin.read(1)
                if ch in ('q', '\x03'):
                    break
                if ch == 'i':
                    termios.tcsetattr(fd, termios.TCSADRAIN, old)
                    node.instruction = input('instruction: ').strip()
                    tty.setcbreak(fd)
                    node.publish()
                else:
                    node.key(ch)
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()

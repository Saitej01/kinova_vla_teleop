#!/usr/bin/env python3
"""Episode manager. Keys: s=start  e=end (success)  f=end (fail)  d=discard (bad take, never converted)
h=robot to home  x=stop homing  i=instruction  q=quit.
Publishes /episode/status (std_msgs/String, JSON) on every change and at 2 Hz.
h only moves the robot home (clutch must be off); it does not change the episode (see go_home.py).
Warns when no ros2 bag recorder is subscribed to /episode/status (nothing would be saved)."""
import json
import select
import sys
import termios
import tty

import rclpy
from rclpy.node import Node
from std_msgs.msg import String

from omega_teleop.go_home import HomeSequence


class EpisodeManager(Node):
    def __init__(self):
        super().__init__('episode_manager')
        self.declare_parameter('instruction', '')
        self.instruction = str(self.get_parameter('instruction').value)
        self.episode = 0
        self.state = 'idle'          # idle | recording | success | fail | discard
        self.pub = self.create_publisher(String, '/episode/status', 10)
        self.create_timer(0.5, self.publish)
        self.create_timer(3.0, self.check_recorder)
        self.recorder_seen = None    # None = not checked yet
        self.home = HomeSequence(self, log=print)

    def bag_recording(self):
        """True if a ros2 bag recorder is subscribed to /episode/status."""
        return any('rosbag2' in i.node_name or 'recorder' in i.node_name
                   for i in self.get_subscriptions_info_by_topic('/episode/status'))

    def check_recorder(self):
        rec = self.bag_recording()
        if not rec and (self.state == 'recording' or self.recorder_seen is not False):
            print('\n' + '!' * 70 + '\nWARNING: ros2 bag record is NOT running - nothing is being saved!\n'
                  'Start the bag (README 8.2) before pressing s.' +
                  (f'\nEpisode {self.episode} is in progress and is NOT being recorded.'
                   if self.state == 'recording' else '') + '\n' + '!' * 70)
        elif rec and self.recorder_seen is False:
            print('ros2 bag recorder detected - recording OK')
        self.recorder_seen = rec

    def publish(self):
        self.pub.publish(String(data=json.dumps({
            'episode': self.episode, 'state': self.state,
            'instruction': self.instruction,
            'stamp_ns': self.get_clock().now().nanoseconds})))

    def key(self, ch):
        if ch == 'h':                 # robot to home only; does not change the episode state
            self.home.start()
            return
        if ch == 'x':
            self.home.stop()
            return
        if ch == 's' and self.state != 'recording':
            self.episode += 1
            self.state = 'recording'
        elif ch == 'e' and self.state == 'recording':
            self.state = 'success'
        elif ch == 'f' and self.state == 'recording':
            self.state = 'fail'
        elif ch == 'd' and self.state == 'recording':
            self.state = 'discard'   # bad take: never converted (f = real failed attempt)
        else:
            return
        print(f'episode {self.episode}: {self.state}  | "{self.instruction}"')
        if self.state == 'recording' and not self.bag_recording():
            print('  WARNING: ros2 bag record is NOT running - this episode will NOT be saved! '
                  '(d to discard, start the bag, then s again)')
        self.publish()


def main():
    rclpy.init()
    node = EpisodeManager()
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    print('s=start  e=end(success)  f=end(fail)  d=discard  h=home  x=stop homing  i=instruction  q=quit')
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

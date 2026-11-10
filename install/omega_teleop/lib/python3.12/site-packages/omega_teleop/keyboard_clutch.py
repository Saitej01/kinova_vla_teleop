#!/usr/bin/env python3
"""SPACE toggles the teleop clutch (engage / freeze). q quits."""
import select
import sys
import termios
import tty

import rclpy
from rclpy.node import Node
from std_srvs.srv import Trigger


def main():
    rclpy.init()
    node = Node('keyboard_clutch')
    cli = node.create_client(Trigger, '/omega_teleop/toggle_clutch')
    print('SPACE = toggle clutch, q = quit')
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        while rclpy.ok():
            rclpy.spin_once(node, timeout_sec=0.05)
            if select.select([sys.stdin], [], [], 0)[0]:
                ch = sys.stdin.read(1)
                if ch == ' ':
                    if not cli.service_is_ready():
                        print('teleop service not available')
                        continue
                    fut = cli.call_async(Trigger.Request())
                    rclpy.spin_until_future_complete(node, fut, timeout_sec=1.0)
                    res = fut.result()
                    print('->', res.message if res else 'no response')
                elif ch in ('q', '\x03'):
                    break
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Connects to the Omega.7 TCP server (port 5005), prints and publishes its stream.

Line format from the server: x,y,z,rx,ry,rz,button
  x,y,z    position in metres
  rx,ry,rz orientation values in radians (raw dhdGetOrientationRad output)
  button   0/1 (the gripper acts as a button)
"""
import socket
import threading

import rclpy
from rclpy.node import Node
from std_msgs.msg import Bool, Float64MultiArray


class OmegaTcpReader(Node):
    def __init__(self):
        super().__init__('omega_tcp_reader')
        self.declare_parameter('host', 'localhost')
        self.declare_parameter('port', 5005)
        self.declare_parameter('print_period', 0.2)  # seconds between printed lines

        self.raw_pub = self.create_publisher(Float64MultiArray, '/omega/raw', 10)
        self.btn_pub = self.create_publisher(Bool, '/omega/button', 10)

        self._stop = threading.Event()
        self._count = 0
        self._bad = 0
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    def _reader(self):
        host = self.get_parameter('host').value
        port = int(self.get_parameter('port').value)
        while not self._stop.is_set():
            try:
                sock = socket.create_connection((host, port), timeout=2.0)
            except OSError as e:
                self.get_logger().warn(
                    f'Cannot connect to {host}:{port} ({e}). Is the Omega server running? Retrying...')
                self._stop.wait(1.0)
                continue

            self.get_logger().info(f'Connected to Omega server at {host}:{port}')
            sock.settimeout(1.0)
            buf = ''
            try:
                while not self._stop.is_set():
                    try:
                        data = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not data:
                        self.get_logger().warn('Server closed the connection')
                        break
                    buf += data.decode('ascii', errors='ignore')
                    while '\n' in buf:
                        line, buf = buf.split('\n', 1)
                        self._handle(line)
            finally:
                sock.close()
            self._stop.wait(1.0)

    def _handle(self, line):
        try:
            v = [float(s) for s in line.strip().split(',')]
        except ValueError:
            self._bad += 1
            return
        if len(v) not in (6, 7):
            self._bad += 1
            return

        self._count += 1
        button = int(v[6]) if len(v) == 7 else 0

        self.raw_pub.publish(Float64MultiArray(data=v[:6]))
        self.btn_pub.publish(Bool(data=bool(button)))

        period = float(self.get_parameter('print_period').value)
        self.get_logger().info(
            f'pos[m] x={v[0]:+.4f} y={v[1]:+.4f} z={v[2]:+.4f} | '
            f'rot[rad] rx={v[3]:+.3f} ry={v[4]:+.3f} rz={v[5]:+.3f} | '
            f'button={button} | lines={self._count} bad={self._bad}',
            throttle_duration_sec=period)

    def stop(self):
        self._stop.set()


def main():
    rclpy.init()
    node = OmegaTcpReader()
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

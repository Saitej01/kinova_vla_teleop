#!/usr/bin/env python3
"""Reads the Omega.7 TCP stream (port 5005), prints it and publishes ROS 2 topics.

Line formats from the server:
  old: x,y,z,rx,ry,rz,button                                (7 values)
  new: x,y,z,rx,ry,rz,button,R00,R01,R02,R10,...,R22         (16 values, row-major rotation matrix)
Publishes:
  /omega/raw     Float64MultiArray [x,y,z,rx,ry,rz]
  /omega/button  Bool
  /omega/pose    PoseStamped (position [m] + quaternion from the rotation matrix; new server only)
"""
import socket
import threading

import numpy as np
import rclpy
from geometry_msgs.msg import PoseStamped
from rclpy.node import Node
from scipy.spatial.transform import Rotation
from std_msgs.msg import Float64, Float64MultiArray
# from std_msgs.msg import Bool, Float64, Float64MultiArray


class OmegaTcpReader(Node):
    def __init__(self):
        super().__init__('omega_tcp_reader')
        self.declare_parameter('host', 'localhost')
        self.declare_parameter('port', 5005)
        self.declare_parameter('print_period', 0.2)

        self.raw_pub = self.create_publisher(Float64MultiArray, '/omega/raw', 10)
        # self.btn_pub = self.create_publisher(Bool, '/omega/button', 10)
        self.pose_pub = self.create_publisher(PoseStamped, '/omega/pose', 10)
        self.grip_pub = self.create_publisher(Float64, '/omega/gripper', 10)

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

    # def _handle(self, line):
    #     try:
    #         v = [float(s) for s in line.strip().split(',')]
    #     except ValueError:
    #         self._bad += 1
    #         return
    #     if len(v) not in (6, 16):
    #         self._bad += 1
    #         return

    #     self._count += 1
    #     button = int(v[6])
    #     self.raw_pub.publish(Float64MultiArray(data=v[:6]))
    #     # self.btn_pub.publish(Bool(data=bool(button)))

    #     qtxt = ''
    #     if len(v) >= 16:
    #         R = np.array(v[7:16]).reshape(3, 3)
    #         q = Rotation.from_matrix(R).as_quat()      # x, y, z, w
    #         msg = PoseStamped()
    #         msg.header.stamp = self.get_clock().now().to_msg()
    #         msg.header.frame_id = 'omega_base'
    #         msg.pose.position.x = v[0]
    #         msg.pose.position.y = v[1]
    #         msg.pose.position.z = v[2]
    #         msg.pose.orientation.x = float(q[0])
    #         msg.pose.orientation.y = float(q[1])
    #         msg.pose.orientation.z = float(q[2])
    #         msg.pose.orientation.w = float(q[3])
    #         self.pose_pub.publish(msg)
    #         if len(v) == 17:
    #             self.grip_pub.publish(Float64(data=v[16]))
    #         qtxt = f' | quat=({q[0]:+.3f},{q[1]:+.3f},{q[2]:+.3f},{q[3]:+.3f})'

    #     self.get_logger().info(
    #         f'pos[m] x={v[0]:+.4f} y={v[1]:+.4f} z={v[2]:+.4f} | '
    #         f'rot[rad] rx={v[3]:+.3f} ry={v[4]:+.3f} rz={v[5]:+.3f} | button={button}{qtxt} | gripper={v[16] if len(v) == 17 else "N/A"} | '
    #         f'lines={self._count} bad={self._bad}',
    #         throttle_duration_sec=float(self.get_parameter('print_period').value))
    def _handle(self, line):
        try:
            v = [float(s) for s in line.strip().split(',')]
        except ValueError:
            self._bad += 1
            return
        if len(v) != 16:          # x,y,z, rx,ry,rz, R(9), gripper
            self._bad += 1
            return

        self._count += 1
        self.raw_pub.publish(Float64MultiArray(data=v[:6]))

        R = np.array(v[6:15]).reshape(3, 3)
        q = Rotation.from_matrix(R).as_quat()      # x, y, z, w
        msg = PoseStamped()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.header.frame_id = 'omega_base'
        msg.pose.position.x = v[0]
        msg.pose.position.y = v[1]
        msg.pose.position.z = v[2]
        msg.pose.orientation.x = float(q[0])
        msg.pose.orientation.y = float(q[1])
        msg.pose.orientation.z = float(q[2])
        msg.pose.orientation.w = float(q[3])
        self.pose_pub.publish(msg)
        self.grip_pub.publish(Float64(data=v[15]))

        self.get_logger().info(
            f'pos[m] x={v[0]:+.4f} y={v[1]:+.4f} z={v[2]:+.4f} | '
            f'rot[rad] rx={v[3]:+.3f} ry={v[4]:+.3f} rz={v[5]:+.3f} | '
            f'grip={v[15]:+.3f} | lines={self._count} bad={self._bad}',
            throttle_duration_sec=float(self.get_parameter('print_period').value))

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

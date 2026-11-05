#!/usr/bin/env python3
"""
Omega.7 ROS interface (TCP bridge).

Receives pose + button from Omega.7 C++ server over TCP, publishes to ROS.
Receives force commands from ROS, sends to Omega.7 over TCP.

Force input sources (prioritized):
  1. /omega/force_feedback  (WrenchStamped) — virtual spring from teleop node
  2. /contact_forces        (ContactsState) — Gazebo sim contact sensor

If both are active, /omega/force_feedback takes priority (most recent wins).
On real hardware, /contact_forces will have no publisher, so only the virtual
spring force is used — exactly what we want.
"""

import rospy
from gazebo_msgs.msg import ContactsState
from geometry_msgs.msg import PoseStamped, WrenchStamped
from std_msgs.msg import Header, Bool
import socket
import struct
import threading
import math
import numpy as np


class OmegaInterface:
    def __init__(self):
        self.sock = None
        self.pose_pub = None
        self.button_pub = None

        # Force state (shared between callbacks, sent over TCP)
        self.fx = 0.0
        self.fy = 0.0
        self.fz = 0.0
        self.force_lock = threading.Lock()

        # Track which source last updated force (for logging)
        self.force_source = "none"

        # --- Virtual spring force parameters ---
        # These are simpler than the Gazebo pipeline since the teleop
        # node already computes the final force. We just pass it through
        # with optional safety clamping.
        self.max_force = 3.0        # N — Omega 7 continuous force limit ~3.3N/axis
        self.deadband = 0.05        # N — ignore tiny forces (reduce buzzing)
        self.force_scale = 0.4      # Global attenuation (0.0–1.0), overridden by ~force_scale param

        # --- Gazebo contact force parameters (kept for sim compatibility) ---
        self.gazebo_k = 800.0       # N/m (stiffness) — unused in virtual spring mode
        self.gazebo_b = 100.0       # N·s/m (damping)
        self.gazebo_alpha = 0.2     # EMA smoothing
        self.gazebo_fx = 0.0
        self.gazebo_fy = 0.0
        self.gazebo_fz = 0.0

        self.connect_to_omega()

    def connect_to_omega(self):
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.connect(('localhost', 5005))
            rospy.loginfo("Connected to Omega.7 server")
        except Exception as e:
            rospy.logerr(f"Failed to connect: {e}")
            return False
        return True

    # ------------------------------------------------------------------
    # Force callback: VIRTUAL SPRING (from teleop node)
    # ------------------------------------------------------------------

    def virtual_spring_force_callback(self, msg):
        """
        Receive pre-computed virtual spring force from the teleop node.
        The teleop node publishes:
            f_haptic = -force_scale * k_vir * (x_target - x_slave)
        
        Sign convention: the teleop node already negates the force so it
        opposes the operator's motion. We pass it through directly.
        """
        if not self.sock:
            return

        fx = msg.wrench.force.x
        fy = msg.wrench.force.y
        fz = msg.wrench.force.z

        # Safety clamp
        vec = np.array([fx, fy, fz])
        vec *= self.force_scale
        mag = np.linalg.norm(vec)
        if mag > self.max_force:
            vec *= self.max_force / mag
        if mag < self.deadband:
            vec[:] = 0.0

        out = (float(vec[0]), float(vec[1]), float(vec[2]))

        with self.force_lock:
            self.fx, self.fy, self.fz = out
            self.force_source = "virtual_spring"

        try:
            self.sock.send(struct.pack('fff', *out))
            rospy.loginfo_throttle(1.0, f"[VirtualSpring] force: ({out[0]:.3f}, {out[1]:.3f}, {out[2]:.3f})")
        except Exception as e:
            rospy.logerr(f"Error sending force: {e}")

    # ------------------------------------------------------------------
    # Force callback: GAZEBO CONTACT (for simulation)
    # ------------------------------------------------------------------

    def gazebo_force_callback(self, msg):
        """
        Original Gazebo contact force pipeline. Only active in simulation.
        If virtual spring force is also active, this will interleave —
        but in practice on real hardware, /contact_forces has no publisher
        so this callback never fires.
        """
        if not self.sock:
            return

        f_world = np.zeros(3)
        normals = []

        for state in msg.states:
            f_world += np.array([state.total_wrench.force.x,
                                 state.total_wrench.force.y,
                                 state.total_wrench.force.z])
            for n in state.contact_normals:
                normals.append(np.array([n.x, n.y, n.z]))

        if len(normals) == 0:
            out = (0.0, 0.0, 0.0)
        else:
            n = np.mean(normals, axis=0)
            n_norm = np.linalg.norm(n)
            if n_norm > 1e-6:
                n = n / n_norm
            else:
                n = np.array([0.0, 0.0, 1.0])

            f_n = float(np.dot(f_world, n))
            f_cmd = f_n * n

            self.gazebo_fx = self.gazebo_alpha * f_cmd[0] + (1 - self.gazebo_alpha) * self.gazebo_fx
            self.gazebo_fy = self.gazebo_alpha * f_cmd[1] + (1 - self.gazebo_alpha) * self.gazebo_fy
            self.gazebo_fz = self.gazebo_alpha * f_cmd[2] + (1 - self.gazebo_alpha) * self.gazebo_fz

            vec = np.array([self.gazebo_fx, self.gazebo_fy, self.gazebo_fz])
            vec *= self.force_scale
            m = np.linalg.norm(vec)
            if m > self.max_force:
                vec *= self.max_force / m
            if np.all(np.abs(vec) < self.deadband):
                vec[:] = 0.0

            out = (float(vec[0]), float(vec[1]), float(vec[2]))

        with self.force_lock:
            self.fx, self.fy, self.fz = out
            self.force_source = "gazebo"

        try:
            self.sock.send(struct.pack('fff', *out))
            rospy.loginfo_throttle(0.5, f"[Gazebo] force: ({out[0]:.3f}, {out[1]:.3f}, {out[2]:.3f})")
        except Exception as e:
            rospy.logerr(f"Error sending force: {e}")

    # ------------------------------------------------------------------
    # Pose receiver (unchanged)
    # ------------------------------------------------------------------

    def pose_receiver_thread(self):
        """Continuously receive pose data from Omega.7"""
        buf = ""
        while not rospy.is_shutdown():
            try:
                data = self.sock.recv(1024).decode('utf-8')
                if not data:
                    break
                buf += data
                while '\n' in buf:
                    line, buf = buf.split('\n', 1)
                    self.parse_and_publish_pose(line)
            except socket.timeout:
                continue
            except Exception as e:
                rospy.logerr(f"Pose receive error: {e}")
                break

    def parse_and_publish_pose(self, line):
        try:
            values = [float(x) for x in line.strip().split(',')]
            if len(values) not in (6, 7):
                return

            x, y, z, rx, ry, rz = values[:6]

            msg = PoseStamped()
            msg.header = Header()
            msg.header.stamp = rospy.Time.now()
            msg.header.frame_id = "omega_frame"
            msg.pose.position.x = x
            msg.pose.position.y = y
            msg.pose.position.z = z
            msg.pose.orientation.x = rx
            msg.pose.orientation.y = ry
            msg.pose.orientation.z = rz
            msg.pose.orientation.w = 1.0
            self.pose_pub.publish(msg)

            if len(values) == 7:
                button_val = int(values[6])
                button_msg = Bool()
                button_msg.data = bool(button_val)
                self.button_pub.publish(button_msg)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Main
    # ------------------------------------------------------------------

    def run(self):
        rospy.init_node('omega_interface', anonymous=True)

        # Tunable force scaling — adjust at launch:
        #   rosrun <pkg> force_data2.py _force_scale:=0.3
        self.force_scale = rospy.get_param("~force_scale", self.force_scale)

        # Publishers
        self.pose_pub = rospy.Publisher('/omega/pose', PoseStamped, queue_size=10)
        self.button_pub = rospy.Publisher('/omega/button', Bool, queue_size=10)

        # Force subscribers — both can coexist; whichever publishes gets sent.
        # In MMT mode the renderer publishes /omega/force_feedback and the raw
        # Gazebo contact path MUST be off (it's the delayed reflection we replace).
        # Set _use_gazebo_contact:=true only for the raw-reflection A/B baseline.
        self.use_gazebo_contact = rospy.get_param("~use_gazebo_contact", False)

        rospy.Subscriber('/omega/force_feedback', WrenchStamped,
                         self.virtual_spring_force_callback)
        if self.use_gazebo_contact:
            rospy.logwarn("RAW Gazebo contact path ENABLED (baseline mode) — "
                          "do not run the MMT renderer at the same time")
            rospy.Subscriber('/contact_forces', ContactsState,
                             self.gazebo_force_callback)
        else:
            rospy.loginfo("Raw Gazebo contact path DISABLED (MMT mode) — "
                          "force comes from /omega/force_feedback only")

        rospy.loginfo("=== Omega Interface ===")
        rospy.loginfo("  Force sources:")
        rospy.loginfo("    /omega/force_feedback (WrenchStamped) — virtual spring teleop")
        rospy.loginfo("    /contact_forces (ContactsState) — Gazebo sim")
        rospy.loginfo("  Pose output: /omega/pose")
        rospy.loginfo("  Button output: /omega/button")
        rospy.loginfo(f"  Force scale: {self.force_scale:.2f} (set ~force_scale to adjust)")

        # Set socket timeout
        self.sock.settimeout(0.01)

        # Start pose receiver thread
        pose_thread = threading.Thread(target=self.pose_receiver_thread)
        pose_thread.daemon = True
        pose_thread.start()

        try:
            rospy.spin()
        except KeyboardInterrupt:
            pass
        finally:
            # Zero forces on shutdown
            if self.sock:
                try:
                    self.sock.send(struct.pack('fff', 0.0, 0.0, 0.0))
                except Exception:
                    pass
                self.sock.close()


if __name__ == '__main__':
    interface = OmegaInterface()
    interface.run()
#!/usr/bin/env python3
"""
Omega.7 -> Kinova Gen3 Lite teleop using Cartesian VELOCITY control.

Uses /my_gen3_lite/in/cartesian_velocity (kortex_driver/TwistCommand)
for real-time streaming — no trajectory goals, no IK needed.

Key differences from trajectory version:
- Robot stops immediately when no commands sent (safer)
- Kortex firmware handles IK internally
- No "goal already active" conflicts at 20Hz
- All logging, clutch, gripper, EMA, PD logic preserved

State for GAIL (22D):
  - EE position relative to object (3D)
  - EE velocity (3D)
  - Distance to object (1D)
  - Gripper state (1D: 0=open, 1=closed)
  - Joint positions (6D)
  - Joint velocities (6D)
  - Phase indicator (1D: 0=reaching, 1=grasping, 2=lifting)
  - Success flag (1D)
"""

import rospy
import numpy as np
import time
import csv
import os
from geometry_msgs.msg import PoseStamped
from sensor_msgs.msg import JointState
from std_msgs.msg import Bool
import moveit_commander

# Kortex
from kortex_driver.srv import SendGripperCommand, SendGripperCommandRequest
from kortex_driver.msg import GripperMode, Finger, TwistCommand

# Optional: Gazebo object tracking (only in simulation)
try:
    from gazebo_msgs.msg import ModelStates
    HAS_GAZEBO = True
except ImportError:
    HAS_GAZEBO = False


class OmegaTeleopVelocity:
    def __init__(self):
        self._gripper_is_closed = False

        rospy.init_node("omega_teleop_gail", anonymous=True)

        # --- Robot setup (MoveIt for reading state only) ---
        moveit_commander.roscpp_initialize([])
        self.group = moveit_commander.MoveGroupCommander(
            "arm",
            robot_description="/my_gen3_lite/robot_description",
            ns="/my_gen3_lite"
        )
        self.joint_names = self.group.get_active_joints()

        # --- Velocity command publisher (the key change!) ---
        self.twist_pub = rospy.Publisher(
            "/my_gen3_lite/in/cartesian_velocity",
            TwistCommand,
            queue_size=1
        )

        # Gripper service
        rospy.wait_for_service("/my_gen3_lite/base/send_gripper_command")
        self.send_gripper_command = rospy.ServiceProxy(
            "/my_gen3_lite/base/send_gripper_command", SendGripperCommand
        )

        # --- Parameters ---
        self.rate = rospy.Rate(20)
        self.dt = 1.0 / 20.0
        self.position_scale = 1.5
        self.vel_scale = 3.0  # multiplier on hand velocity → robot velocity (tune this)

        # --- Safety limits ---
        self.max_linear_vel = 0.10   # m/s — start conservative, increase later
        self.max_angular_vel = 0.5   # rad/s
        self.ramp_up_duration = 1.0  # seconds to ramp from 0 to full speed
        self.ramp_up_start = None

        # --- State tracking ---
        self.omega_pose = None
        self.omega_anchor = None
        self.kinova_anchor = None
        self.is_clutched = False
        self.post_anchor_freeze_until = 0.0

        # Joint state tracking
        self.current_joint_pos = None
        self.prev_joint_pos = None
        self.current_joint_vel = None

        # EMA filtering
        self.alpha = 0.25
        self.ema_dx = self.ema_dy = self.ema_dz = 0.0
        self.prev_dx = self.prev_dy = self.prev_dz = 0.0

        # EE state tracking
        self.prev_ee_pos = None
        self.prev_ee_time = None
        self.ee_vel = np.zeros(3)

        # --- Object tracking ---
        self.cube_name = "red_cube_05"
        self.cube_pose = None
        self.cube_grasped = False
        self.initial_cube_height = None

        # --- Phase tracking ---
        self.phase = 0
        self.grasp_threshold = 0.05
        self.lift_threshold = 0.1

        # --- Demo recording ---
        self.is_recording = False
        self.csv_file = None
        self.csv_writer = None
        self.demo_dir = "/home/samiran/teleop_logs/demos_v2"
        os.makedirs(self.demo_dir, exist_ok=True)

        # --- Button handling ---
        self.last_button_state = None
        self.last_press_time = 0.0
        self.double_click_timeout = 0.4
        self.waiting_for_second_click = False
        self.click_count = 0

        # --- Subscribers ---
        rospy.Subscriber("/omega/pose", PoseStamped, self.omega_cb)
        rospy.Subscriber("/omega/button", Bool, self.button_cb)
        rospy.Subscriber("/my_gen3_lite/joint_states", JointState, self.joint_state_cb)

        # Gazebo-only object tracking
        if HAS_GAZEBO:
            try:
                rospy.wait_for_message("/gazebo/model_states", ModelStates, timeout=2.0)
                rospy.Subscriber("/gazebo/model_states", ModelStates, self.model_states_cb)
                rospy.loginfo("📦 Gazebo model tracking enabled")
            except rospy.ROSException:
                rospy.loginfo("📦 No Gazebo — object tracking disabled (real hardware mode)")

        # Stop robot on shutdown
        rospy.on_shutdown(self.stop_robot)

        rospy.loginfo("✅ Omega teleop (VELOCITY mode) initialized.")
        rospy.loginfo(f"   Vel scale:       {self.vel_scale}")
        rospy.loginfo(f"   Max linear vel:  {self.max_linear_vel} m/s")
        rospy.loginfo(f"   Max angular vel: {self.max_angular_vel} rad/s")
        rospy.loginfo(f"   Ramp-up time:    {self.ramp_up_duration} s")

    # ------------------------------------------------------------------
    # Velocity command helpers
    # ------------------------------------------------------------------

    def send_twist(self, vx, vy, vz, wx=0.0, wy=0.0, wz=0.0):
        """Send a cartesian velocity command to the robot with safety limits."""
        # Apply velocity cap
        linear = np.array([vx, vy, vz], dtype=float)
        linear_mag = np.linalg.norm(linear)
        if linear_mag > self.max_linear_vel:
            linear = linear * (self.max_linear_vel / linear_mag)

        angular = np.array([wx, wy, wz], dtype=float)
        angular_mag = np.linalg.norm(angular)
        if angular_mag > self.max_angular_vel:
            angular = angular * (self.max_angular_vel / angular_mag)

        # Apply ramp-up factor
        if self.ramp_up_start is not None:
            elapsed = rospy.get_time() - self.ramp_up_start
            ramp = min(1.0, elapsed / self.ramp_up_duration)
            linear *= ramp
            angular *= ramp

        msg = TwistCommand()
        msg.twist.linear_x = float(linear[0])
        msg.twist.linear_y = float(linear[1])
        msg.twist.linear_z = float(linear[2])
        msg.twist.angular_x = float(angular[0])
        msg.twist.angular_y = float(angular[1])
        msg.twist.angular_z = float(angular[2])
        # reference_frame 0 = mixed (base for linear, tool for angular)
        msg.reference_frame = 0
        self.twist_pub.publish(msg)

    def stop_robot(self):
        """Send zero velocity — robot stops immediately."""
        rospy.loginfo("🛑 Stopping robot (zero velocity)")
        self.send_twist(0, 0, 0)

    # ------------------------------------------------------------------
    # Callbacks
    # ------------------------------------------------------------------

    def omega_cb(self, msg):
        self.omega_pose = msg.pose

    def joint_state_cb(self, msg):
        positions = []
        velocities = []
        for name in self.joint_names:
            if name in msg.name:
                idx = msg.name.index(name)
                positions.append(msg.position[idx])
                velocities.append(msg.velocity[idx] if len(msg.velocity) > idx else 0.0)

        if len(positions) == 6:
            self.current_joint_pos = np.array(positions)
            self.current_joint_vel = np.array(velocities)

            if self.prev_joint_pos is not None and np.allclose(self.current_joint_vel, 0):
                self.current_joint_vel = (self.current_joint_pos - self.prev_joint_pos) / self.dt

            self.prev_joint_pos = self.current_joint_pos.copy()

    def model_states_cb(self, msg):
        if self.cube_name in msg.name:
            idx = msg.name.index(self.cube_name)
            self.cube_pose = msg.pose[idx]
            if self.initial_cube_height is None and self.cube_pose:
                self.initial_cube_height = self.cube_pose.position.z

    def button_cb(self, msg: Bool):
        current_time = rospy.get_time()
        if not msg.data:
            self.last_button_state = msg.data
            return
        if self.last_button_state == msg.data:
            return
        self.last_button_state = msg.data

        if not self.waiting_for_second_click:
            self.waiting_for_second_click = True
            self.click_count = 1
            self.last_press_time = current_time
            rospy.Timer(
                rospy.Duration(self.double_click_timeout),
                self.handle_clicks,
                oneshot=True
            )
            return

        if (current_time - self.last_press_time) < self.double_click_timeout:
            self.click_count += 1
            self.last_press_time = current_time

    def handle_clicks(self, event):
        if not self.waiting_for_second_click:
            return
        if self.click_count == 1:
            self.toggle_gripper()
        elif self.click_count == 2:
            self.toggle_clutch()
        elif self.click_count >= 3:
            self.toggle_recording()
        self.waiting_for_second_click = False
        self.click_count = 0

    # ------------------------------------------------------------------
    # Controls
    # ------------------------------------------------------------------

    def toggle_gripper(self):
        try:
            req = SendGripperCommandRequest()
            req.input.mode = GripperMode.GRIPPER_POSITION
            finger = Finger()
            finger.finger_identifier = 0
            finger.value = 0.9 if not self._gripper_is_closed else 0.0
            self._gripper_is_closed = not self._gripper_is_closed
            req.input.gripper.finger.append(finger)
            self.send_gripper_command(req)
            rospy.loginfo(f"🖐️  Gripper: {'CLOSED' if self._gripper_is_closed else 'OPEN'}")
        except rospy.ServiceException as e:
            rospy.logerr(e)

    def toggle_clutch(self):
        self.is_clutched = not self.is_clutched
        if self.is_clutched:
            self.stop_robot()
            rospy.loginfo("🚫 CLUTCH ENGAGED — Robot frozen")
        else:
            self.reset_filters()
            self.omega_anchor = self.omega_pose
            self.kinova_anchor = self.group.get_current_pose().pose
            self.post_anchor_freeze_until = rospy.get_time() + 0.3
            self.ramp_up_start = rospy.get_time()  # smooth ramp after unclutch
            rospy.loginfo("🎯 CLUTCH RELEASED — New anchors set")

    def toggle_recording(self):
        if not self.is_recording:
            fname = f"demo_{int(time.time())}.csv"
            path = os.path.join(self.demo_dir, fname)
            self.csv_file = open(path, "w", newline="")
            self.csv_writer = csv.writer(self.csv_file)

            self.csv_writer.writerow([
                "time",
                # Learning state (22D)
                "ee_rel_x", "ee_rel_y", "ee_rel_z",
                "ee_vx", "ee_vy", "ee_vz",
                "dist_to_obj",
                "gripper_state",
                "j1", "j2", "j3", "j4", "j5", "j6",
                "dj1", "dj2", "dj3", "dj4", "dj5", "dj6",
                "phase",
                "success",
                # Learning actions
                "act_ee_vx", "act_ee_vy", "act_ee_vz",
                "act_dj1", "act_dj2", "act_dj3", "act_dj4", "act_dj5", "act_dj6",
                "act_ee_dx", "act_ee_dy", "act_ee_dz",
                # Auxiliary
                "ee_x", "ee_y", "ee_z",
                "obj_x", "obj_y", "obj_z",
                "omega_x", "omega_y", "omega_z",
            ])

            self.t0 = time.time()
            self.is_recording = True
            self.phase = 0
            self.initial_cube_height = self.cube_pose.position.z if self.cube_pose else 0.0
            rospy.loginfo(f"🔴 DEMO RECORDING STARTED → {path}")
        else:
            if self.csv_file:
                self.csv_file.close()
            self.csv_file = None
            self.csv_writer = None
            self.is_recording = False
            self.phase = 0
            rospy.loginfo("🟢 DEMO RECORDING STOPPED")

    # ------------------------------------------------------------------
    # Helpers (unchanged from original)
    # ------------------------------------------------------------------

    def reset_filters(self):
        self.ema_dx = self.ema_dy = self.ema_dz = 0.0
        self.prev_dx = self.prev_dy = self.prev_dz = 0.0
        self.prev_ee_pos = None
        self.prev_ee_time = None
        self.ee_vel = np.zeros(3)

    def compute_ee_velocity(self, ee_pos):
        current_time = rospy.get_time()
        if self.prev_ee_pos is None or self.prev_ee_time is None:
            self.prev_ee_pos = np.array(ee_pos)
            self.prev_ee_time = current_time
            return np.zeros(3)
        dt = current_time - self.prev_ee_time
        if dt < 1e-6:
            return self.ee_vel
        velocity = (np.array(ee_pos) - self.prev_ee_pos) / dt
        self.ee_vel = 0.3 * velocity + 0.7 * self.ee_vel
        self.prev_ee_pos = np.array(ee_pos)
        self.prev_ee_time = current_time
        return self.ee_vel

    def compute_distance_to_object(self, ee_pos):
        if self.cube_pose is None:
            return 999.0
        obj_pos = np.array([
            self.cube_pose.position.x,
            self.cube_pose.position.y,
            self.cube_pose.position.z
        ])
        return np.linalg.norm(np.array(ee_pos) - obj_pos)

    def update_phase(self, dist_to_obj):
        if self.phase == 0:
            if dist_to_obj < self.grasp_threshold:
                self.phase = 1
                rospy.loginfo("📍 Phase: REACHING → GRASPING")
        elif self.phase == 1:
            if self._gripper_is_closed:
                self.phase = 2
                rospy.loginfo("🤏 Phase: GRASPING → LIFTING")
        elif self.phase == 2:
            if self.cube_pose and self.initial_cube_height:
                lift_height = self.cube_pose.position.z - self.initial_cube_height
                if lift_height > self.lift_threshold:
                    rospy.loginfo(f"🎉 SUCCESS! Lifted {lift_height:.3f}m")

    def check_success(self):
        if self.cube_pose is None or self.initial_cube_height is None:
            return False
        lift_height = self.cube_pose.position.z - self.initial_cube_height
        return self._gripper_is_closed and lift_height > self.lift_threshold

    def log_row(self, cmd_vel, prev_ee_pos, new_ee_pos):
        if not self.is_recording or self.csv_writer is None:
            return

        t = time.time() - self.t0

        ee = self.group.get_current_pose().pose
        ee_pos = np.array([ee.position.x, ee.position.y, ee.position.z])
        ee_vel = self.compute_ee_velocity(ee_pos)

        if self.cube_pose:
            obj_pos = np.array([
                self.cube_pose.position.x,
                self.cube_pose.position.y,
                self.cube_pose.position.z
            ])
            ee_rel = obj_pos - ee_pos
        else:
            obj_pos = np.zeros(3)
            ee_rel = np.zeros(3)

        dist = self.compute_distance_to_object(ee_pos)
        self.update_phase(dist)

        if self.current_joint_pos is None or self.current_joint_vel is None:
            return

        joint_pos = self.current_joint_pos
        joint_vel = self.current_joint_vel
        act_ee_vel = np.array(cmd_vel)
        act_joint_vel = joint_vel
        act_ee_delta = new_ee_pos - prev_ee_pos if prev_ee_pos is not None else np.zeros(3)
        success = 1 if self.check_success() else 0

        self.csv_writer.writerow([
            t,
            *ee_rel, *ee_vel, dist,
            1 if self._gripper_is_closed else 0,
            *joint_pos, *joint_vel,
            self.phase, success,
            *act_ee_vel, *act_joint_vel, *act_ee_delta,
            *ee_pos, *obj_pos,
            self.omega_pose.position.x if self.omega_pose else 0,
            self.omega_pose.position.y if self.omega_pose else 0,
            self.omega_pose.position.z if self.omega_pose else 0,
        ])

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def run(self):
        rospy.loginfo("⏳ Waiting for Omega device...")
        while self.omega_pose is None and not rospy.is_shutdown():
            self.rate.sleep()

        rospy.loginfo("🔄 Omega detected, initializing anchors...")
        rospy.sleep(0.3)

        self.omega_anchor = self.omega_pose
        self.kinova_anchor = self.group.get_current_pose().pose
        self.ramp_up_start = rospy.get_time()

        prev_ee_pos = None

        rospy.loginfo("🚀 Teleop active! (velocity mode)")
        rospy.loginfo("   Single click  = gripper toggle")
        rospy.loginfo("   Double click  = clutch toggle")
        rospy.loginfo("   Triple click  = recording toggle")

        while not rospy.is_shutdown():
            # --- Clutched or freeze window: send zero velocity ---
            if self.is_clutched or rospy.get_time() < self.post_anchor_freeze_until:
                self.stop_robot()
                self.rate.sleep()
                continue

            # --- Compute desired motion ---
            dx = (self.omega_pose.position.x - self.omega_anchor.position.x) * self.position_scale
            dy = (self.omega_pose.position.y - self.omega_anchor.position.y) * self.position_scale
            dz = (self.omega_pose.position.z - self.omega_anchor.position.z) * self.position_scale

            self.ema_dx = self.alpha * dx + (1 - self.alpha) * self.ema_dx
            self.ema_dy = self.alpha * dy + (1 - self.alpha) * self.ema_dy
            self.ema_dz = self.alpha * dz + (1 - self.alpha) * self.ema_dz

            # Hand velocity = rate of change of smoothed displacement
            hand_vx = (self.ema_dx - self.prev_dx) / self.dt
            hand_vy = (self.ema_dy - self.prev_dy) / self.dt
            hand_vz = (self.ema_dz - self.prev_dz) / self.dt

            self.prev_dx, self.prev_dy, self.prev_dz = self.ema_dx, self.ema_dy, self.ema_dz

            # Velocity command: scale hand velocity directly
            # When hand stops moving, hand_v* → 0, so robot stops too
            cmd_vel = [
                self.vel_scale * hand_vx,
                self.vel_scale * hand_vy,
                self.vel_scale * hand_vz
            ]

            # --- Send as velocity command ---
            self.send_twist(cmd_vel[0], cmd_vel[1], cmd_vel[2])

            # --- Logging ---
            ee = self.group.get_current_pose().pose
            new_ee_pos = np.array([ee.position.x, ee.position.y, ee.position.z])
            self.log_row(cmd_vel, prev_ee_pos, new_ee_pos)
            prev_ee_pos = new_ee_pos

            self.rate.sleep()


if __name__ == "__main__":
    try:
        teleop = OmegaTeleopVelocity()
        teleop.run()
    except rospy.ROSInterruptException:
        pass
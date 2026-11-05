#!/usr/bin/env python3
"""
Teleop Demo Collector for Imitation Learning
----------------------------------------------
Based on baseline_teleop.py (CASE 2026). Modified for IL data collection:

  - Logs observation + action pairs compatible with SB3 / imitation library
  - Subscribes to Gazebo model states for peg & hole poses
  - Clutch segments are flagged (stripped during conversion, not during logging)
  - Force logged for evaluation only (not part of observation space)
  - Each run = one demo; mark success/fail at end via ROS param or terminal

Observation space (logged per timestep):
  joint_pos (6)  |  ee_xyz (3)  |  ee_quat (4)  |  peg_xyz (3)  |
  peg_quat (4)   |  hole_xyz (3) |  hole_quat (4)
  Total: 27 dims (converted to 18-dim for Gym: joints + ee_rpy + peg_xyz + hole_xyz)

Action space (logged per timestep):
  act_dx, act_dy, act_dz (EE delta from PD)  |  gripper_cmd (0.0=open, 0.9=closed)
  Total: 4 dims

Meta (not part of obs/act, used for filtering & bookkeeping):
  time  |  clutched  |  demo_id

Eval-only (logged but NOT part of observation):
  force_x, force_y, force_z  (from /omega/force_feedback)

Usage:
  rosrun <pkg> demo_teleop_il.py _peg_model:=peg _hole_model:=hole_block
  rosrun <pkg> demo_teleop_il.py _controller:=fixed _gain_level:=2

Author: Siddharth (modified from Samiran Datta's baseline_teleop.py)
"""

import rospy
import numpy as np
import csv
import os
import time
import json
import tf.transformations as tft
import moveit_commander

from geometry_msgs.msg import PoseStamped, WrenchStamped
from gazebo_msgs.msg import ModelStates
from trajectory_msgs.msg import JointTrajectory, JointTrajectoryPoint
from sensor_msgs.msg import JointState
from std_msgs.msg import Bool, Int32
from trac_ik_python.trac_ik import IK
from collections import deque
from target_pose_tap import TargetPoseTap

from kortex_driver.srv import SendGripperCommand, SendGripperCommandRequest
from kortex_driver.msg import GripperMode, Finger


# ==============================================================
# Gain Definitions (same as CASE 2026 controller)
# ==============================================================
GAIN_MAP = {
    0: (1.2, 0.03),   # Low  – stable contact
    1: (1.5, 0.05),   # Med  – approach / precision
    2: (1.8, 0.06),   # High – free-space
}


class DemoTeleopIL:
    def __init__(self):
        rospy.init_node("demo_teleop_il", anonymous=True)
        self.cmd_tap = TargetPoseTap()   # publishes /master/cmd_pose

        # --- Load URDF ---
        urdf_string = rospy.get_param("/my_gen3_lite/robot_description")

        # --- IK Solver ---
        self.ik_solver = IK("base_link", "tool_frame", urdf_string=urdf_string)

        # --- MoveIt Interface ---
        moveit_commander.roscpp_initialize([])
        self.group = moveit_commander.MoveGroupCommander(
            "arm",
            robot_description="/my_gen3_lite/robot_description",
            ns="/my_gen3_lite"
        )
        self.joint_names = self.group.get_active_joints()
        self.n_arm_joints = len(self.joint_names)

        # --- Trajectory Publisher ---
        self.pub = rospy.Publisher(
            "/my_gen3_lite/gen3_lite_joint_trajectory_controller/command",
            JointTrajectory, queue_size=1
        )

        # --- Gripper Service ---
        rospy.wait_for_service("/my_gen3_lite/base/send_gripper_command")
        self.send_gripper_command = rospy.ServiceProxy(
            "/my_gen3_lite/base/send_gripper_command", SendGripperCommand
        )

        # --- Control Parameters ---
        self.position_scale = rospy.get_param("~position_scale", 1.5)
        self.rate = rospy.Rate(20)
        self.dt = 0.05

        # ===========================================================
        # Controller (fixed gain for demo collection)
        # ===========================================================
        gain_level = rospy.get_param("~gain_level", 2)
        self.Kp, self.Kd = GAIN_MAP[gain_level]
        self.controller_label = f"fixed_c{gain_level}"
        rospy.loginfo(
            f"Demo collector: gain_level={gain_level}, "
            f"Kp={self.Kp}, Kd={self.Kd}"
        )

        # ===========================================================
        # Gazebo Model Names (for peg & hole pose tracking)
        # ===========================================================
        self.peg_model = rospy.get_param("~peg_model", "peg")
        self.hole_model = rospy.get_param("~hole_model", "hole_block")
        rospy.loginfo(
            f"Tracking Gazebo models: peg='{self.peg_model}', "
            f"hole='{self.hole_model}'"
        )

        # --- State Variables ---
        self.latest_force = np.zeros(3)
        self.latest_joints = np.zeros(self.n_arm_joints)
        self.omega_pose = None
        self.omega_anchor = None
        self.kinova_anchor = None
        self.is_clutched = False
        self.gripper_cmd = 0.9          # Kinova starts with gripper closed
        self._gripper_is_closed = True

        # Peg and hole poses from Gazebo
        self.peg_pos = np.zeros(3)
        self.peg_quat = np.array([0.0, 0.0, 0.0, 1.0])
        self.hole_pos = np.zeros(3)
        self.hole_quat = np.array([0.0, 0.0, 0.0, 1.0])
        self._gazebo_ready = False

        # --- EMA smoothing ---
        self.ema_dx = self.ema_dy = self.ema_dz = 0.0
        self.prev_dx = self.prev_dy = self.prev_dz = 0.0
        self.alpha = 0.3
        self.deadband = 0.002
        self.vel_clamp = 2.0

        # --- For motion features (threshold controller compat) ---
        self.prev_omega_pos = None
        self.prev_v_mag = 0.0
        self.prev_a_mag = 0.0
        self.vel_history = deque(maxlen=10)

        # --- Button logic ---
        self.last_button_state = None
        self.last_press_time = 0.0
        self.double_click_timeout = 0.4
        self.waiting_for_second_click = False

        # ===========================================================
        # Demo Management
        # ===========================================================
        self.log_dir = os.path.expanduser("~/il_demo_logs")
        os.makedirs(self.log_dir, exist_ok=True)

        # Find next demo number (check both .csv and _meta.json)
        existing = [
            f for f in os.listdir(self.log_dir)
            if f.startswith("demo_") and (
                f.endswith(".csv") or f.endswith("_meta.json")
            )
        ]
        if existing:
            nums = []
            for f in existing:
                try:
                    nums.append(int(f.split("_")[1]))
                except (ValueError, IndexError):
                    pass
            self.demo_id = max(nums) + 1 if nums else 0
        else:
            self.demo_id = 0

        self.demo_success = None  # Set at end of demo
        self.step_count = 0

        # --- CSV Setup ---
        # buffering=1 → line-buffered: each writerow hits OS immediately
        self.log_file = os.path.join(
            self.log_dir, f"demo_{self.demo_id:04d}.csv"
        )
        self.log_fp = open(self.log_file, "w", newline="", buffering=1)
        self.log_writer = csv.writer(self.log_fp)
        rospy.loginfo(f"CSV file created: {self.log_file}")

        # CSV Header
        # --- Observation columns ---
        obs_cols = []
        for i in range(self.n_arm_joints):
            obs_cols.append(f"joint_{i}")
        obs_cols += [
            "ee_x", "ee_y", "ee_z",
            "ee_qx", "ee_qy", "ee_qz", "ee_qw",
            "peg_x", "peg_y", "peg_z",
            "peg_qx", "peg_qy", "peg_qz", "peg_qw",
            "hole_x", "hole_y", "hole_z",
            "hole_qx", "hole_qy", "hole_qz", "hole_qw",
        ]
        # --- Action columns ---
        act_cols = ["act_dx", "act_dy", "act_dz", "gripper_cmd"]
        # --- Meta columns ---
        meta_cols = ["time", "step", "clutched", "demo_id"]
        # --- Eval-only columns (not part of obs/act) ---
        eval_cols = ["force_x", "force_y", "force_z"]

        self.log_writer.writerow(
            meta_cols + obs_cols + act_cols + eval_cols
        )
        rospy.loginfo(f"Demo #{self.demo_id} → {self.log_file}")

        # ===========================================================
        # Subscribers
        # ===========================================================
        rospy.Subscriber(
            "/omega/pose", PoseStamped, self.omega_cb
        )
        rospy.Subscriber(
            "/omega/button", Bool, self.button_cb
        )
        rospy.Subscriber(
            "/my_gen3_lite/joint_states", JointState, self.joint_cb
        )
        # Force: eval-only, correct topic
        rospy.Subscriber(
            "/omega/force_feedback", WrenchStamped, self.force_cb
        )
        # Gazebo model states for peg & hole
        rospy.Subscriber(
            "/gazebo/model_states", ModelStates, self.model_states_cb
        )

        self.gain_pub = rospy.Publisher(
            "/adaptive_pd_gains", Int32, queue_size=10
        )

        rospy.on_shutdown(self.on_shutdown)
        rospy.loginfo("Demo teleop IL collector initialized.")
        rospy.loginfo("  Single-click = gripper toggle")
        rospy.loginfo("  Double-click = clutch toggle")
        rospy.loginfo(
            "  On shutdown (Ctrl+C): demo marked & metadata saved"
        )

    # ===============================================================
    #                      ROS CALLBACKS
    # ===============================================================
    def joint_cb(self, msg):
        n = self.n_arm_joints
        if len(msg.position) >= n:
            self.latest_joints = np.array(msg.position[:n])

    def force_cb(self, msg):
        """Force feedback — logged for eval only, not in obs."""
        self.latest_force = np.array([
            msg.wrench.force.x,
            msg.wrench.force.y,
            msg.wrench.force.z,
        ])

    def model_states_cb(self, msg):
        """
        /gazebo/model_states publishes all model poses at sim rate.
        Extract peg and hole poses by name.
        """
        for i, name in enumerate(msg.name):
            if name == self.peg_model:
                p = msg.pose[i]
                self.peg_pos = np.array([
                    p.position.x, p.position.y, p.position.z
                ])
                self.peg_quat = np.array([
                    p.orientation.x, p.orientation.y,
                    p.orientation.z, p.orientation.w,
                ])
                self._gazebo_ready = True
            elif name == self.hole_model:
                p = msg.pose[i]
                self.hole_pos = np.array([
                    p.position.x, p.position.y, p.position.z
                ])
                self.hole_quat = np.array([
                    p.orientation.x, p.orientation.y,
                    p.orientation.z, p.orientation.w,
                ])

    def omega_cb(self, msg):
        self.omega_pose = msg.pose
        if self.omega_anchor is None and not self.is_clutched:
            self.omega_anchor = msg.pose
            self.kinova_anchor = self.group.get_current_pose().pose
            self.reset_filters()
            self.publish_immediate_setpoint(
                self.group.get_current_joint_values()
            )

    def button_cb(self, msg):
        current_time = rospy.get_time()
        if not msg.data:
            self.last_button_state = msg.data
            return
        if self.last_button_state == msg.data:
            return
        self.last_button_state = msg.data

        if (self.waiting_for_second_click
                and (current_time - self.last_press_time)
                < self.double_click_timeout):
            self.toggle_clutch()
            self.waiting_for_second_click = False
            return

        self.last_press_time = current_time
        self.waiting_for_second_click = True
        rospy.Timer(
            rospy.Duration(self.double_click_timeout),
            self.handle_single_click, oneshot=True
        )

    def handle_single_click(self, event):
        if not self.waiting_for_second_click:
            return
        self.waiting_for_second_click = False
        try:
            req = SendGripperCommandRequest()
            req.input.mode = GripperMode.GRIPPER_POSITION
            finger = Finger()
            finger.finger_identifier = 0
            finger.value = 0.0 if self._gripper_is_closed else 0.9
            self._gripper_is_closed = not self._gripper_is_closed
            # Track gripper command for action logging
            self.gripper_cmd = finger.value
            req.input.gripper.finger.append(finger)
            self.send_gripper_command(req)
            rospy.loginfo(
                f"Gripper → {'closed' if self._gripper_is_closed else 'open'}"
            )
        except rospy.ServiceException as e:
            rospy.logerr(f"Gripper service failed: {e}")

    def toggle_clutch(self):
        self.is_clutched = not self.is_clutched
        state_str = "CLUTCHED" if self.is_clutched else "UNCLUTCHED"
        rospy.loginfo(f"Clutch → {state_str}")
        if not self.is_clutched and self.omega_pose is not None:
            self.omega_anchor = self.omega_pose
            self.kinova_anchor = self.group.get_current_pose().pose
            self.reset_filters()
            self.publish_immediate_setpoint(
                self.group.get_current_joint_values()
            )

    # ===============================================================
    #                 UTILITIES
    # ===============================================================
    def publish_immediate_setpoint(self, joint_positions, duration=0.2):
        traj = JointTrajectory()
        traj.joint_names = self.joint_names
        pt = JointTrajectoryPoint()
        pt.positions = joint_positions
        pt.time_from_start = rospy.Duration(duration)
        traj.points.append(pt)
        self.pub.publish(traj)

    def reset_filters(self):
        self.ema_dx = self.ema_dy = self.ema_dz = 0.0
        self.prev_dx = self.prev_dy = self.prev_dz = 0.0
        self.prev_omega_pos = None
        self.prev_v_mag = 0.0
        self.prev_a_mag = 0.0
        self.vel_history.clear()

    def on_shutdown(self):
        """
        On Ctrl+C: flush CSV, ask for success label, write metadata JSON.
        """
        # --- Close CSV first (before any prompts that could hang) ---
        if self.log_fp is not None and not self.log_fp.closed:
            try:
                self.log_fp.flush()
                os.fsync(self.log_fp.fileno())
                self.log_fp.close()
            except Exception as e:
                rospy.logwarn(f"CSV close error: {e}")
            self.log_fp = None

        # Verify the file actually exists on disk
        if os.path.exists(self.log_file):
            size = os.path.getsize(self.log_file)
            rospy.loginfo(f"CSV saved: {self.log_file} ({size} bytes)")
        else:
            rospy.logerr(f"CSV MISSING: {self.log_file}")

        # --- Prompt for success label ---
        if self.step_count > 0:
            rospy.loginfo("=" * 50)
            rospy.loginfo(
                f"Demo #{self.demo_id} finished — {self.step_count} steps "
                f"({self.step_count * self.dt:.1f}s)"
            )
            try:
                label = input(
                    "Was this demo successful? [y/n/d(iscard)]: "
                ).strip().lower()
            except EOFError:
                label = "n"

            if label == "d":
                # Delete the CSV
                rospy.logwarn(f"Discarding demo #{self.demo_id}")
                try:
                    os.remove(self.log_file)
                except OSError:
                    pass
                return
            elif label in ("y", "yes", "1"):
                self.demo_success = True
            else:
                self.demo_success = False

            # --- Write metadata sidecar ---
            meta_file = self.log_file.replace(".csv", "_meta.json")
            meta = {
                "demo_id": self.demo_id,
                "success": self.demo_success,
                "steps": self.step_count,
                "duration_s": round(self.step_count * self.dt, 2),
                "controller": self.controller_label,
                "Kp": self.Kp,
                "Kd": self.Kd,
                "position_scale": self.position_scale,
                "n_arm_joints": self.n_arm_joints,
                "peg_model": self.peg_model,
                "hole_model": self.hole_model,
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            with open(meta_file, "w") as f:
                json.dump(meta, f, indent=2)
            rospy.loginfo(
                f"Demo #{self.demo_id}: "
                f"{'SUCCESS' if self.demo_success else 'FAIL'} "
                f"→ {meta_file}"
            )
        else:
            rospy.logwarn("No steps recorded — cleaning up empty file")
            try:
                os.remove(self.log_file)
            except OSError:
                pass

    # ===============================================================
    #                 MAIN CONTROL LOOP
    # ===============================================================
    def run(self):
        # Wait for Omega connection
        rospy.loginfo("Waiting for Omega.7 pose...")
        while self.omega_pose is None and not rospy.is_shutdown():
            self.rate.sleep()

        # Wait for Gazebo model states
        rospy.loginfo(
            f"Waiting for Gazebo models "
            f"('{self.peg_model}', '{self.hole_model}')..."
        )
        timeout = rospy.Time.now() + rospy.Duration(10.0)
        while not self._gazebo_ready and not rospy.is_shutdown():
            if rospy.Time.now() > timeout:
                rospy.logwarn(
                    f"Gazebo model '{self.peg_model}' not found! "
                    f"Check ~peg_model param. Available models will be "
                    f"on /gazebo/model_states."
                )
                rospy.logwarn("Continuing without peg/hole tracking...")
                break
            self.rate.sleep()

        if self._gazebo_ready:
            rospy.loginfo(
                f"Gazebo ready — peg at "
                f"({self.peg_pos[0]:.3f}, {self.peg_pos[1]:.3f}, "
                f"{self.peg_pos[2]:.3f}), hole at "
                f"({self.hole_pos[0]:.3f}, {self.hole_pos[1]:.3f}, "
                f"{self.hole_pos[2]:.3f})"
            )

        rospy.loginfo("=" * 50)
        rospy.loginfo(
            f"RECORDING Demo #{self.demo_id} — "
            f"Ctrl+C to stop & label"
        )
        rospy.loginfo("=" * 50)

        # Initial orientation
        q_init = [
            self.group.get_current_pose().pose.orientation.x,
            self.group.get_current_pose().pose.orientation.y,
            self.group.get_current_pose().pose.orientation.z,
            self.group.get_current_pose().pose.orientation.w,
        ]
        roll_init, pitch_init, yaw_init = tft.euler_from_quaternion(q_init)
        max_yaw_delta = 1.0

        while not rospy.is_shutdown():
            # ---- Clutched: still log the row (flagged) but no control ----
            if (self.is_clutched or self.omega_anchor is None
                    or self.kinova_anchor is None):
                # Log a clutched row so timing stays consistent
                if self.omega_anchor is not None:
                    self._log_row(
                        pd_dx=0.0, pd_dy=0.0, pd_dz=0.0,
                        clutched=True
                    )
                self.rate.sleep()
                continue

            # ---- Position delta ----
            dx = ((self.omega_pose.position.x
                   - self.omega_anchor.position.x)
                  * self.position_scale)
            dy = ((self.omega_pose.position.y
                   - self.omega_anchor.position.y)
                  * self.position_scale)
            dz = ((self.omega_pose.position.z
                   - self.omega_anchor.position.z)
                  * self.position_scale)

            # ---- EMA smoothing ----
            self.ema_dx = self.alpha * dx + (1 - self.alpha) * self.ema_dx
            self.ema_dy = self.alpha * dy + (1 - self.alpha) * self.ema_dy
            self.ema_dz = self.alpha * dz + (1 - self.alpha) * self.ema_dz

            ema_norm = np.sqrt(
                self.ema_dx**2 + self.ema_dy**2 + self.ema_dz**2
            )
            if ema_norm < self.deadband:
                self.ema_dx = self.ema_dy = self.ema_dz = 0.0

            # ---- PD Control ----
            vel_dx = np.clip(
                (self.ema_dx - self.prev_dx) / self.dt,
                -self.vel_clamp, self.vel_clamp
            )
            vel_dy = np.clip(
                (self.ema_dy - self.prev_dy) / self.dt,
                -self.vel_clamp, self.vel_clamp
            )
            vel_dz = np.clip(
                (self.ema_dz - self.prev_dz) / self.dt,
                -self.vel_clamp, self.vel_clamp
            )

            pd_dx = self.Kp * self.ema_dx + self.Kd * vel_dx
            pd_dy = self.Kp * self.ema_dy + self.Kd * vel_dy
            pd_dz = self.Kp * self.ema_dz + self.Kd * vel_dz

            self.prev_dx = self.ema_dx
            self.prev_dy = self.ema_dy
            self.prev_dz = self.ema_dz

            # ---- Orientation ----
            yaw_offset = np.clip(
                self.omega_pose.orientation.z * 2.0,
                -max_yaw_delta, max_yaw_delta
            )
            new_quat = tft.quaternion_from_euler(
                roll_init, pitch_init, yaw_init + yaw_offset
            )

            target_pose = [
                self.kinova_anchor.position.x + pd_dx,
                self.kinova_anchor.position.y + pd_dy,
                self.kinova_anchor.position.z + pd_dz,
                new_quat[0], new_quat[1], new_quat[2], new_quat[3],
            ]
            self.cmd_tap.publish(target_pose) 

            # ---- IK + publish ----
            current_joints = np.array(
                self.group.get_current_joint_values()
            )
            sol = self.ik_solver.get_ik(current_joints, *target_pose)
            if sol:
                sol = np.array(sol)
                new_cmd = 0.2 * sol + 0.8 * current_joints
                traj = JointTrajectory()
                traj.joint_names = self.joint_names
                pt = JointTrajectoryPoint()
                pt.positions = new_cmd.tolist()
                pt.time_from_start = rospy.Duration(0.18)
                traj.points.append(pt)
                self.pub.publish(traj)

            # ---- Log this timestep ----
            self._log_row(
                pd_dx=pd_dx, pd_dy=pd_dy, pd_dz=pd_dz,
                clutched=False
            )

            self.gain_pub.publish(Int32(data=2))
            self.rate.sleep()

    # ===============================================================
    #                 IL-FRIENDLY LOGGING
    # ===============================================================
    def _log_row(self, pd_dx, pd_dy, pd_dz, clutched):
        """
        Write one row: meta + observation + action + eval-only.

        Row layout matches the CSV header:
          [meta] time, step, clutched, demo_id
          [obs]  joint_0..N, ee_xyz, ee_quat, peg_xyz, peg_quat,
                 hole_xyz, hole_quat
          [act]  act_dx, act_dy, act_dz, gripper_cmd
          [eval] force_x, force_y, force_z
        """
        try:
            ee = self.group.get_current_pose().pose
        except Exception:
            return  # MoveIt not ready

        self.step_count += 1

        # --- Meta ---
        meta = [
            f"{rospy.get_time():.6f}",
            self.step_count,
            int(clutched),
            self.demo_id,
        ]

        # --- Observation ---
        obs = []
        # Joint positions
        for j in self.latest_joints:
            obs.append(f"{j:.6f}")
        # EE pose (xyz + quaternion)
        obs += [
            f"{ee.position.x:.6f}",
            f"{ee.position.y:.6f}",
            f"{ee.position.z:.6f}",
            f"{ee.orientation.x:.6f}",
            f"{ee.orientation.y:.6f}",
            f"{ee.orientation.z:.6f}",
            f"{ee.orientation.w:.6f}",
        ]
        # Peg pose
        for v in self.peg_pos:
            obs.append(f"{v:.6f}")
        for v in self.peg_quat:
            obs.append(f"{v:.6f}")
        # Hole pose
        for v in self.hole_pos:
            obs.append(f"{v:.6f}")
        for v in self.hole_quat:
            obs.append(f"{v:.6f}")

        # --- Action ---
        act = [
            f"{pd_dx:.6f}",
            f"{pd_dy:.6f}",
            f"{pd_dz:.6f}",
            f"{self.gripper_cmd:.2f}",
        ]

        # --- Eval-only (force) ---
        force = [
            f"{self.latest_force[0]:.6f}",
            f"{self.latest_force[1]:.6f}",
            f"{self.latest_force[2]:.6f}",
        ]

        self.log_writer.writerow(meta + obs + act + force)

        # Periodic status
        if self.step_count % 100 == 0:
            rospy.loginfo(
                f"  Step {self.step_count} | "
                f"EE ({ee.position.x:.3f}, {ee.position.y:.3f}, "
                f"{ee.position.z:.3f}) | "
                f"Peg ({self.peg_pos[0]:.3f}, {self.peg_pos[1]:.3f}, "
                f"{self.peg_pos[2]:.3f}) | "
                f"Grip {'closed' if self._gripper_is_closed else 'open'}"
            )

        # Fsync every 50 steps for durability (line-buffering handles
        # the Python→OS flush, fsync forces OS→disk)
        if self.step_count % 50 == 0:
            self.log_fp.flush()
            os.fsync(self.log_fp.fileno())


if __name__ == "__main__":
    teleop = DemoTeleopIL()
    try:
        teleop.run()
    except rospy.ROSInterruptException:
        pass
    except KeyboardInterrupt:
        pass
    finally:
        # Belt-and-suspenders: ensure CSV is flushed even if
        # rospy.on_shutdown didn't fire properly
        if teleop.log_fp is not None and not teleop.log_fp.closed:
            try:
                teleop.log_fp.flush()
                os.fsync(teleop.log_fp.fileno())
                teleop.log_fp.close()
                teleop.log_fp = None
                rospy.loginfo("CSV flushed in finally block")
            except Exception:
                pass
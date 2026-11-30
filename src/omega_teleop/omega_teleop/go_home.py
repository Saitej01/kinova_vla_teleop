#!/usr/bin/env python3
"""Move the arm to its home pose (key h in episode_manager, or: ros2 run omega_teleop go_home).

Only moves the robot; it does not touch the episode state.

Sequence (non-blocking, driven by the caller's spin loop):
  1. refuse if the teleop clutch is engaged (SPACE off first)
  2. optional: open the gripper (parameter home_open_gripper, default false)
  3. switch twist_controller -> joint_trajectory_controller
  4. smooth trajectory to the home joints (zero velocity / acceleration at the end)
  5. switch back joint_trajectory_controller -> twist_controller with the same request as
     twist_teleop.launch.py (strictness 1 = BEST_EFFORT, activate_asap), then verify that
     twist_controller is really active (teleop ready again)

Home angles are given like the Kinova web app: degrees, 0..360 (parameter home_deg); they are
wrapped to -180..180 and converted to radians, the convention of /joint_states.
"""
import math

import rclpy
from builtin_interfaces.msg import Duration
from control_msgs.action import FollowJointTrajectory, GripperCommand
from controller_manager_msgs.srv import ListControllers, SwitchController
from rclpy.action import ActionClient
from rclpy.node import Node
from sensor_msgs.msg import JointState
from std_msgs.msg import Bool
from trajectory_msgs.msg import JointTrajectoryPoint

JOINTS = ['joint_1', 'joint_2', 'joint_3', 'joint_4', 'joint_5', 'joint_6']
# Gen3 Lite URDF limits [rad] (kortex_description gen3_lite_macro.xacro)
LIMITS = [2.68, 2.61, 2.61, 2.6, 2.53, 2.6]
DEFAULT_HOME_DEG = [358.799, 0.169, 120.361, 320.507, 307.892, 37.219]
JTC, TWIST = 'joint_trajectory_controller', 'twist_controller'


def deg_to_rad_wrapped(d):
    d = (d + 180.0) % 360.0 - 180.0
    return math.radians(d)


class HomeSequence:
    """Attach to an existing node; call start(); the node's executor drives the callbacks."""

    def __init__(self, node: Node, log=print):
        self.node, self.log = node, log
        p = node.declare_parameter
        home_deg = list(p('home_deg', DEFAULT_HOME_DEG).value)
        self.speed = math.radians(float(p('home_speed_deg', 20.0).value))   # max joint speed
        self.min_time = float(p('home_min_time', 3.0).value)
        self.open_gripper = bool(p('home_open_gripper', False).value)
        self.grip_open = float(p('home_gripper_open', 0.0).value)          # rad, 0.0 = fully open
        if len(home_deg) != 6:
            raise ValueError('home_deg needs 6 values')
        self.home = [deg_to_rad_wrapped(d) for d in home_deg]
        for j, (q, lim) in enumerate(zip(self.home, LIMITS)):
            if abs(q) > lim:
                raise ValueError(f'home joint_{j + 1} = {math.degrees(q):.1f} deg is outside +-'
                                 f'{math.degrees(lim):.1f} deg')

        self.q = None
        self.engaged = False
        node.create_subscription(JointState, '/joint_states', self._js_cb, 10)
        node.create_subscription(Bool, '/teleop/engaged', self._eng_cb, 10)
        self.switch_cli = node.create_client(SwitchController, '/controller_manager/switch_controller')
        self.list_cli = node.create_client(ListControllers, '/controller_manager/list_controllers')
        self.traj_ac = ActionClient(node, FollowJointTrajectory,
                                    '/joint_trajectory_controller/follow_joint_trajectory')
        self.grip_ac = ActionClient(node, GripperCommand, '/gen3_lite_2f_gripper_controller/gripper_cmd')
        self.busy = False
        self._goal = None

    # ---------------------------------------------------------------- inputs
    def _js_cb(self, msg):
        idx = {n: i for i, n in enumerate(msg.name)}
        if all(j in idx for j in JOINTS):
            self.q = [msg.position[idx[j]] for j in JOINTS]

    def _eng_cb(self, msg):
        self.engaged = msg.data

    # ---------------------------------------------------------------- sequence
    def start(self):
        if self.busy:
            self.log('home: already moving (x = stop)')
            return False
        if self.engaged:
            self.log('home: REFUSED - clutch is engaged. Press SPACE (clutch off) first.')
            return False
        if self.q is None:
            self.log('home: REFUSED - no /joint_states yet')
            return False
        if not self.switch_cli.service_is_ready() or not self.traj_ac.server_is_ready():
            self.log('home: REFUSED - controller_manager / joint_trajectory_controller not available')
            return False
        self.busy = True
        if self.open_gripper and self.grip_ac.server_is_ready():
            self.log('home: opening gripper ...')
            g = GripperCommand.Goal()
            g.command.position, g.command.max_effort = self.grip_open, 100.0
            self.grip_ac.send_goal_async(g).add_done_callback(self._grip_accepted)
        else:
            self._switch(JTC, TWIST, self._on_jtc_active)
        return True

    def stop(self):
        """Cancel the motion: the trajectory controller holds the current position."""
        if self._goal is not None:
            self.log('home: STOP requested')
            self._goal.cancel_goal_async()

    def _grip_accepted(self, fut):
        gh = fut.result()
        if gh is None or not gh.accepted:
            self.log('home: gripper goal rejected, continuing')
            self._switch(JTC, TWIST, self._on_jtc_active)
            return
        gh.get_result_async().add_done_callback(
            lambda _f: self._switch(JTC, TWIST, self._on_jtc_active))

    def _switch(self, activate, deactivate, done, strictness=SwitchController.Request.STRICT):
        req = SwitchController.Request()
        req.activate_controllers, req.deactivate_controllers = [activate], [deactivate]
        req.strictness = strictness
        req.activate_asap = True
        self.switch_cli.call_async(req).add_done_callback(lambda f: done(f.result()))

    def _on_jtc_active(self, res):
        if res is None or not res.ok:
            self.log('home: FAILED to switch to joint_trajectory_controller (teleop mode kept)')
            self.busy = False
            return
        dist = max(abs(a - b) for a, b in zip(self.home, self.q))
        t = max(self.min_time, 1.875 * dist / self.speed)   # quintic peak speed = 1.875 * mean speed
        self.log(f'home: moving, largest joint change {math.degrees(dist):.1f} deg, {t:.1f} s ...')
        goal = FollowJointTrajectory.Goal()
        goal.trajectory.joint_names = JOINTS
        pt = JointTrajectoryPoint()
        pt.positions = list(self.home)
        pt.velocities = [0.0] * 6
        pt.accelerations = [0.0] * 6
        pt.time_from_start = Duration(sec=int(t), nanosec=int((t % 1) * 1e9))
        goal.trajectory.points = [pt]
        self.traj_ac.send_goal_async(goal).add_done_callback(self._traj_accepted)

    def _traj_accepted(self, fut):
        gh = fut.result()
        if gh is None or not gh.accepted:
            self.log('home: trajectory REJECTED')
            self._back_to_twist()
            return
        self._goal = gh
        gh.get_result_async().add_done_callback(self._traj_done)

    def _traj_done(self, fut):
        self._goal = None
        res = fut.result()
        code = res.result.error_code if res is not None else None
        if code == FollowJointTrajectory.Result.SUCCESSFUL:
            err = max(abs(a - b) for a, b in zip(self.home, self.q or self.home))
            self.log(f'home: reached (max joint error {math.degrees(err):.2f} deg)')
        else:
            self.log(f'home: motion ended early (status {res.status if res else "?"}, error {code})')
        self._back_to_twist()

    def _back_to_twist(self):
        # exactly the call of twist_teleop.launch.py step 3:
        # {activate: [twist_controller], deactivate: [joint_trajectory_controller],
        #  strictness: 1 (BEST_EFFORT), activate_asap: true}
        self._switch(TWIST, JTC, self._on_twist_switched,
                     strictness=SwitchController.Request.BEST_EFFORT)

    def _on_twist_switched(self, res):
        if res is None or not res.ok:
            self._twist_failed()
            return
        # BEST_EFFORT can answer ok even if twist_controller did not start -> check its real state
        if not self.list_cli.service_is_ready():
            self.busy = False
            self.log('home: done - switch to twist_controller requested (state not verified)')
            return
        self.list_cli.call_async(ListControllers.Request()).add_done_callback(self._on_list)

    def _on_list(self, fut):
        res = fut.result()
        state = {c.name: c.state for c in res.controller} if res is not None else {}
        if state.get(TWIST) == 'active':
            self.busy = False
            self.log('home: done - twist_controller active, teleop ready')
        else:
            self._twist_failed(f'twist_controller is "{state.get(TWIST, "?")}"')

    def _twist_failed(self, why='switch rejected'):
        self.busy = False
        self.log(f'home: WARNING - twist_controller not active ({why}). Teleop will not move the robot. '
                 'Run:  ros2 control switch_controllers --activate twist_controller '
                 '--deactivate joint_trajectory_controller')


def main():
    """Standalone: home once and exit."""
    rclpy.init()
    node = Node('go_home')
    home = HomeSequence(node, log=lambda s: node.get_logger().info(s))
    deadline = node.get_clock().now().nanoseconds + int(5e9)
    while rclpy.ok() and (home.q is None or not home.switch_cli.service_is_ready()
                          or not home.traj_ac.server_is_ready()):
        rclpy.spin_once(node, timeout_sec=0.1)
        if node.get_clock().now().nanoseconds > deadline:
            break
    for _ in range(5):                       # receive a fresh /teleop/engaged if the teleop runs
        rclpy.spin_once(node, timeout_sec=0.05)
    try:
        if home.start():
            while rclpy.ok() and home.busy:
                rclpy.spin_once(node, timeout_sec=0.05)
    except KeyboardInterrupt:
        home.stop()
        for _ in range(40):
            rclpy.spin_once(node, timeout_sec=0.05)
    node.destroy_node()
    if rclpy.ok():
        rclpy.shutdown()


if __name__ == '__main__':
    main()

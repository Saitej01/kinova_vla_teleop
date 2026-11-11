"""Brings up the Omega side + robot side and switches to twist_controller.

Run separately afterwards (own terminals):
  ros2 run omega_teleop omega_twist_teleop
  ros2 run omega_teleop keyboard_clutch
"""
import os

from launch import LaunchDescription
from launch.actions import (DeclareLaunchArgument, ExecuteProcess, IncludeLaunchDescription,
                            TimerAction)
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare

SDK_BIN = os.path.expanduser('~/kinova_vla_teleop/sdk-3.17.7-linux-x86_64-gcc/sdk-3.17.7/bin')


def generate_launch_description():
    robot_ip = LaunchConfiguration('robot_ip')

    # 1. Omega side
    omega_stream = ExecuteProcess(cmd=['./omega_stream_tcp'], cwd=SDK_BIN, output='screen')
    omega_reader = TimerAction(period=2.0, actions=[
        Node(package='omega_teleop', executable='omega_tcp_reader', output='screen')])

    # 2. Robot side (driver + controllers + RViz)
    robot = IncludeLaunchDescription(
        PythonLaunchDescriptionSource(PathJoinSubstitution(
            [FindPackageShare('kortex_bringup'), 'launch', 'gen3_lite.launch.py'])),
        launch_arguments={'robot_ip': robot_ip}.items())

    # 3. Wait until joint_trajectory_controller is active, then switch to twist_controller
    switch = ExecuteProcess(shell=True, output='screen', cmd=[
        'until ros2 control list_controllers 2>/dev/null | '
        'grep -q "joint_trajectory_controller.*active"; do sleep 1; done; sleep 2; '
        'ros2 service call /controller_manager/switch_controller '
        'controller_manager_msgs/srv/SwitchController '
        "'{activate_controllers: [twist_controller], "
        "deactivate_controllers: [joint_trajectory_controller], "
        "strictness: 1, activate_asap: true}' "
        '&& echo "=== twist_controller switch requested ==="'])

    return LaunchDescription([
        DeclareLaunchArgument('robot_ip', default_value='192.168.2.10'),
        omega_stream, omega_reader, robot, switch,
    ])

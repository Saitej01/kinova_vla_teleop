"""Brings up the Omega side + robot side + wrist/global cameras and switches to twist_controller.

Run separately afterwards (own terminals):
  ros2 run omega_teleop omega_twist_teleop
  ros2 run omega_teleop keyboard_clutch
"""
import os

from launch import LaunchDescription
from launch.actions import (DeclareLaunchArgument, ExecuteProcess, IncludeLaunchDescription,
                            TimerAction)
from launch.conditions import IfCondition
from launch.launch_description_sources import PythonLaunchDescriptionSource
from launch.substitutions import LaunchConfiguration, PathJoinSubstitution
from launch_ros.actions import Node
from launch_ros.substitutions import FindPackageShare

SDK_BIN = os.path.expanduser('~/kinova_vla_teleop/sdk-3.17.7-linux-x86_64-gcc/sdk-3.17.7/bin')
# stable path: does not change when other cameras (RealSense) are plugged in
WRIST_CAM = '/dev/v4l/by-id/usb-046d_C270_HD_WEBCAM_DEAE2210-video-index0'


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

    # 4. Wrist camera (Logitech C270) -> /wrist_cam/image_raw (+ /compressed)
    wrist_cam = Node(
        package='usb_cam', executable='usb_cam_node_exe', namespace='wrist_cam',
        output='screen',
        parameters=[{
            'video_device': os.path.realpath(WRIST_CAM),  # usb_cam can't follow the symlink
            'image_width': 640, 'image_height': 480, 'framerate': 30.0,
            'pixel_format': 'mjpeg2rgb', 'io_method': 'mmap',
            'frame_id': 'wrist_cam', 'camera_name': 'wrist_cam',
            'autofocus': False,
        }],
        condition=IfCondition(LaunchConfiguration('use_wrist_cam')))

    # 5. Global camera (RealSense D415) -> /global/cam/color/image_raw (+ /compressed)
    #    color only: on USB 2 color + depth together gives no frames
    global_cam = Node(
        package='realsense2_camera', executable='realsense2_camera_node',
        namespace='global', name='cam', output='screen',
        parameters=[{
            'enable_color': True, 'rgb_camera.color_profile': '640,480,30',
            'enable_depth': False, 'enable_infra1': False, 'enable_infra2': False,
        }],
        condition=IfCondition(LaunchConfiguration('use_global_cam')))

    return LaunchDescription([
        DeclareLaunchArgument('robot_ip', default_value='192.168.2.10'), #192.168.2.10 right, #192.168.3.11 left
        DeclareLaunchArgument('use_wrist_cam', default_value='true'),
        DeclareLaunchArgument('use_global_cam', default_value='true'),
        omega_stream, omega_reader, robot, switch, wrist_cam, global_cam,
    ])

#!/usr/bin/env bash
# Run a trained policy on the robot (see training/run_policy.py for keys, options and safety).
#   training/run_policy.sh ~/vla_data/runs/peg_v1 --dry-run     # model runs, robot does NOT move
#   training/run_policy.sh ~/vla_data/runs/peg_v1               # real run
# ROS (rclpy, messages, omega_teleop.go_home) from the ROS install, model from the lerobot conda env.
set -eo pipefail
source /opt/ros/jazzy/setup.bash
source ~/kinova_vla_teleop/install/setup.bash
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
exec ~/miniconda3/envs/lerobot/bin/python "$(dirname "$0")/run_policy.py" "$@"

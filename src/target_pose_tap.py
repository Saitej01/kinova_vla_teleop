#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
target_pose_tap.py

A tiny helper that all three teleop scripts use to publish the operator's
COMMANDED slave-target pose on a canonical topic (/master/cmd_pose), which is:
  - the input the local-model renderer renders force against (so haptics track
    the operator's hand at zero delay), and
  - the signal that crosses the forward delay link to the slave.

It only READS the target pose the teleop already computes, so it cannot perturb
control. Frame convention: publish in the SAME Cartesian frame the teleop builds
target_pose in (Kinova base_link), so the renderer's z matches the slave's z.

Usage in any teleop __init__:
    from target_pose_tap import TargetPoseTap
    self.cmd_tap = TargetPoseTap()        # publishes /master/cmd_pose

...and once per loop, right after target_pose = [x,y,z,qx,qy,qz,qw] is built,
BEFORE IK / twist / trajectory:
    self.cmd_tap.publish(target_pose)     # list/tuple [x,y,z,qx,qy,qz,qw]
or, if you only have a position:
    self.cmd_tap.publish_xyz(x, y, z)
"""

import rospy
from geometry_msgs.msg import PoseStamped


class TargetPoseTap(object):
    def __init__(self, topic='/master/cmd_pose', frame_id='base_link'):
        topic = rospy.get_param('~cmd_pose_topic', topic)
        self.frame_id = rospy.get_param('~cmd_pose_frame', frame_id)
        self.pub = rospy.Publisher(topic, PoseStamped, queue_size=1)
        rospy.loginfo("[target_pose_tap] publishing commanded target -> %s" % topic)

    def publish(self, target_pose):
        """target_pose: [x, y, z, qx, qy, qz, qw] (qw optional -> defaults to 1)."""
        m = PoseStamped()
        m.header.stamp = rospy.Time.now()
        m.header.frame_id = self.frame_id
        m.pose.position.x = float(target_pose[0])
        m.pose.position.y = float(target_pose[1])
        m.pose.position.z = float(target_pose[2])
        if len(target_pose) >= 7:
            m.pose.orientation.x = float(target_pose[3])
            m.pose.orientation.y = float(target_pose[4])
            m.pose.orientation.z = float(target_pose[5])
            m.pose.orientation.w = float(target_pose[6])
        else:
            m.pose.orientation.w = 1.0
        self.pub.publish(m)

    def publish_xyz(self, x, y, z):
        self.publish([x, y, z])

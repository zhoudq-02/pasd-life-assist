"""PiPER robot class for the manipulator_grasp motion-planning framework.

Subclasses `Robot` (the roboticstoolbox interface the 8-stage trajectory planners use),
but implements FK/IK via PiperKinematics (numpy + mujoco) instead of the UR5 DH model.
So the existing trajectory planners (JointParameter / LinePositionParameter / ...) can
drive the PiPER arm unchanged.
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
from spatialmath import SE3

REPO = Path(__file__).resolve().parents[2]
MANIP = REPO / "YOLO_World-SAM-GraspNet" / "manipulator_grasp"
if str(MANIP) not in sys.path:
    sys.path.append(str(MANIP))

from arm.robot.robot import Robot  # noqa: E402

from .piper_kinematics import PiperKinematics


class Piper(Robot):
    def __init__(self) -> None:
        super().__init__()
        self._dof = 6
        self.q0 = [0.0, 1.57, -1.3485, 0.0, 0.0, 0.0]
        self._kin = PiperKinematics()

    # ---- FK / IK over PiperKinematics (position-only IK; orientation ignored) ----
    def fkine(self, q) -> SE3:
        pos, rot = self._kin.fkine_pose(q)
        T_ee = SE3.Rt(rot, pos)
        return self._base * T_ee * self._tool

    def ikine(self, Tep: SE3) -> np.ndarray:
        # Tep = base * T_ee * tool  =>  T_ee = base^-1 * Tep * tool^-1
        T_ee = self._base.inv() * Tep * self._tool.inv()
        q = self._kin.ikine(np.asarray(T_ee.t, dtype=float))
        return np.array([]) if q is None else q

    # ---- override base/tool so we don't touch the (None) roboticstoolbox robot ----
    def set_tool(self, tool: SE3):
        self._tool = tool

    def set_base(self, base: np.ndarray):
        self._base = SE3.Trans(base)

    def set_robot_config(self, q):
        pass  # PiPER has no overhead/inline/wrist config

    def get_geometries(self):
        return []  # collision geometry not required for the trajectory demo

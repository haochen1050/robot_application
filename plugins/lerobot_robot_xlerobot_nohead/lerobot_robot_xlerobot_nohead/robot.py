"""XLeRobot with a fixed head: lerobot robot type ``xlerobot_nohead``.

The stock ``xlerobot`` type (XLeRobot repository, ``lerobot_robot_xlerobot``) cannot be used by an
unattended policy rollout on a robot without head motors:

* it defines ``head_motor_1`` and ``head_motor_2`` (IDs 7 and 8 on the left-arm bus), and lerobot refuses to
  connect when a defined motor does not answer;
* it reads both motors in every observation and lists them in the state and the action;
* its ``connect()`` asks a question on the keyboard, or starts manual calibration.

This subclass changes only those three things, plus an option to keep the base still. Everything else (motor
setup, kinematics, calibration procedure, teardown) is the stock class, unchanged.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from lerobot.motors.feetech import FeetechMotorsBus
from lerobot.robots.config import RobotConfig
from lerobot.robots.utils import ensure_safe_goal_position
from lerobot.utils.errors import DeviceAlreadyConnectedError, DeviceNotConnectedError
from lerobot_robot_xlerobot.config_xlerobot import XLerobotConfig
from lerobot_robot_xlerobot.xlerobot import XLerobot

logger = logging.getLogger(__name__)

BASE_KEYS = ("x.vel", "y.vel", "theta.vel")


class CalibrationMissingError(RuntimeError):
    """No calibration file. Raised instead of starting an interactive calibration."""


@RobotConfig.register_subclass("xlerobot_nohead")
@dataclass
class XLerobotNoHeadConfig(XLerobotConfig):
    # True: base velocities in a policy action are replaced by zero, so a rollout cannot drive the base
    # away from the pose the table alignment reached. The keys stay in the state and the action.
    lock_base: bool = True


class XLerobotNoHead(XLerobot):
    config_class = XLerobotNoHeadConfig
    name = "xlerobot_nohead"

    def __init__(self, config: XLerobotNoHeadConfig):
        super().__init__(config)
        # Rebuild the left bus without the two head motors. Nothing has been opened yet.
        motors = {name: motor for name, motor in self.bus1.motors.items() if not name.startswith("head")}
        calibration = {
            name: cal for name, cal in (self.calibration or {}).items() if name in motors and cal is not None
        }
        self.bus1 = FeetechMotorsBus(port=config.port1, motors=motors, calibration=calibration)
        self.left_arm_motors = [name for name in motors if name.startswith("left_arm")]
        self.head_motors = []

    @property
    def _state_ft(self) -> dict[str, type]:
        return {key: kind for key, kind in super()._state_ft.items() if not key.startswith("head_")}

    @cached_property
    def observation_features(self) -> dict[str, type | tuple]:
        return {**self._state_ft, **self._cameras_ft}

    @cached_property
    def action_features(self) -> dict[str, type]:
        return self._state_ft

    def connect(self, calibrate: bool = True) -> None:
        """Connect without ever asking on the keyboard.

        With a calibration file, it is written to the motors (what the stock class does when ENTER is
        pressed). Without one, ``connect()`` fails; run ``lerobot-calibrate --robot.type=xlerobot_nohead``
        once, which calls ``connect(calibrate=False)`` and then the interactive ``calibrate()``.
        """
        if self.is_connected:
            raise DeviceAlreadyConnectedError(f"{self} already connected")

        has_calibration = self.calibration_fpath.is_file() and bool(self.calibration)
        if calibrate and not has_calibration:
            # Checked before any port is opened, so nothing is left half-connected.
            raise CalibrationMissingError(
                f"No calibration file at {self.calibration_fpath}. Run "
                "'lerobot-calibrate --robot.type=xlerobot_nohead --robot.port1=... --robot.port2=...' once "
                "(same --robot.id), or point --robot.calibration_dir at an existing calibration."
            )

        self.bus1.connect()
        try:
            self.bus2.connect()
            if has_calibration:
                self.bus1.write_calibration({k: v for k, v in self.calibration.items() if k in self.bus1.motors})
                self.bus2.write_calibration({k: v for k, v in self.calibration.items() if k in self.bus2.motors})
                logger.info(f"Calibration restored from {self.calibration_fpath}")
            for cam in self.cameras.values():
                cam.connect()
            self.configure()
        except BaseException:
            self._release()
            raise
        logger.info(f"{self} connected.")

    def _release(self) -> None:
        """Close whatever a failed connect() opened. Torque is switched off, as on a normal disconnect."""
        for bus in (self.bus1, self.bus2):
            try:
                if bus.is_connected:
                    bus.disconnect(self.config.disable_torque_on_disconnect)
            except Exception as e:  # keep closing the rest
                logger.warning(f"could not close {bus.port}: {e}")
        for cam in self.cameras.values():
            try:
                if cam.is_connected:
                    cam.disconnect()
            except Exception as e:
                logger.warning(f"could not close camera: {e}")

    def get_observation(self) -> dict[str, Any]:
        if not self.is_connected:
            raise DeviceNotConnectedError(f"{self} is not connected.")
        left = self.bus1.sync_read("Present_Position", self.left_arm_motors)
        right = self.bus2.sync_read("Present_Position", self.right_arm_motors)
        wheels = self.bus2.sync_read("Present_Velocity", self.base_motors)
        base = self._wheel_raw_to_body(
            wheels["base_left_wheel"], wheels["base_back_wheel"], wheels["base_right_wheel"]
        )
        return {
            **{f"{k}.pos": v for k, v in left.items()},
            **{f"{k}.pos": v for k, v in right.items()},
            **base,
            **self.get_camera_observation(),
        }

    def send_action(self, action: dict[str, Any]) -> dict[str, Any]:
        """Send arm targets and base velocities. Head keys are ignored. Returns what was sent."""
        if not self.is_connected:
            raise DeviceNotConnectedError(f"{self} is not connected.")

        left = {k: v for k, v in action.items() if k.startswith("left_arm_") and k.endswith(".pos")}
        right = {k: v for k, v in action.items() if k.startswith("right_arm_") and k.endswith(".pos")}
        base = {k: v for k, v in action.items() if k in BASE_KEYS}
        if self.config.lock_base:
            base = dict.fromkeys(base, 0.0)

        if self.config.max_relative_target is not None:
            present = {
                **{f"{k}.pos": v for k, v in self.bus1.sync_read("Present_Position", self.left_arm_motors).items()},
                **{f"{k}.pos": v for k, v in self.bus2.sync_read("Present_Position", self.right_arm_motors).items()},
            }
            safe = ensure_safe_goal_position(
                {key: (goal, present[key]) for key, goal in {**left, **right}.items()},
                float(self.config.max_relative_target),
            )
            left = {k: safe[k] for k in left}
            right = {k: safe[k] for k in right}

        if left:
            self.bus1.sync_write("Goal_Position", {k.removesuffix(".pos"): v for k, v in left.items()})
        if right:
            self.bus2.sync_write("Goal_Position", {k.removesuffix(".pos"): v for k, v in right.items()})
        # Wheels are always written, zero when the action has no base keys or the base is locked.
        self.bus2.sync_write(
            "Goal_Velocity",
            self._body_to_wheel_raw(base.get("x.vel", 0.0), base.get("y.vel", 0.0), base.get("theta.vel", 0.0)),
        )
        return {**left, **right, **base}

"""Run with the XLeRobot environment: <XLeRobot>/.venv/bin/python -m pytest plugins/.../tests. No hardware."""

import builtins

import pytest

from lerobot.robots.utils import make_robot_from_config
from lerobot_robot_xlerobot_nohead import XLerobotNoHead, XLerobotNoHeadConfig
from lerobot_robot_xlerobot_nohead.robot import CalibrationMissingError


class FakeBus:
    def __init__(self, real, log):
        self.motors, self.port, self.log, self.is_connected = real.motors, real.port, log, False

    def connect(self):
        self.is_connected = True
        self.log.append(("connect", self.port))

    def disconnect(self, disable_torque=True):
        self.is_connected = False
        self.log.append(("disconnect", self.port, disable_torque))

    def sync_read(self, name, motors=None, **_):
        assert motors, "an empty motor list must never be read"
        return {m: 1.0 for m in motors}

    def sync_write(self, name, values, **_):
        self.log.append((name, dict(values)))

    def write_calibration(self, cal, cache=True):
        self.log.append(("write_calibration", sorted(cal)))

    def disable_torque(self, *a, **k): pass
    def enable_torque(self, *a, **k): pass
    def configure_motors(self, *a, **k): pass
    def write(self, *a, **k): pass


@pytest.fixture
def robot(tmp_path, monkeypatch):
    monkeypatch.setattr(builtins, "input", lambda *a: pytest.fail("the robot asked for keyboard input"))
    r = XLerobotNoHead(XLerobotNoHeadConfig(port1="/dev/null1", port2="/dev/null2", calibration_dir=tmp_path))
    r.log = []
    r.bus1, r.bus2 = FakeBus(r.bus1, r.log), FakeBus(r.bus2, r.log)
    return r


def test_registered_as_a_lerobot_robot_type(tmp_path):
    r = make_robot_from_config(XLerobotNoHeadConfig(calibration_dir=tmp_path))
    assert type(r) is XLerobotNoHead and r.name == "xlerobot_nohead"


def test_no_head_motor_anywhere(robot):
    assert list(robot.bus1.motors) == [f"left_arm_{j}" for j in
        ("shoulder_pan", "shoulder_lift", "elbow_flex", "wrist_flex", "wrist_roll", "gripper")]
    assert robot.head_motors == []
    assert not [k for k in robot.observation_features if "head" in k]
    assert not [k for k in robot.action_features if "head" in k]
    assert len(robot.action_features) == 15  # 6 + 6 arm joints, 3 base velocities


def test_connect_without_calibration_fails_before_opening_a_port(robot):
    with pytest.raises(CalibrationMissingError):
        robot.connect()
    assert robot.log == []


def test_connect_for_calibration_does_not_need_a_file(robot):
    robot.connect(calibrate=False)
    assert robot.is_connected and not [e for e in robot.log if e[0] == "write_calibration"]


def test_connect_restores_calibration_without_asking(robot):
    robot.calibration_fpath.write_text("{}")
    robot.calibration = {**{m: object() for m in robot.bus1.motors}, **{m: object() for m in robot.bus2.motors},
                         "head_motor_1": object()}
    robot.connect()
    written = [e[1] for e in robot.log if e[0] == "write_calibration"]
    assert written == [sorted(robot.bus1.motors), sorted(robot.bus2.motors)]
    assert robot.is_connected


def test_failed_connect_releases_the_ports(robot):
    robot.connect(calibrate=False)
    robot.bus1.is_connected = robot.bus2.is_connected = False
    robot.log.clear()
    robot.configure = lambda: (_ for _ in ()).throw(RuntimeError("motor fault"))
    with pytest.raises(RuntimeError, match="motor fault"):
        robot.connect(calibrate=False)
    assert not robot.bus1.is_connected and not robot.bus2.is_connected


def test_observation_has_arms_and_base_only(robot):
    robot.connect(calibrate=False)
    assert set(robot.get_observation()) == set(robot.observation_features)


def test_base_is_locked_by_default_and_head_keys_are_ignored(robot):
    robot.connect(calibrate=False)
    robot.log.clear()
    sent = robot.send_action({"left_arm_gripper.pos": 5.0, "right_arm_gripper.pos": 7.0,
                              "head_motor_1.pos": 9.0, "x.vel": 0.3, "y.vel": 0.1, "theta.vel": 20.0})
    assert sent == {"left_arm_gripper.pos": 5.0, "right_arm_gripper.pos": 7.0,
                    "x.vel": 0.0, "y.vel": 0.0, "theta.vel": 0.0}
    writes = dict(e for e in robot.log if e[0] in ("Goal_Position", "Goal_Velocity"))
    assert set(writes["Goal_Velocity"].values()) == {0}
    assert [e[1] for e in robot.log if e[0] == "Goal_Position"] == [{"left_arm_gripper": 5.0}, {"right_arm_gripper": 7.0}]


def test_base_moves_when_unlocked(robot):
    robot.config.lock_base = False
    robot.connect(calibrate=False)
    robot.log.clear()
    sent = robot.send_action({"x.vel": 0.1, "y.vel": 0.0, "theta.vel": 0.0})
    assert sent["x.vel"] == 0.1
    assert any(v != 0 for v in dict(robot.log)["Goal_Velocity"].values())


def test_max_relative_target_limits_arm_steps(robot):
    robot.config.max_relative_target = 2
    robot.connect(calibrate=False)
    sent = robot.send_action({"left_arm_gripper.pos": 50.0})
    assert sent["left_arm_gripper.pos"] == 3.0  # present 1.0 + cap 2

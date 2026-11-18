"""Application configuration, loaded from YAML and checked at startup."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .navigation.mock import MockCancel, MockScenario


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OllamaConfig(_Section):
    base_url: str = "http://localhost:11434"
    model: str = "qwen3:8b"
    timeout_s: float = 60.0


class TableConfig(_Section):
    # Lower-case names the operator may use for this table.
    aliases: list[str] = Field(default_factory=list)
    # Extra align_to_table.py arguments for this table (tag placement, taught target file).
    adjustment_args: list[str] = Field(default_factory=list)


class ObjectConfig(_Section):
    aliases: list[str] = Field(default_factory=list)
    # Instruction given to the VLA policy for "pick up all <object>".
    vla_task: str


class MockNavigationConfig(_Section):
    outbound: MockScenario = MockScenario.SUCCESS
    return_: MockScenario = Field(default=MockScenario.SUCCESS, alias="return")
    cancel: MockCancel = MockCancel.CONFIRMED
    step_delay_s: float = 0.5
    capture_fails: bool = False
    inject_stale: bool = False

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class NavigationConfig(_Section):
    adapter: Literal["mock", "real"] = "mock"
    ack_timeout_s: float = 5.0
    execution_timeout_s: float = 300.0
    cancel_timeout_s: float = 10.0
    max_response_age_s: float = 5.0
    mock: MockNavigationConfig = Field(default_factory=MockNavigationConfig)
    # Settings for the future real adapter. Unused: selecting adapter 'real' fails at startup.
    real: dict = Field(default_factory=dict)


class MockAdjustmentConfig(_Section):
    outcome: Literal["ready", "fault", "stop_unconfirmed"] = "ready"
    duration_s: float = 0.5


class AlignToTableConfig(_Section):
    """Runs the adjustment repository's align_to_table.py as a subprocess."""

    workdir: str = "/home/hche984/determ/XLeRobot/software/examples/table_alignment"
    python: str = "/home/hche984/determ/XLeRobot/.venv/bin/python"
    script: str = "align_to_table.py"
    # Arguments for every table (ports, camera, axes, --no-head ...). Per-table arguments are appended.
    args: list[str] = Field(default_factory=lambda: ["--axes", "heading,lateral,distance"])
    # Measure and print the first planned pulse only. Needs the camera, never moves the base.
    dry_run: bool = True
    # Must exceed the script's own --timeout-s (120 s by default) times (1 + --retries).
    timeout_s: float = 180.0
    stop_grace_s: float = 15.0


class AdjustmentConfig(_Section):
    adapter: Literal["mock", "align_to_table"] = "mock"
    mock: MockAdjustmentConfig = Field(default_factory=MockAdjustmentConfig)
    align_to_table: AlignToTableConfig = Field(default_factory=AlignToTableConfig)


class MockVlaConfig(_Section):
    outcome: Literal["completed", "fault", "stop_unconfirmed"] = "completed"
    duration_s: float = 0.5


class LerobotRolloutConfig(_Section):
    """Runs lerobot-rollout (lerobot 0.7.0) from the XLeRobot environment as a subprocess."""

    executable: str = "/home/hche984/determ/XLeRobot/.venv/bin/lerobot-rollout"
    workdir: str = "/home/hche984/determ/XLeRobot"
    policy_path: str = "/home/hche984/determ/robot_application/models/pi05_base"
    # Robot arguments, e.g. --robot.type=xlerobot_nohead --robot.port1=... --robot.cameras={...}
    robot_args: list[str] = Field(default_factory=lambda: ["--robot.type=xlerobot_nohead"])
    extra_args: list[str] = Field(
        default_factory=lambda: ["--strategy.type=base", "--inference.type=rtc", "--play_sounds=false"]
    )
    # The rollout has no notion of "done": it runs for this long and stops.
    duration_s: float = 120.0
    # Extra time for model loading and teardown before the application gives up on the process.
    startup_margin_s: float = 300.0
    stop_grace_s: float = 30.0


class VlaConfig(_Section):
    adapter: Literal["mock", "lerobot_rollout"] = "mock"
    mock: MockVlaConfig = Field(default_factory=MockVlaConfig)
    lerobot_rollout: LerobotRolloutConfig = Field(default_factory=LerobotRolloutConfig)


Answer = Literal["yes", "no", "unknown"]


class VerificationConfig(_Section):
    """How the two conditions no repository can measure are established.

    'operator': a person is asked. 'simulated': a fixed answer, for mock runs and tests only.
    """

    cups_cleared: Literal["operator", "simulated"] = "simulated"
    travel_ready: Literal["operator", "simulated"] = "simulated"
    simulated_cups_cleared: Answer = "yes"
    simulated_travel_ready: Answer = "yes"


class RecoveryConfig(_Section):
    # After a failure at the table, drive back to the start if (and only if) travel readiness is confirmed.
    return_after_manipulation_failure: bool = False


class SafetyConfig(_Section):
    # Real base or arm motion needs this AND --confirm-real-motion on the command line.
    allow_real_motion: bool = False


class AppConfig(_Section):
    ollama: OllamaConfig = Field(default_factory=OllamaConfig)
    tables: dict[str, TableConfig]
    objects: dict[str, ObjectConfig]
    navigation: NavigationConfig = Field(default_factory=NavigationConfig)
    adjustment: AdjustmentConfig = Field(default_factory=AdjustmentConfig)
    vla: VlaConfig = Field(default_factory=VlaConfig)
    verification: VerificationConfig = Field(default_factory=VerificationConfig)
    recovery: RecoveryConfig = Field(default_factory=RecoveryConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    log_dir: str = "logs"
    runtime_dir: str = "runtime"

    @property
    def adjustment_moves_robot(self) -> bool:
        return self.adjustment.adapter == "align_to_table" and not self.adjustment.align_to_table.dry_run

    @property
    def vla_moves_robot(self) -> bool:
        return self.vla.adapter == "lerobot_rollout"

    @property
    def moves_robot(self) -> bool:
        return self.adjustment_moves_robot or self.vla_moves_robot

    @model_validator(mode="after")
    def _consistent(self) -> "AppConfig":
        if self.vla_moves_robot and not self.adjustment_moves_robot:
            raise ValueError(
                "vla.adapter is 'lerobot_rollout' but adjustment is mock or dry-run: the arms would move "
                "at a table the base was never aligned to. Use the mock VLA, or run the real adjustment."
            )
        real_stage = self.moves_robot
        for name in ("cups_cleared", "travel_ready"):
            if real_stage and getattr(self.verification, name) == "simulated":
                raise ValueError(
                    f"verification.{name} is 'simulated' while a real adjustment or VLA stage is "
                    "configured. Use 'operator': no repository can measure this."
                )
        return self

    def mock_components(self) -> list[str]:
        """Every part of the pipeline that is simulated in this configuration."""
        out = []
        if self.navigation.adapter == "mock":
            out.append("navigation")
        if self.adjustment.adapter == "mock":
            out.append("adjustment")
        elif self.adjustment.align_to_table.dry_run:
            out.append("adjustment (dry-run: measures only)")
        if self.vla.adapter == "mock":
            out.append("vla")
        if self.verification.cups_cleared == "simulated":
            out.append("cups-cleared verification")
        if self.verification.travel_ready == "simulated":
            out.append("travel-readiness confirmation")
        return out


def load_config(path: str | Path) -> AppConfig:
    path = Path(path)
    with path.open() as f:
        data = yaml.safe_load(f) or {}
    config = AppConfig.model_validate(data)
    base = path.resolve().parent.parent if path.resolve().parent.name == "config" else Path.cwd()
    for field in ("log_dir", "runtime_dir"):
        value = Path(getattr(config, field))
        if not value.is_absolute():
            setattr(config, field, str(base / value))
    return config


def find_default_config() -> Optional[Path]:
    for candidate in (Path.cwd() / "config" / "default.yaml", Path(__file__).resolve().parents[2] / "config" / "default.yaml"):
        if candidate.exists():
            return candidate
    return None

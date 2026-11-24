"""Application configuration, loaded from YAML and checked at startup."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .navigation.contract import ExecutionMode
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
    # Region id of this table in the VLN navigation service (GET /regions). Required with navigation.adapter: http.
    navigation_region: Optional[str] = None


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
    ready: bool = True  # false: the readiness check reports not ready, so CHECK_NAVIGATION fails

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class HttpNavigationConfig(_Section):
    """The VLN navigation HTTP API (room-map web/nav_api.py, api_version 1.0)."""

    # Already ends in /api/v1. The adapter appends only the route (/health, /navigation, ...).
    base_url: str = "http://localhost:8000/api/v1"
    poll_interval_s: float = Field(default=0.5, gt=0)
    request_timeout_s: float = Field(default=5.0, gt=0)
    # How often an unanswered POST is repeated, always with the same operation_id and identical body.
    submit_retries: int = Field(default=2, ge=0)
    # Polls of an accepted operation failing for this long end it as CONNECTION_LOST.
    connection_loss_timeout_s: float = Field(default=10.0, gt=0)
    # 'expected': goals carry navigation.expected_execution_mode, so the server refuses them without moving
    # when its ARM state selects another mode. 'auto': goals take whatever mode the server is in; the client
    # still refuses any response in a mode other than the expected one.
    request_mode: Literal["expected", "auto"] = "expected"


class NavigationConfig(_Section):
    adapter: Literal["mock", "http"] = "mock"
    # What navigation is expected to move. 'physical' drives the real base and counts as real robot motion.
    expected_execution_mode: ExecutionMode = ExecutionMode.SIMULATION
    ack_timeout_s: float = 5.0
    # Deadline for one navigation operation, from acceptance to final result.
    execution_timeout_s: float = 300.0
    cancel_timeout_s: float = 10.0
    max_response_age_s: float = 5.0
    # Ask navigation to free the wheel port (POST /base/release) after arriving at the table, so the
    # adjustment and the VLA can drive the base, and to take it back (POST /base/acquire) before returning.
    # Needs the room-map robot-app integration branch. Required for a physical run with real stages.
    base_handover: bool = False
    # Back at the saved start, turn to the heading the robot had when the task began. False sends
    # target.match_heading: false: it stops at the start spot facing however it arrived (no final turn).
    # Needs room-map feature/robot-app-integration from 2026-11-24; an older service ignores the field.
    return_match_heading: bool = True
    mock: MockNavigationConfig = Field(default_factory=MockNavigationConfig)
    http: HttpNavigationConfig = Field(default_factory=HttpNavigationConfig)

    @property
    def request_execution_mode(self) -> str:
        """The execution_mode the HTTP adapter puts in goal requests."""
        return self.expected_execution_mode.value if self.http.request_mode == "expected" else "auto"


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


class MockBackOffConfig(_Section):
    outcome: Literal["done", "fault", "stop_unconfirmed"] = "done"
    duration_s: float = 0.2


class WheelBackOffConfig(_Section):
    """Runs scripts/back_off.py with the XLeRobot Python; it opens the wheel port itself."""

    python: str = "/home/hche984/determ/XLeRobot/.venv/bin/python"
    script: str = str(Path(__file__).resolve().parents[2] / "scripts" / "back_off.py")
    port: str = "/dev/serial/by-id/usb-1a86_USB_Single_Serial_5B14114980-if00"
    speed_mps: float = Field(0.05, gt=0, le=0.08)
    timeout_s: float = 30.0
    stop_grace_s: float = 10.0


class BackOffConfig(_Section):
    """Reverse straight back (-x) before the return leg, so the robot clears the table before it turns.

    'off': no back-off stage. 'mock': simulated. 'wheels': real, needs the wheel port (navigation.base_handover
    with physical navigation).
    """

    adapter: Literal["off", "mock", "wheels"] = "off"
    distance_m: float = Field(0.15, gt=0, le=0.30)
    mock: MockBackOffConfig = Field(default_factory=MockBackOffConfig)
    wheels: WheelBackOffConfig = Field(default_factory=WheelBackOffConfig)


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
    # BENCH OVERRIDE: real adjustment and/or VLA with MOCK navigation, for a robot placed at the table by hand.
    # Valid only with navigation.adapter: mock. Simulation-mode HTTP navigation never allows real stages.
    allow_real_stages_without_navigation_motion: bool = False


class AppConfig(_Section):
    ollama: OllamaConfig = Field(default_factory=OllamaConfig)
    tables: dict[str, TableConfig]
    objects: dict[str, ObjectConfig]
    navigation: NavigationConfig = Field(default_factory=NavigationConfig)
    adjustment: AdjustmentConfig = Field(default_factory=AdjustmentConfig)
    vla: VlaConfig = Field(default_factory=VlaConfig)
    back_off: BackOffConfig = Field(default_factory=BackOffConfig)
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
    def back_off_moves_robot(self) -> bool:
        return self.back_off.adapter == "wheels"

    @property
    def navigation_moves_robot(self) -> bool:
        return self.navigation.expected_execution_mode is ExecutionMode.PHYSICAL

    @property
    def moves_robot(self) -> bool:
        return self.navigation_moves_robot or self.adjustment_moves_robot or self.vla_moves_robot or self.back_off_moves_robot

    def navigation_region(self, table_id: str) -> str:
        """Where navigation is sent for a table: its navigation_region, else (mock only) the table id."""
        return self.tables[table_id].navigation_region or table_id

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
                    f"verification.{name} is 'simulated' while a stage that moves the real robot is "
                    "configured. Use 'operator': no repository can measure this."
                )
        nav = self.navigation
        bench = self.safety.allow_real_stages_without_navigation_motion
        if self.navigation_moves_robot and nav.adapter != "http":
            raise ValueError(
                "navigation.expected_execution_mode is 'physical' but navigation.adapter is not 'http': "
                "the mock moves nothing. Use the http adapter, or expect 'simulation'."
            )
        if bench and nav.adapter != "mock":
            raise ValueError(
                "safety.allow_real_stages_without_navigation_motion is a bench override for MOCK navigation "
                "only (robot placed at the table by hand). Remove it when navigation.adapter is 'http'."
            )
        real_stages = self.adjustment_moves_robot or self.vla_moves_robot or self.back_off_moves_robot
        if not self.navigation_moves_robot and real_stages and not bench:
            if nav.adapter == "http":
                raise ValueError(
                    "navigation runs in 'simulation' mode (virtual robot only), so the real robot is never "
                    "driven to the table: real adjustment, VLA and back-off are refused. Use the mock adjustment "
                    "(or align_to_table with dry_run: true), the mock VLA and a mock or no back-off."
                )
            raise ValueError(
                "real adjustment or VLA with mock navigation: the robot is not driven to the table. If it is "
                "placed there by hand, set safety.allow_real_stages_without_navigation_motion: true."
            )
        if nav.adapter == "http":
            missing = [table_id for table_id, table in self.tables.items() if not table.navigation_region]
            if missing:
                raise ValueError(
                    f"navigation.adapter is 'http' but these tables have no navigation_region: {', '.join(missing)}. "
                    "Set tables.<id>.navigation_region to a region id from GET /regions."
                )
        if self.navigation_moves_robot and real_stages and not nav.base_handover:
            raise ValueError(
                "physical navigation with a real adjustment, VLA or back-off needs navigation.base_handover: true. The "
                "room-map bridge holds the wheel port and writes zero speed to it many times a second, so "
                "nothing else can drive the base until navigation releases it."
            )
        if self.navigation_moves_robot:
            for section in ("adjustment", "vla"):
                if "adapter" not in getattr(self, section).model_fields_set:
                    raise ValueError(
                        f"navigation.expected_execution_mode is 'physical': set {section}.adapter explicitly "
                        "(a stage is never mocked implicitly while the real base moves)."
                    )
        return self

    def mock_components(self) -> list[str]:
        """Every part of the pipeline that is simulated in this configuration."""
        out = []
        if self.navigation.adapter == "mock":
            out.append("navigation")
        elif not self.navigation_moves_robot:
            out.append("navigation (simulation mode: virtual robot only)")
        if self.adjustment.adapter == "mock":
            out.append("adjustment")
        elif self.adjustment.align_to_table.dry_run:
            out.append("adjustment (dry-run: measures only)")
        if self.vla.adapter == "mock":
            out.append("vla")
        if self.back_off.adapter == "mock":
            out.append("back-off")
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

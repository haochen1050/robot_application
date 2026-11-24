"""Builds the application from configuration and runs commands through parse -> validate -> pipeline."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from .adapters import (
    AdjustmentAdapter,
    AlignToTableAdapter,
    BackOffAdapter,
    LerobotRolloutAdapter,
    MockAdjustmentAdapter,
    MockBackOffAdapter,
    MockVlaAdapter,
    VlaAdapter,
    WheelBackOffAdapter,
)
from .commands import Command
from .config import AppConfig
from .interlock import MotionBlock, TaskSlot
from .navigation import HttpNavigationAdapter, MockNavigationAdapter, NavigationAdapter
from .ollama_client import OllamaClient
from .operator import ConsoleOperator, FixedOperator, Operator, answer_from_config
from .orchestrator import Orchestrator, Stage, StageRecord, TaskReport, new_task_id
from .parser import ParseError, TaskParser
from .tasklog import TaskLog
from .validation import validate, validate_command


class RealMotionNotConfirmedError(RuntimeError):
    pass


def build_navigation(config: AppConfig) -> NavigationAdapter:
    """Builds the adapter. Contacts nothing: the HTTP adapter makes no request until it is used."""
    nav = config.navigation
    regions = {table_id: config.navigation_region(table_id) for table_id in config.tables}
    if nav.adapter == "mock":
        mock = nav.mock
        return MockNavigationAdapter(
            outbound=mock.outbound, return_=mock.return_, cancel=mock.cancel, step_delay_s=mock.step_delay_s,
            capture_fails=mock.capture_fails, inject_stale=mock.inject_stale,
            regions=list(regions.values()), ready=mock.ready,
        )
    http = nav.http
    return HttpNavigationAdapter(
        base_url=http.base_url, regions_by_table=regions, request_execution_mode=nav.request_execution_mode,
        poll_interval_s=http.poll_interval_s, request_timeout_s=http.request_timeout_s,
        submit_retries=http.submit_retries, connection_loss_timeout_s=http.connection_loss_timeout_s,
        return_match_heading=nav.return_match_heading,
    )


def build_adjustment(config: AppConfig) -> AdjustmentAdapter:
    if config.adjustment.adapter == "mock":
        return MockAdjustmentAdapter(config.adjustment.mock)
    return AlignToTableAdapter(config.adjustment.align_to_table, Path(config.log_dir) / "subprocess")


def build_vla(config: AppConfig) -> VlaAdapter:
    if config.vla.adapter == "mock":
        return MockVlaAdapter(config.vla.mock)
    return LerobotRolloutAdapter(config.vla.lerobot_rollout, Path(config.log_dir) / "subprocess")


def build_back_off(config: AppConfig) -> Optional[BackOffAdapter]:
    if config.back_off.adapter == "off":
        return None
    if config.back_off.adapter == "mock":
        return MockBackOffAdapter(config.back_off)
    return WheelBackOffAdapter(config.back_off, Path(config.log_dir) / "subprocess")


def build_operator(mode: str, simulated_answer: str) -> Operator:
    return ConsoleOperator() if mode == "operator" else FixedOperator(answer_from_config(simulated_answer))


class RobotApplication:
    def __init__(self, config: AppConfig, confirm_real_motion: bool = False,
                 parser: Optional[TaskParser] = None) -> None:
        self.config = config
        if config.moves_robot and not (config.safety.allow_real_motion and confirm_real_motion):
            raise RealMotionNotConfirmedError(
                "This configuration can move the real robot (physical navigation, or adjustment, VLA or "
                "back-off that are not mock). That needs both safety.allow_real_motion: true in the configuration and "
                "--confirm-real-motion on the command line."
            )
        self.navigation = build_navigation(config)
        self.adjustment = build_adjustment(config)
        self.vla = build_vla(config)
        self.back_off = build_back_off(config)
        self.block = MotionBlock(config.runtime_dir)
        self.orchestrator = Orchestrator(
            config, self.navigation, self.adjustment, self.vla,
            cleared_operator=build_operator(config.verification.cups_cleared, config.verification.simulated_cups_cleared),
            travel_operator=build_operator(config.verification.travel_ready, config.verification.simulated_travel_ready),
            slot=TaskSlot(config.runtime_dir), block=self.block, log_dir=config.log_dir,
            back_off=self.back_off,
        )
        self._parser = parser

    @property
    def parser(self) -> TaskParser:
        if self._parser is None:
            ollama = self.config.ollama
            self._parser = TaskParser(OllamaClient(ollama.base_url, ollama.model, ollama.timeout_s))
        return self._parser

    def banner(self) -> str:
        simulated = self.config.mock_components()
        lines = ["robot-app pipeline"]
        config = self.config
        if self.navigation.is_mock:
            lines.append("*** MOCK NAVIGATION: no navigation stack is connected. Navigation results are simulated. ***")
        if config.moves_robot:
            lines.append("*** REAL ROBOT MOTION IS ENABLED for: "
                         + ", ".join(n for n, on in (("navigation", config.navigation_moves_robot),
                                                     ("adjustment", config.adjustment_moves_robot),
                                                     ("vla", config.vla_moves_robot),
                                                     ("back-off", config.back_off_moves_robot)) if on)
                         + " ***")
        expected = config.navigation.expected_execution_mode.value
        lines += [
            f"  navigation : {self.navigation.describe()}",
            f"  nav mode   : expected execution mode {expected}"
            + (" [REAL MOTION]" if config.navigation_moves_robot else " (virtual robot only, no real base motion)"),
            f"  adjustment : {self.adjustment.describe()}",
            f"  vla        : {self.vla.describe()}",
            f"  back-off   : {self.back_off.describe() if self.back_off else 'off (the return leg starts where the robot stands)'}",
            f"  cups check : {self.config.verification.cups_cleared}",
            f"  travel chk : {self.config.verification.travel_ready}",
            f"  parser     : Ollama {self.config.ollama.model} at {self.config.ollama.base_url}",
            f"  simulated  : {', '.join(simulated) if simulated else 'nothing'}",
        ]
        blocked = self.block.get()
        if blocked:
            lines.append(f"*** MOTION BLOCKED since {blocked.get('task_id')}: {blocked.get('reason')} ***")
        return "\n".join(lines)

    # ------------------------------------------------------------------ commands

    def _rejected(self, task_id: str, text: str, stages: list[StageRecord], stage: Stage, reason: str) -> TaskReport:
        log = TaskLog(task_id, self.config.log_dir)
        log.event("task_received", {"text": text})
        stages.append(StageRecord(stage.value, "failed", reason))
        for record in stages:
            log.event("stage", {"stage": record.stage, "status": record.status, "detail": record.detail})
        log.event("task_finished", {"success": False, "failed_stage": stage.value, "reason": reason})
        log.close()
        return TaskReport(task_id=task_id, success=False, text=text, failed_stage=stage.value, reason=reason,
                          stages=stages, simulated=self.config.mock_components(),
                          log_path=str(log.path) if log.path else None)

    def run_text(self, text: str) -> TaskReport:
        """Parse, validate and run one natural-language command."""
        task_id = new_task_id()
        stages: list[StageRecord] = []
        try:
            intent = self.parser.parse(text)
        except ParseError as e:
            return self._rejected(task_id, text, stages, Stage.PARSE_COMMAND, str(e))
        stages.append(StageRecord(Stage.PARSE_COMMAND.value, "ok", intent.model_dump_json(exclude={"reason"})))
        checked = validate(intent, text, self.config)
        if not checked.ok:
            return self._rejected(task_id, text, stages, Stage.VALIDATE_COMMAND, "; ".join(checked.errors))
        stages.append(StageRecord(Stage.VALIDATE_COMMAND.value, "ok", checked.command.model_dump_json()))
        return self.orchestrator.run(checked.command, text=text, task_id=task_id, pre_stages=stages)

    def run_command(self, command: Command) -> TaskReport:
        """Validate and run a command given through the typed interface, without the language model."""
        task_id = new_task_id()
        checked = validate_command(command, self.config)
        if not checked.ok:
            return self._rejected(task_id, command.model_dump_json(), [], Stage.VALIDATE_COMMAND, "; ".join(checked.errors))
        stages = [StageRecord(Stage.VALIDATE_COMMAND.value, "ok", command.model_dump_json())]
        return self.orchestrator.run(command, text="", task_id=task_id, pre_stages=stages)

    def close(self) -> None:
        self.navigation.close()

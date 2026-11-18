"""Pipeline orchestrator.

Full pipeline for "pick up all <object> at <table>":

  1. (parse and validate happen before the orchestrator, in ``app``)
  2. reserve a start reference for this task
  3. request navigation to the table, asking navigation to capture the start pose first
  4. wait for confirmed arrival and stopping
  5. run pose adjustment
  6. confirm adjustment finished, let go of the base, and the base is at the taught pose
  7. run the VLA rollout
  8. verify all target objects are cleared (separate from the rollout finishing)
  9. prepare for travel and confirm readiness
  10. request navigation back to the saved start reference
  11. wait for confirmed arrival and stopping
  12. report

Each stage starts only after the previous one has confirmed completion AND that its controller has stopped.
Anything rejected, failed, timed out or unknown blocks every later stage.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Optional

from .adapters import AdjustmentAdapter, VlaAdapter
from .commands import Command, NavigateCommand, PickUpAllCommand
from .config import AppConfig
from .interlock import MotionBlock, TaskSlot
from .navigation import (
    NavigationAdapter,
    NavigationClient,
    NavigationRequest,
    NavOutcome,
    NavOutcomeKind,
    NavTimeouts,
    StartReference,
    TargetType,
)
from .operator import Operator
from .tasklog import TaskLog


class Stage(str, Enum):
    PARSE_COMMAND = "PARSE_COMMAND"
    VALIDATE_COMMAND = "VALIDATE_COMMAND"
    START_TASK = "START_TASK"
    NAVIGATE_TO_TABLE = "NAVIGATE_TO_TABLE"
    ADJUST_POSE = "ADJUST_POSE"
    CONFIRM_MANIPULATION_READY = "CONFIRM_MANIPULATION_READY"
    VLA_PICK = "VLA_PICK"
    VERIFY_CLEARED = "VERIFY_CLEARED"
    PREPARE_FOR_TRAVEL = "PREPARE_FOR_TRAVEL"
    RETURN_TO_START = "RETURN_TO_START"


# Stages where the robot is standing at the table.
_AT_TABLE = (Stage.ADJUST_POSE, Stage.CONFIRM_MANIPULATION_READY, Stage.VLA_PICK, Stage.VERIFY_CLEARED, Stage.PREPARE_FOR_TRAVEL)


@dataclass
class StageRecord:
    stage: str
    status: str  # "ok" | "failed"
    detail: str = ""
    simulated: bool = False


@dataclass
class TaskReport:
    task_id: str
    success: bool
    command: Optional[dict[str, Any]] = None
    text: str = ""
    failed_stage: Optional[str] = None
    reason: str = ""
    stages: list[StageRecord] = field(default_factory=list)
    # Parts of this run that were simulated. A success with entries here is not a real-robot success.
    simulated: list[str] = field(default_factory=list)
    start_reference: Optional[str] = None
    recovery: Optional[str] = None
    motion_blocked: Optional[str] = None
    log_path: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def summary(self) -> str:
        sim = f" [SIMULATED: {', '.join(self.simulated)}]" if self.simulated else ""
        if self.success:
            head = f"SUCCESS{sim}: {self.task_id}"
        else:
            head = f"FAILED{sim}: {self.task_id} at {self.failed_stage}: {self.reason}"
        lines = [head]
        for record in self.stages:
            mark = "ok    " if record.status == "ok" else "FAILED"
            tag = " (simulated)" if record.simulated else ""
            lines.append(f"  {mark} {record.stage}{tag}{': ' + record.detail if record.detail else ''}")
        if self.recovery:
            lines.append(f"  recovery: {self.recovery}")
        if self.motion_blocked:
            lines.append(f"  MOTION BLOCKED: {self.motion_blocked}")
            lines.append("  Check the robot, then run: robot-app clear-motion-block")
        if self.log_path:
            lines.append(f"  log: {self.log_path}")
        return "\n".join(lines)


class _StageFailed(Exception):
    def __init__(self, stage: Stage, reason: str, simulated: bool = False) -> None:
        super().__init__(reason)
        self.stage = stage
        self.reason = reason
        self.simulated = simulated


def new_task_id() -> str:
    return f"task_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(2)}"


class Orchestrator:
    def __init__(
        self,
        config: AppConfig,
        navigation: NavigationAdapter,
        adjustment: AdjustmentAdapter,
        vla: VlaAdapter,
        cleared_operator: Operator,
        travel_operator: Operator,
        slot: Optional[TaskSlot] = None,
        block: Optional[MotionBlock] = None,
        log_dir: Optional[str] = None,
    ) -> None:
        self.config = config
        self.navigation = navigation
        self.adjustment = adjustment
        self.vla = vla
        self.cleared_operator = cleared_operator
        self.travel_operator = travel_operator
        self.slot = slot or TaskSlot(None)
        self.block = block or MotionBlock(None)
        self.log_dir = log_dir
        self._operation_counter = 0
        self.last_log: Optional[TaskLog] = None

    # ------------------------------------------------------------------ entry point

    def run(self, command: Command, text: str = "", task_id: Optional[str] = None,
            pre_stages: Optional[list[StageRecord]] = None) -> TaskReport:
        task_id = task_id or new_task_id()
        report = TaskReport(
            task_id=task_id, success=False, command=command.model_dump(), text=text,
            stages=list(pre_stages or []), simulated=self.config.mock_components(),
        )
        log = TaskLog(task_id, self.log_dir)
        self.last_log = log
        report.log_path = str(log.path) if log.path else None
        log.event("task_received", {"command": report.command, "text": text, "simulated": report.simulated})

        blocked = self.block.get()
        if blocked is not None:
            return self._refuse(report, log, f"motion is blocked since task {blocked.get('task_id')}: {blocked.get('reason')}")
        if not self.slot.acquire(task_id):
            return self._refuse(report, log, f"another task is running ({self.slot.owner or 'in another process'}); one task at a time")

        try:
            self._record(report, log, Stage.START_TASK, "ok", "robot reserved for this task")
            if isinstance(command, NavigateCommand):
                self._navigate_only(command, report, log)
            elif isinstance(command, PickUpAllCommand):
                self._pick_up_all(command, report, log)
            else:  # pragma: no cover - the typed interface has no other command
                raise _StageFailed(Stage.START_TASK, f"unsupported command type {type(command).__name__}")
            report.success = True
        except _StageFailed as failure:
            report.failed_stage = failure.stage.value
            report.reason = failure.reason
            self._record(report, log, failure.stage, "failed", failure.reason, failure.simulated)
        finally:
            blocked = self.block.get()
            if blocked is not None:
                report.motion_blocked = blocked.get("reason")
            log.event("task_finished", {
                "success": report.success, "failed_stage": report.failed_stage, "reason": report.reason,
                "recovery": report.recovery, "motion_blocked": report.motion_blocked, "simulated": report.simulated,
            })
            log.close()
            self.slot.release()
        return report

    def _refuse(self, report: TaskReport, log: TaskLog, reason: str) -> TaskReport:
        report.failed_stage = Stage.START_TASK.value
        report.reason = reason
        self._record(report, log, Stage.START_TASK, "failed", reason)
        blocked = self.block.get()
        report.motion_blocked = blocked.get("reason") if blocked else None
        log.event("task_finished", {"success": False, "failed_stage": report.failed_stage, "reason": reason})
        log.close()
        return report

    @staticmethod
    def _record(report: TaskReport, log: TaskLog, stage: Stage, status: str, detail: str = "", simulated: bool = False) -> None:
        report.stages.append(StageRecord(stage.value, status, detail, simulated))
        log.event("stage", {"stage": stage.value, "status": status, "detail": detail, "simulated": simulated})

    # ------------------------------------------------------------------ navigation

    def _client(self, log: TaskLog) -> NavigationClient:
        nav = self.config.navigation
        return NavigationClient(
            self.navigation,
            NavTimeouts(nav.ack_timeout_s, nav.execution_timeout_s, nav.cancel_timeout_s, nav.max_response_age_s),
            event=log.event,
        )

    def _next_operation_id(self) -> str:
        self._operation_counter += 1
        return f"nav_{self._operation_counter:03d}"

    def _navigate(self, stage: Stage, request: NavigationRequest, log: TaskLog) -> NavOutcome:
        """Run one navigation operation. Returns only on confirmed arrival and stop; otherwise raises."""
        client = self._client(log)
        try:
            outcome = client.execute(request)
        except KeyboardInterrupt:
            outcome = NavOutcome(NavOutcomeKind.INTERRUPTED, request, reason="interrupted by the operator")
        log.event("nav_outcome", {"operation_id": request.operation_id, "outcome": outcome.kind.value, "reason": outcome.reason})
        if outcome.ok:
            return outcome

        reason = outcome.reason
        if outcome.base_stopped is not True:
            # Not confirmed stopped (timeout, no acknowledgement, stop not reported). Ask navigation to
            # cancel; that request is not itself evidence that the robot stopped.
            cancel = client.cancel(request, reason)
            if cancel.confirmed:
                reason += "; cancellation confirmed, base stopped"
            else:
                reason += f"; {cancel.reason}"
                self.block.set(request.task_id, f"navigation {request.operation_id}: base stop not confirmed ({cancel.reason})")
                log.event("motion_blocked", {"reason": cancel.reason})
        raise _StageFailed(stage, reason, simulated=self.navigation.is_mock)

    def _navigate_only(self, command: NavigateCommand, report: TaskReport, log: TaskLog) -> None:
        request = NavigationRequest(
            task_id=report.task_id, operation_id=self._next_operation_id(),
            target_type=TargetType.TABLE, target_id=command.table_id,
        )
        outcome = self._navigate(Stage.NAVIGATE_TO_TABLE, request, log)
        self._record(report, log, Stage.NAVIGATE_TO_TABLE, "ok", f"arrived at {command.table_id} and stopped ({outcome.reason})", self.navigation.is_mock)

    # ------------------------------------------------------------------ full pipeline

    def _pick_up_all(self, command: PickUpAllCommand, report: TaskReport, log: TaskLog) -> None:
        task_id = report.task_id
        table = self.config.tables[command.table_id]
        thing = self.config.objects[command.object]

        # 2-4. Outbound navigation. Navigation captures the start pose before moving; acceptance means it did.
        reference_name = f"{task_id}_start"
        outbound = NavigationRequest(
            task_id=task_id, operation_id=self._next_operation_id(),
            target_type=TargetType.TABLE, target_id=command.table_id,
            capture_start_reference=reference_name,
        )
        self._navigate(Stage.NAVIGATE_TO_TABLE, outbound, log)
        start = StartReference(reference_id=reference_name, task_id=task_id, session_id=self.navigation.session_id())
        report.start_reference = reference_name
        log.event("start_reference_captured", {"reference": reference_name, "session_id": start.session_id, "simulated": self.navigation.is_mock})
        self._record(report, log, Stage.NAVIGATE_TO_TABLE, "ok",
                     f"arrived at {command.table_id} and stopped; start pose saved as '{reference_name}'", self.navigation.is_mock)

        try:
            self._work_at_table(command, table.adjustment_args, thing.vla_task, report, log)
        except _StageFailed as failure:
            report.recovery = self._recover(failure, start, report, log)
            raise

        # 10-11. Return to the saved start.
        self._return(start, report, log)
        self._record(report, log, Stage.RETURN_TO_START, "ok", f"back at '{start.reference_id}' and stopped", self.navigation.is_mock)

    def _work_at_table(self, command: PickUpAllCommand, table_args: list[str], instruction: str,
                       report: TaskReport, log: TaskLog) -> None:
        task_id = report.task_id

        # 5. Pose adjustment. The adapter returns only once the controller has exited.
        log.event("adjustment_started", {"table": command.table_id, "adapter": self.adjustment.describe()})
        adjusted = self.adjustment.run(task_id, command.table_id, table_args)
        log.event("adjustment_finished", {"ready": adjusted.ready, "stopped": adjusted.stopped, "reason": adjusted.reason,
                                          "simulated": adjusted.simulated, "details": adjusted.details})
        if adjusted.stopped is not True:
            self._block(task_id, log, f"adjustment: base stop not confirmed ({adjusted.reason})")
            raise _StageFailed(Stage.ADJUST_POSE, adjusted.reason, adjusted.simulated)
        if not adjusted.ready:
            raise _StageFailed(Stage.ADJUST_POSE, adjusted.reason, adjusted.simulated)
        self._record(report, log, Stage.ADJUST_POSE, "ok", adjusted.reason, adjusted.simulated)

        # 6. Handover: adjustment finished, stopped and released the base before the VLA may start.
        self._record(report, log, Stage.CONFIRM_MANIPULATION_READY, "ok",
                     "adjustment controller exited with the base stopped at the taught pose", adjusted.simulated)

        # 7. VLA rollout.
        log.event("vla_started", {"instruction": instruction, "adapter": self.vla.describe()})
        rollout = self.vla.run(task_id, instruction)
        log.event("vla_finished", {"completed": rollout.completed, "stopped": rollout.stopped, "reason": rollout.reason,
                                   "simulated": rollout.simulated, "details": rollout.details})
        if rollout.stopped is not True:
            self._block(task_id, log, f"VLA: rollout stop not confirmed ({rollout.reason})")
            raise _StageFailed(Stage.VLA_PICK, rollout.reason, rollout.simulated)
        if not rollout.completed:
            raise _StageFailed(Stage.VLA_PICK, rollout.reason, rollout.simulated)
        self._record(report, log, Stage.VLA_PICK, "ok",
                     f"{rollout.reason} (rollout completion only; clearing is checked next)", rollout.simulated)

        # 8. Clearing is a separate question from the rollout finishing.
        cleared = self.cleared_operator.confirm(
            f"The policy rollout has finished. Are ALL {command.object}s cleared from {command.table_id}?"
        )
        log.event("cleared_check", {"answer": cleared, "source": "simulated" if self.cleared_operator.simulated else "operator"})
        if cleared is not True:
            why = (f"{command.object}s remain on {command.table_id}" if cleared is False
                   else f"whether all {command.object}s are cleared is unknown")
            raise _StageFailed(Stage.VERIFY_CLEARED, why, self.cleared_operator.simulated)
        self._record(report, log, Stage.VERIFY_CLEARED, "ok",
                     f"all {command.object}s cleared ({'simulated answer' if self.cleared_operator.simulated else 'confirmed by the operator'})",
                     self.cleared_operator.simulated)

        # 9. Travel readiness.
        self._confirm_travel_ready(report, log)

    def _confirm_travel_ready(self, report: TaskReport, log: TaskLog) -> None:
        preparation = self.vla.prepare_for_travel()
        log.event("travel_preparation", {"performed": preparation.performed, "note": preparation.note})
        if preparation.performed is False:
            raise _StageFailed(Stage.PREPARE_FOR_TRAVEL, f"could not prepare for travel: {preparation.note}", self.vla.is_mock)
        ready = self.travel_operator.confirm(
            f"{preparation.note} Are the arms stowed and is the robot clear of the table and safe to drive?"
        )
        log.event("travel_ready_check", {"answer": ready, "source": "simulated" if self.travel_operator.simulated else "operator"})
        if ready is not True:
            why = "the robot is not ready for travel" if ready is False else "travel readiness is unknown"
            raise _StageFailed(Stage.PREPARE_FOR_TRAVEL, why, self.travel_operator.simulated)
        self._record(report, log, Stage.PREPARE_FOR_TRAVEL, "ok",
                     f"ready for travel ({'simulated answer' if self.travel_operator.simulated else 'confirmed by the operator'})",
                     self.travel_operator.simulated)

    def _return(self, start: StartReference, report: TaskReport, log: TaskLog) -> None:
        current = self.navigation.session_id()
        if not start.valid or current != start.session_id:
            start.valid = False
            log.event("start_reference_invalidated", {"reference": start.reference_id, "captured_in": start.session_id, "current_session": current})
            raise _StageFailed(
                Stage.RETURN_TO_START,
                f"start reference '{start.reference_id}' is no longer valid (navigation session changed); "
                "not substituting any other location",
                self.navigation.is_mock,
            )
        request = NavigationRequest(
            task_id=report.task_id, operation_id=self._next_operation_id(),
            target_type=TargetType.SAVED_START, target_id=start.reference_id,
        )
        self._navigate(Stage.RETURN_TO_START, request, log)

    # ------------------------------------------------------------------ failure handling

    def _block(self, task_id: str, log: TaskLog, reason: str) -> None:
        self.block.set(task_id, reason)
        log.event("motion_blocked", {"reason": reason})

    def _recover(self, failure: _StageFailed, start: StartReference, report: TaskReport, log: TaskLog) -> str:
        """After a failure at the table: stay put unless a return is configured AND travel is confirmed safe."""
        if failure.stage not in _AT_TABLE:
            return "not applicable"
        if not self.config.recovery.return_after_manipulation_failure:
            outcome = "no automatic return (recovery.return_after_manipulation_failure is off); robot left at the table"
        elif self.block.get() is not None:
            outcome = "no return: motion is blocked"
        elif failure.stage is Stage.PREPARE_FOR_TRAVEL:
            outcome = "no return: travel readiness was not confirmed"
        else:
            try:
                self._confirm_travel_ready(report, log)
                self._return(start, report, log)
                self._record(report, log, Stage.RETURN_TO_START, "ok",
                             f"recovery: back at '{start.reference_id}' and stopped", self.navigation.is_mock)
                outcome = "returned to the start after the failure"
            except _StageFailed as second:
                self._record(report, log, second.stage, "failed", f"recovery: {second.reason}", second.simulated)
                outcome = f"return not completed: {second.stage.value}: {second.reason}"
        log.event("recovery", {"outcome": outcome})
        return outcome

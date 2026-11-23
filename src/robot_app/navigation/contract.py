"""Transport-independent navigation contract.

These are the application's own types. ``mock.py`` implements them directly; ``real.py`` maps them onto the
VLN navigation HTTP API (room-map ``web/nav_api.py``, api_version 1.0). See docs/NAVIGATION_CONTRACT.md.

Three requests go to navigation (navigate to a table, return to the saved start, cancel) and three kinds of
response come back (goal acknowledgement, execution feedback, final result). Every response carries the
task and operation IDs it belongs to, a timestamp, and the execution mode navigation ran it in.

A condition that navigation did not report is ``None`` here, which means UNKNOWN. It is never read as true.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class TargetType(str, Enum):
    TABLE = "TABLE"
    SAVED_START = "SAVED_START"


class ExecutionMode(str, Enum):
    """What navigation moves. The application states the mode it expects; navigation reports the one it used."""

    SIMULATION = "simulation"  # the virtual robot only
    PHYSICAL = "physical"  # the real base


class TerminalStatus(str, Enum):
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_STATUSES = frozenset(s.value for s in TerminalStatus)

# Feedback statuses (RUNNING, CANCELLING) are not terminal. Neither is proof that anything stopped.
NON_TERMINAL_STATUSES = ("RUNNING", "CANCELLING")

# Phases the VLN API reports. Feedback carries the phase as a plain string, so navigation can add more.
KNOWN_PHASES = ("PLANNING", "MOVING", "TURNING", "RECOVERING", "STOPPING", "IDLE")


class _Wire(BaseModel):
    # Unknown fields are kept, not rejected: navigation may add telemetry later.
    model_config = ConfigDict(extra="allow")


# ------------------------------------------------------------------ requests


class NavigationRequest(_Wire):
    """Navigate to a table, or back to a saved starting pose.

    ``capture_start_reference``: ask navigation to capture the robot's current pose BEFORE moving and to
    store it under this opaque name. Accepting such a request means the pose was captured. If capture
    fails, navigation must reject the request without moving.

    ``target_type == SAVED_START``: ``target_id`` is a reference captured that way.
    """

    task_id: str
    operation_id: str
    target_type: TargetType
    target_id: str
    capture_start_reference: Optional[str] = None

    @model_validator(mode="after")
    def _no_capture_on_return(self) -> "NavigationRequest":
        if self.target_type is TargetType.SAVED_START and self.capture_start_reference is not None:
            raise ValueError("a SAVED_START request cannot also capture a start reference")
        return self

    def to_wire(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


class CancelRequest(_Wire):
    """Cancel one operation. Sending this is not the same as the robot having stopped.

    Cancellation is confirmed only by a final result for ``operation_id`` with status CANCELLED (or any
    terminal status), ``base_stopped`` true and ``control_released`` true.
    """

    task_id: str
    operation_id: str
    reason: str = ""

    def to_wire(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


# ------------------------------------------------------------------ responses


class _Response(_Wire):
    task_id: str
    operation_id: str
    # When navigation produced this response. Used to drop stale responses.
    timestamp: datetime
    message: str = ""
    # The mode navigation ran this operation in. None: not reported, which never matches the expected mode.
    execution_mode: Optional[str] = None

    @field_validator("timestamp")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)

    def age_s(self, now: Optional[datetime] = None) -> float:
        return ((now or utc_now()) - self.timestamp).total_seconds()

    def to_wire(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


class GoalAck(_Response):
    """Whether the request was accepted. Acceptance does not mean arrival.

    ``start_reference``: on an accepted request that asked for a capture, the reference navigation stored.
    """

    kind: Literal["ack"] = "ack"
    accepted: bool
    start_reference: Optional[str] = None
    error_code: Optional[str] = None

    @model_validator(mode="after")
    def _rejection_needs_reason(self) -> "GoalAck":
        if not self.accepted and not self.message.strip():
            raise ValueError("a rejection must include a reason in 'message'")
        return self


class ExecutionFeedback(_Response):
    """What navigation is doing (status RUNNING or CANCELLING). No pose, distance or velocity is required."""

    kind: Literal["feedback"] = "feedback"
    status: str = "RUNNING"
    phase: str = ""
    sequence: Optional[int] = None


class FinalResult(_Response):
    """How the operation ended. ``goal_reached``, ``base_stopped`` and ``control_released`` are None when
    not reported."""

    kind: Literal["final"] = "final"
    status: TerminalStatus
    goal_reached: Optional[bool] = None
    base_stopped: Optional[bool] = None
    # Navigation has stopped commanding the base for this operation.
    control_released: Optional[bool] = None
    error_code: Optional[str] = None

    @property
    def stop_confirmed(self) -> bool:
        """The base stopped and navigation let go of it. Needed before any other component may move."""
        return self.base_stopped is True and self.control_released is True

    @property
    def handover_ready(self) -> bool:
        """The only condition under which adjustment may start or a return counts as complete."""
        return self.status is TerminalStatus.SUCCEEDED and self.goal_reached is True and self.stop_confirmed


NavResponse = Union[GoalAck, ExecutionFeedback, FinalResult]


class MalformedResponseError(ValueError):
    """A navigation response that does not fit the contract. It is dropped, never guessed at."""


def parse_response(data: dict[str, Any]) -> NavResponse:
    """Turn one decoded message into a typed response.

    The three categories are told apart by their fields, as in the original task brief: ``accepted`` marks an
    acknowledgement, a terminal ``status`` marks a final result, anything else with a ``status`` is feedback.
    """
    if not isinstance(data, dict):
        raise MalformedResponseError(f"expected an object, got {type(data).__name__}")
    data = {k: v for k, v in data.items() if k != "kind"}
    try:
        if "accepted" in data:
            return GoalAck.model_validate(data)
        if data.get("status") in TERMINAL_STATUSES:
            return FinalResult.model_validate(data)
        if "status" in data or "phase" in data:
            return ExecutionFeedback.model_validate(data)
    except ValidationError as e:
        raise MalformedResponseError(str(e)) from e
    raise MalformedResponseError(f"not an acknowledgement, feedback or final result: {sorted(data)}")


class StartReference(BaseModel):
    """An opaque name for the pose the robot started a task from. The application never sees the pose.

    It is valid only for the navigation session it was captured in.
    """

    reference_id: str
    task_id: str
    session_id: Optional[str] = None
    captured_at: datetime = Field(default_factory=utc_now)
    valid: bool = True

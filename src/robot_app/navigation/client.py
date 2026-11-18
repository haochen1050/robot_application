"""Runs one navigation operation over any NavigationAdapter and decides what the responses mean.

Rules enforced here, independent of the adapter:

- Every response is matched to its task ID and operation ID. Responses for another operation are ignored.
- Responses older than ``max_response_age_s`` are ignored.
- An acknowledgement must arrive within ``ack_timeout_s`` and a final result within ``execution_timeout_s``.
- A timeout says nothing about whether the robot stopped.
- Arrival counts only when status is SUCCEEDED, goal_reached is true and base_stopped is true.
- A cancel request and a confirmed cancellation are separate outcomes.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Optional

from .base import NavigationAdapter, NavigationError
from .contract import (
    CancelRequest,
    ExecutionFeedback,
    FinalResult,
    GoalAck,
    NavigationRequest,
    NavResponse,
    TerminalStatus,
)

EventSink = Callable[[str, dict], None]


class NavOutcomeKind(str, Enum):
    ARRIVED_AND_STOPPED = "ARRIVED_AND_STOPPED"
    SEND_FAILED = "SEND_FAILED"
    NO_ACKNOWLEDGEMENT = "NO_ACKNOWLEDGEMENT"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    EXECUTION_TIMEOUT = "EXECUTION_TIMEOUT"
    # Status SUCCEEDED, but goal_reached or base_stopped is false or unknown.
    COMPLETION_UNCONFIRMED = "COMPLETION_UNCONFIRMED"
    # The operator interrupted the application while the operation was running.
    INTERRUPTED = "INTERRUPTED"


@dataclass
class NavOutcome:
    kind: NavOutcomeKind
    request: NavigationRequest
    reason: str = ""
    accepted: Optional[bool] = None  # None: no acknowledgement was received
    final: Optional[FinalResult] = None
    feedback: list[ExecutionFeedback] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.kind is NavOutcomeKind.ARRIVED_AND_STOPPED

    @property
    def base_stopped(self) -> Optional[bool]:
        """True only if navigation said so in a final result. A rejected goal never started moving."""
        if self.kind is NavOutcomeKind.REJECTED:
            return True
        return self.final.base_stopped if self.final is not None else None

    @property
    def still_active(self) -> bool:
        """The operation may still be running, so it should be cancelled."""
        return self.kind in (
            NavOutcomeKind.NO_ACKNOWLEDGEMENT,
            NavOutcomeKind.EXECUTION_TIMEOUT,
            NavOutcomeKind.SEND_FAILED,
            NavOutcomeKind.INTERRUPTED,
        )


@dataclass
class CancelOutcome:
    requested: bool  # the cancel request was sent
    confirmed: bool  # navigation reported a terminal result with base_stopped true
    reason: str = ""
    final: Optional[FinalResult] = None


@dataclass(frozen=True)
class NavTimeouts:
    ack_timeout_s: float = 5.0
    execution_timeout_s: float = 300.0
    cancel_timeout_s: float = 10.0
    max_response_age_s: float = 5.0
    poll_s: float = 0.2


class NavigationClient:
    def __init__(
        self,
        adapter: NavigationAdapter,
        timeouts: NavTimeouts = NavTimeouts(),
        event: Optional[EventSink] = None,
    ) -> None:
        self.adapter = adapter
        self.timeouts = timeouts
        self._event = event or (lambda kind, data: None)

    # ------------------------------------------------------------------ receiving

    def _next(self, request_ids: tuple[str, str], deadline: float) -> Optional[NavResponse]:
        """The next fresh response for this operation, or None at the deadline."""
        task_id, operation_id = request_ids
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            response = self.adapter.receive(min(self.timeouts.poll_s, remaining))
            if response is None:
                continue
            wire = response.to_wire()
            if response.task_id != task_id or response.operation_id != operation_id:
                self._event(
                    "nav_response_ignored",
                    {"why": "belongs to another operation", "expected_operation_id": operation_id, "response": wire},
                )
                continue
            age = response.age_s()
            if age > self.timeouts.max_response_age_s:
                self._event(
                    "nav_response_ignored",
                    {"why": f"stale: {age:.1f} s old", "max_age_s": self.timeouts.max_response_age_s, "response": wire},
                )
                continue
            self._event("nav_response", {"response": wire})
            return response

    # ------------------------------------------------------------------ one operation

    def execute(self, request: NavigationRequest) -> NavOutcome:
        ids = (request.task_id, request.operation_id)
        self._event("nav_request", {"request": request.to_wire(), "mock": self.adapter.is_mock})
        try:
            self.adapter.send_goal(request)
        except NavigationError as e:
            return NavOutcome(NavOutcomeKind.SEND_FAILED, request, reason=f"goal could not be sent: {e}")

        outcome = NavOutcome(NavOutcomeKind.NO_ACKNOWLEDGEMENT, request)

        # Phase 1: acknowledgement.
        ack_deadline = time.monotonic() + self.timeouts.ack_timeout_s
        pending: Optional[NavResponse] = None
        while outcome.accepted is None:
            response = self._next(ids, ack_deadline)
            if response is None:
                outcome.reason = (
                    f"no acknowledgement within {self.timeouts.ack_timeout_s:g} s; "
                    "whether navigation started moving is unknown"
                )
                return outcome
            if isinstance(response, GoalAck):
                outcome.accepted = response.accepted
                if not response.accepted:
                    outcome.kind = NavOutcomeKind.REJECTED
                    outcome.reason = f"goal rejected: {response.message}"
                    return outcome
            elif isinstance(response, FinalResult):
                # A final result with no acknowledgement before it: the operation is over either way.
                pending = response
                break
            else:
                outcome.feedback.append(response)

        # Phase 2: feedback until the final result.
        exec_deadline = time.monotonic() + self.timeouts.execution_timeout_s
        while True:
            response = pending or self._next(ids, exec_deadline)
            pending = None
            if response is None:
                outcome.kind = NavOutcomeKind.EXECUTION_TIMEOUT
                outcome.reason = (
                    f"no final result within {self.timeouts.execution_timeout_s:g} s; "
                    "the robot may still be moving"
                )
                return outcome
            if isinstance(response, ExecutionFeedback):
                outcome.feedback.append(response)
                continue
            if isinstance(response, GoalAck):
                continue  # duplicate acknowledgement
            outcome.final = response
            return self._judge(outcome, response)

    @staticmethod
    def _judge(outcome: NavOutcome, final: FinalResult) -> NavOutcome:
        def tri(value: Optional[bool]) -> str:
            return "unknown" if value is None else str(value).lower()

        if final.status is TerminalStatus.FAILED:
            outcome.kind = NavOutcomeKind.FAILED
            code = f" [{final.error_code}]" if final.error_code else ""
            outcome.reason = f"navigation failed{code}: {final.message}"
        elif final.status is TerminalStatus.CANCELLED:
            outcome.kind = NavOutcomeKind.CANCELLED
            outcome.reason = f"navigation was cancelled: {final.message}"
        elif final.arrived_and_stopped:
            outcome.kind = NavOutcomeKind.ARRIVED_AND_STOPPED
            outcome.reason = final.message
        else:
            outcome.kind = NavOutcomeKind.COMPLETION_UNCONFIRMED
            outcome.reason = (
                f"navigation reported SUCCEEDED but goal_reached is {tri(final.goal_reached)} and "
                f"base_stopped is {tri(final.base_stopped)}"
            )
        return outcome

    # ------------------------------------------------------------------ cancel

    def cancel(self, request: NavigationRequest, reason: str) -> CancelOutcome:
        """Ask navigation to cancel ``request`` and wait for confirmation that the base stopped."""
        cancel = CancelRequest(task_id=request.task_id, operation_id=request.operation_id, reason=reason)
        self._event("nav_cancel_requested", {"request": cancel.to_wire(), "mock": self.adapter.is_mock})
        try:
            sent = self.adapter.send_cancel(cancel)
        except NavigationError as e:
            sent = False
            self._event("nav_cancel_send_failed", {"error": str(e)})
        if not sent:
            outcome = CancelOutcome(False, False, "cancel request could not be sent or is not supported")
            self._event("nav_cancel_unconfirmed", {"reason": outcome.reason})
            return outcome

        deadline = time.monotonic() + self.timeouts.cancel_timeout_s
        ids = (request.task_id, request.operation_id)
        while True:
            response = self._next(ids, deadline)
            if response is None:
                outcome = CancelOutcome(
                    True,
                    False,
                    f"cancel requested, but no confirmation within {self.timeouts.cancel_timeout_s:g} s; "
                    "the robot may still be moving",
                )
                self._event("nav_cancel_unconfirmed", {"reason": outcome.reason})
                return outcome
            if not isinstance(response, FinalResult):
                continue
            if response.base_stopped is True:
                outcome = CancelOutcome(True, True, f"{response.status.value}: {response.message}", response)
                self._event("nav_cancel_confirmed", {"status": response.status.value})
                return outcome
            outcome = CancelOutcome(
                True,
                False,
                f"navigation ended the operation ({response.status.value}) without confirming the base stopped",
                response,
            )
            self._event("nav_cancel_unconfirmed", {"reason": outcome.reason})
            return outcome

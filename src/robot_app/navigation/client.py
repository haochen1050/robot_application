"""Runs one navigation operation over any NavigationAdapter and decides what the responses mean.

Rules enforced here, independent of the adapter:

- Every response is matched to its task ID and operation ID. Responses for another operation are ignored.
- Responses older than ``max_response_age_s`` are ignored. An acknowledgement's age is measured from the
  moment the goal was sent, because an acknowledgement replayed after a retried submission carries the
  time of the original acceptance.
- Every response for the operation must report the expected execution mode. A missing or different mode
  ends the operation as MODE_MISMATCH, never as a handover. Rejections are exempt: nothing was accepted.
- A request that asked for a start-pose capture is accepted only if the acknowledgement echoes the same
  start reference.
- An acknowledgement must arrive within ``ack_timeout_s`` and a final result within ``execution_timeout_s``.
- A timeout, a lost connection or an unanswered submission says nothing about whether the robot stopped.
- Handover counts only when status is SUCCEEDED and goal_reached, base_stopped and control_released are true.
- A cancel request and a confirmed cancellation are separate outcomes.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Callable, Optional

from .base import NavigationAdapter, NavigationConnectionLostError, NavigationError, NavigationSubmitUncertainError
from .contract import (
    CancelRequest,
    ExecutionFeedback,
    ExecutionMode,
    FinalResult,
    GoalAck,
    MalformedResponseError,
    NavigationRequest,
    NavResponse,
    TerminalStatus,
    utc_now,
)

EventSink = Callable[[str, dict], None]


class NavOutcomeKind(str, Enum):
    HANDOVER_READY = "HANDOVER_READY"
    # Navigation answered and did not accept the goal: nothing moved.
    SEND_FAILED = "SEND_FAILED"
    # No usable answer to the submission: the goal may have been accepted and the robot may be moving.
    SUBMIT_UNCERTAIN = "SUBMIT_UNCERTAIN"
    NO_ACKNOWLEDGEMENT = "NO_ACKNOWLEDGEMENT"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    EXECUTION_TIMEOUT = "EXECUTION_TIMEOUT"
    # Status SUCCEEDED, but goal_reached, base_stopped or control_released is false or unknown.
    COMPLETION_UNCONFIRMED = "COMPLETION_UNCONFIRMED"
    # A response for the operation reported no execution mode, or not the expected one.
    MODE_MISMATCH = "MODE_MISMATCH"
    # Accepted, but the start reference the request asked to capture was not confirmed.
    START_REFERENCE_UNCONFIRMED = "START_REFERENCE_UNCONFIRMED"
    # After acceptance navigation became unreachable, or stopped knowing the operation.
    CONNECTION_LOST = "CONNECTION_LOST"
    # The operator interrupted the application while the operation was running.
    INTERRUPTED = "INTERRUPTED"


# Outcomes where navigation never accepted the goal.
_NOTHING_MOVED = frozenset({NavOutcomeKind.REJECTED, NavOutcomeKind.SEND_FAILED})
# Outcomes whose final result can itself confirm that the base stopped and was released.
_ENDED_BY_NAVIGATION = frozenset({
    NavOutcomeKind.HANDOVER_READY, NavOutcomeKind.FAILED, NavOutcomeKind.CANCELLED,
    NavOutcomeKind.COMPLETION_UNCONFIRMED,
})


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
        return self.kind is NavOutcomeKind.HANDOVER_READY

    @property
    def stop_confirmed(self) -> bool:
        """True if nothing was accepted, or navigation's final result confirmed stop and release.

        Every other outcome (timeouts, lost connection, mode mismatch, ...) needs a cancel and its confirmation.
        """
        if self.kind in _NOTHING_MOVED:
            return True
        return self.kind in _ENDED_BY_NAVIGATION and self.final is not None and self.final.stop_confirmed


@dataclass
class CancelOutcome:
    requested: bool  # the cancel request was sent
    confirmed: bool  # navigation reported a terminal result with base_stopped and control_released true
    reason: str = ""
    final: Optional[FinalResult] = None


@dataclass(frozen=True)
class NavTimeouts:
    ack_timeout_s: float = 5.0
    execution_timeout_s: float = 300.0
    cancel_timeout_s: float = 10.0
    max_response_age_s: float = 5.0
    poll_s: float = 0.2


def _tri(value: Optional[bool]) -> str:
    return "unknown" if value is None else str(value).lower()


class NavigationClient:
    def __init__(
        self,
        adapter: NavigationAdapter,
        expected_mode: ExecutionMode,
        timeouts: NavTimeouts = NavTimeouts(),
        event: Optional[EventSink] = None,
    ) -> None:
        self.adapter = adapter
        self.expected_mode = expected_mode
        self.timeouts = timeouts
        self._event = event or (lambda kind, data: None)

    # ------------------------------------------------------------------ receiving

    def _next(self, request_ids: tuple[str, str], deadline: float,
              sent_at: Optional[datetime] = None) -> Optional[NavResponse]:
        """The next fresh response for this operation, or None at the deadline.

        Raises NavigationConnectionLostError from the adapter.
        """
        task_id, operation_id = request_ids
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                response = self.adapter.receive(min(self.timeouts.poll_s, remaining))
            except MalformedResponseError as e:
                self._event("nav_response_malformed", {"error": str(e)})
                continue
            if response is None:
                continue
            wire = response.to_wire()
            if response.task_id != task_id or response.operation_id != operation_id:
                self._event(
                    "nav_response_ignored",
                    {"why": "belongs to another operation", "expected_operation_id": operation_id, "response": wire},
                )
                continue
            measured_from = sent_at if sent_at is not None and isinstance(response, GoalAck) else utc_now()
            age = response.age_s(measured_from)
            if age > self.timeouts.max_response_age_s:
                self._event(
                    "nav_response_ignored",
                    {"why": f"stale: {age:.1f} s old", "max_age_s": self.timeouts.max_response_age_s, "response": wire},
                )
                continue
            self._event("nav_response", {"response": wire})
            return response

    def _mode_mismatch(self, response: NavResponse) -> Optional[str]:
        expected = self.expected_mode.value
        if response.execution_mode == expected:
            return None
        if response.execution_mode is None:
            return f"navigation did not report an execution mode (expected '{expected}'); not handing over"
        return (f"navigation ran the operation in execution mode '{response.execution_mode}', "
                f"expected '{expected}'; not handing over")

    # ------------------------------------------------------------------ one operation

    @staticmethod
    def _end(outcome: NavOutcome, kind: NavOutcomeKind, reason: str) -> NavOutcome:
        outcome.kind = kind
        outcome.reason = reason
        return outcome

    def execute(self, request: NavigationRequest) -> NavOutcome:
        self._event("nav_request", {"request": request.to_wire(), "mock": self.adapter.is_mock,
                                    "expected_execution_mode": self.expected_mode.value})
        sent_at = utc_now()
        try:
            self.adapter.send_goal(request)
        except NavigationSubmitUncertainError as e:
            return NavOutcome(
                NavOutcomeKind.SUBMIT_UNCERTAIN, request,
                reason=f"no usable answer to the goal submission ({e}); the goal may have been accepted "
                       "and the robot may be moving",
            )
        except NavigationError as e:
            return NavOutcome(NavOutcomeKind.SEND_FAILED, request, reason=f"goal could not be sent: {e}")

        outcome = NavOutcome(NavOutcomeKind.NO_ACKNOWLEDGEMENT, request)
        try:
            return self._follow(outcome, sent_at)
        except NavigationConnectionLostError as e:
            return self._end(outcome, NavOutcomeKind.CONNECTION_LOST,
                             f"lost the operation: {e}; whether the robot stopped is unknown")

    def _follow(self, outcome: NavOutcome, sent_at: datetime) -> NavOutcome:
        request = outcome.request
        ids = (request.task_id, request.operation_id)
        capture = request.capture_start_reference

        # Phase 1: acknowledgement.
        ack_deadline = time.monotonic() + self.timeouts.ack_timeout_s
        pending: Optional[FinalResult] = None
        while outcome.accepted is None:
            response = self._next(ids, ack_deadline, sent_at)
            if response is None:
                return self._end(outcome, NavOutcomeKind.NO_ACKNOWLEDGEMENT,
                                 f"no acknowledgement within {self.timeouts.ack_timeout_s:g} s; "
                                 "whether navigation started moving is unknown")
            if isinstance(response, GoalAck):
                outcome.accepted = response.accepted
                if not response.accepted:
                    code = f" [{response.error_code}]" if response.error_code else ""
                    return self._end(outcome, NavOutcomeKind.REJECTED, f"goal rejected{code}: {response.message}")
            mismatch = self._mode_mismatch(response)
            if mismatch:
                outcome.final = response if isinstance(response, FinalResult) else None
                return self._end(outcome, NavOutcomeKind.MODE_MISMATCH, mismatch)
            if isinstance(response, GoalAck):
                if capture is not None and response.start_reference != capture:
                    return self._end(outcome, NavOutcomeKind.START_REFERENCE_UNCONFIRMED,
                                     f"goal accepted, but navigation confirmed start reference "
                                     f"{response.start_reference!r} instead of {capture!r}")
            elif isinstance(response, FinalResult):
                # A final result with no acknowledgement before it: the operation is over either way.
                outcome.final = response
                if capture is not None:
                    return self._end(outcome, NavOutcomeKind.START_REFERENCE_UNCONFIRMED,
                                     "a final result arrived without an acknowledgement, so the start-pose "
                                     f"capture '{capture}' was never confirmed")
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
                return self._end(outcome, NavOutcomeKind.EXECUTION_TIMEOUT,
                                 f"no final result within {self.timeouts.execution_timeout_s:g} s; "
                                 "the robot may still be moving")
            if isinstance(response, GoalAck) and not response.accepted:
                continue  # a rejection after acceptance says nothing about this operation
            mismatch = self._mode_mismatch(response)
            if mismatch:
                outcome.final = response if isinstance(response, FinalResult) else None
                return self._end(outcome, NavOutcomeKind.MODE_MISMATCH, mismatch)
            if isinstance(response, GoalAck):
                continue  # duplicate acknowledgement
            if isinstance(response, ExecutionFeedback):
                outcome.feedback.append(response)
                continue
            outcome.final = response
            return self._judge(outcome, response)

    def _judge(self, outcome: NavOutcome, final: FinalResult) -> NavOutcome:
        if final.status is TerminalStatus.FAILED:
            code = f" [{final.error_code}]" if final.error_code else ""
            return self._end(outcome, NavOutcomeKind.FAILED, f"navigation failed{code}: {final.message}")
        if final.status is TerminalStatus.CANCELLED:
            return self._end(outcome, NavOutcomeKind.CANCELLED, f"navigation was cancelled: {final.message}")
        if final.handover_ready:
            return self._end(outcome, NavOutcomeKind.HANDOVER_READY, final.message)
        return self._end(
            outcome, NavOutcomeKind.COMPLETION_UNCONFIRMED,
            f"navigation reported SUCCEEDED but goal_reached is {_tri(final.goal_reached)}, "
            f"base_stopped is {_tri(final.base_stopped)} and control_released is {_tri(final.control_released)}",
        )

    # ------------------------------------------------------------------ cancel

    def _unconfirmed(self, outcome: CancelOutcome) -> CancelOutcome:
        self._event("nav_cancel_unconfirmed", {"reason": outcome.reason})
        return outcome

    def cancel(self, request: NavigationRequest, reason: str) -> CancelOutcome:
        """Ask navigation to cancel ``request`` and wait for confirmation that the base stopped and was released."""
        cancel = CancelRequest(task_id=request.task_id, operation_id=request.operation_id, reason=reason)
        self._event("nav_cancel_requested", {"request": cancel.to_wire(), "mock": self.adapter.is_mock})
        try:
            sent = self.adapter.send_cancel(cancel)
        except NavigationError as e:
            sent = False
            self._event("nav_cancel_send_failed", {"error": str(e)})
        if not sent:
            return self._unconfirmed(CancelOutcome(False, False, "cancel request could not be sent or is not supported"))

        deadline = time.monotonic() + self.timeouts.cancel_timeout_s
        ids = (request.task_id, request.operation_id)
        while True:
            try:
                response = self._next(ids, deadline)
            except NavigationConnectionLostError as e:
                return self._unconfirmed(CancelOutcome(
                    True, False, f"cancel requested, then lost contact with navigation ({e}); "
                                 "the robot may still be moving"))
            if response is None:
                return self._unconfirmed(CancelOutcome(
                    True, False, f"cancel requested, but no confirmation within {self.timeouts.cancel_timeout_s:g} s; "
                                 "the robot may still be moving"))
            if not isinstance(response, FinalResult):
                continue  # feedback, including CANCELLING, is not confirmation
            if response.stop_confirmed:
                self._event("nav_cancel_confirmed", {"status": response.status.value})
                return CancelOutcome(True, True, f"{response.status.value}: {response.message}", response)
            return self._unconfirmed(CancelOutcome(
                True, False,
                f"navigation ended the operation ({response.status.value}) without confirming the base stopped "
                f"and control was released (base_stopped {_tri(response.base_stopped)}, "
                f"control_released {_tri(response.control_released)})",
                response,
            ))

"""Mock navigation. SIMULATED: nothing here talks to a robot or to a navigation stack.

It implements the same NavigationAdapter interface the real adapter will, and plays back one configured
scenario per leg (outbound, return) plus one cancel behaviour. It also simulates the proposed
start-reference behaviour: capture before moving on the outbound goal, reuse on the return goal.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import timedelta
from enum import Enum
from typing import Callable, Optional

from .base import NavigationAdapter
from .contract import (
    CancelRequest,
    ExecutionFeedback,
    FinalResult,
    GoalAck,
    NavigationRequest,
    NavResponse,
    TargetType,
    TerminalStatus,
    utc_now,
)

logger = logging.getLogger("robot_app.navigation.mock")


class MockScenario(str, Enum):
    SUCCESS = "success"  # accepted -> progress -> reached and stopped
    REJECTED = "rejected"  # goal rejected
    FAILURE = "failure"  # accepted -> navigation failure
    NO_ACK = "no_ack"  # no acknowledgement
    EXECUTION_TIMEOUT = "execution_timeout"  # accepted -> progress -> never finishes
    STOP_UNCONFIRMED = "stop_unconfirmed"  # goal reached but stopping unconfirmed


class MockCancel(str, Enum):
    CONFIRMED = "confirmed"  # cancellation completed
    UNCONFIRMED = "unconfirmed"  # cancel request gets no response


ResponseFactory = Callable[[], NavResponse]


class MockNavigationAdapter(NavigationAdapter):
    is_mock = True
    name = "mock"

    def __init__(
        self,
        outbound: MockScenario = MockScenario.SUCCESS,
        return_: MockScenario = MockScenario.SUCCESS,
        cancel: MockCancel = MockCancel.CONFIRMED,
        step_delay_s: float = 0.5,
        capture_fails: bool = False,
        inject_stale: bool = False,
    ) -> None:
        self.outbound = MockScenario(outbound)
        self.return_ = MockScenario(return_)
        self.cancel_behaviour = MockCancel(cancel)
        self.step_delay_s = step_delay_s
        self.capture_fails = capture_fails
        self.inject_stale = inject_stale
        self._session = f"mock-session-{uuid.uuid4().hex[:8]}"
        self._lock = threading.Condition()
        self._queue: list[tuple[float, str, ResponseFactory]] = []  # (due, operation_id, factory)
        # Simulated start references: reference name -> session it was captured in.
        self.start_references: dict[str, str] = {}
        # Everything received, for tests and for the task log.
        self.goals: list[NavigationRequest] = []
        self.cancels: list[CancelRequest] = []

    # ------------------------------------------------------------------ interface

    def describe(self) -> str:
        return (
            f"MOCK navigation (simulated, no robot motion): outbound={self.outbound.value}, "
            f"return={self.return_.value}, cancel={self.cancel_behaviour.value}"
        )

    def session_id(self) -> Optional[str]:
        return self._session

    def new_session(self) -> None:
        """Simulate a navigation restart or map change: saved start references are gone."""
        self._session = f"mock-session-{uuid.uuid4().hex[:8]}"
        self.start_references.clear()

    def send_goal(self, request: NavigationRequest) -> None:
        self.goals.append(request)
        is_return = request.target_type is TargetType.SAVED_START
        scenario = self.return_ if is_return else self.outbound
        logger.info("[MOCK NAV] goal %s -> %s %s (scenario %s)", request.operation_id,
                    request.target_type.value, request.target_id, scenario.value)

        def ack(accepted: bool, message: str) -> ResponseFactory:
            return lambda: GoalAck(
                task_id=request.task_id, operation_id=request.operation_id,
                timestamp=utc_now(), accepted=accepted, message=message,
            )

        def feedback(phase: str, message: str) -> ResponseFactory:
            return lambda: ExecutionFeedback(
                task_id=request.task_id, operation_id=request.operation_id,
                timestamp=utc_now(), status="RUNNING", phase=phase, message=message,
            )

        def final(status: TerminalStatus, message: str, **fields) -> ResponseFactory:
            return lambda: FinalResult(
                task_id=request.task_id, operation_id=request.operation_id,
                timestamp=utc_now(), status=status, message=message, **fields,
            )

        where = "the saved start" if is_return else request.target_id.replace("_", " ")
        steps: list[ResponseFactory] = []

        if self.inject_stale:
            # A leftover result from an earlier operation and an old result for this one. Both must be ignored.
            steps.append(lambda: FinalResult(
                task_id=request.task_id, operation_id="nav_stale_previous", timestamp=utc_now(),
                status=TerminalStatus.SUCCEEDED, goal_reached=True, base_stopped=True,
                message="stale result of a previous operation",
            ))
            steps.append(lambda: FinalResult(
                task_id=request.task_id, operation_id=request.operation_id,
                timestamp=utc_now() - timedelta(hours=1),
                status=TerminalStatus.SUCCEEDED, goal_reached=True, base_stopped=True,
                message="old result with this operation ID",
            ))

        if scenario is MockScenario.NO_ACK:
            pass
        elif scenario is MockScenario.REJECTED:
            steps.append(ack(False, "Goal rejected (mock scenario)"))
        elif is_return and self.start_references.get(request.target_id) != self._session:
            steps.append(ack(False, f"Unknown or invalid start reference '{request.target_id}'"))
        elif request.capture_start_reference and self.capture_fails:
            steps.append(ack(False, "Starting pose could not be captured; not moving"))
        else:
            if request.capture_start_reference:
                # Capture happens before any motion, and acceptance implies it succeeded.
                self.start_references[request.capture_start_reference] = self._session
            steps.append(ack(True, "Goal accepted"))
            steps.append(feedback("PLANNING", f"Planning a path to {where}"))
            steps.append(feedback("MOVING", f"Moving toward {where}"))
            if scenario is MockScenario.SUCCESS:
                steps.append(feedback("STOPPING", "Stopping at the goal"))
                steps.append(final(TerminalStatus.SUCCEEDED, "Target reached and robot stopped",
                                   goal_reached=True, base_stopped=True))
            elif scenario is MockScenario.FAILURE:
                steps.append(feedback("RECOVERING", "Path blocked, recovering"))
                steps.append(final(TerminalStatus.FAILED, "Path blocked (mock scenario)",
                                   goal_reached=False, base_stopped=True, error_code="MOCK_PATH_BLOCKED"))
            elif scenario is MockScenario.STOP_UNCONFIRMED:
                # base_stopped is left out: unknown, not true.
                steps.append(final(TerminalStatus.SUCCEEDED, "Target reached", goal_reached=True))
            # EXECUTION_TIMEOUT: feedback, then silence.

        now = time.monotonic()
        with self._lock:
            for i, factory in enumerate(steps, start=1):
                self._queue.append((now + i * self.step_delay_s, request.operation_id, factory))
            self._lock.notify_all()

    def send_cancel(self, request: CancelRequest) -> bool:
        self.cancels.append(request)
        logger.info("[MOCK NAV] cancel %s (%s)", request.operation_id, self.cancel_behaviour.value)
        with self._lock:
            # Either way the cancelled operation produces nothing more.
            self._queue = [item for item in self._queue if item[1] != request.operation_id]
            if self.cancel_behaviour is MockCancel.CONFIRMED:
                self._queue.append((
                    time.monotonic() + self.step_delay_s,
                    request.operation_id,
                    lambda: FinalResult(
                        task_id=request.task_id, operation_id=request.operation_id, timestamp=utc_now(),
                        status=TerminalStatus.CANCELLED, goal_reached=False, base_stopped=True,
                        message="Cancelled and robot stopped",
                    ),
                ))
            self._lock.notify_all()
        return True

    def inject(self, response: NavResponse) -> None:
        """Queue an arbitrary response for immediate delivery (tests)."""
        with self._lock:
            self._queue.append((time.monotonic(), response.operation_id, lambda: response))
            self._lock.notify_all()

    def receive(self, timeout_s: float) -> Optional[NavResponse]:
        deadline = time.monotonic() + timeout_s
        with self._lock:
            while True:
                now = time.monotonic()
                if self._queue:
                    index = min(range(len(self._queue)), key=lambda i: self._queue[i][0])
                    due = self._queue[index][0]
                    if due <= now:
                        return self._queue.pop(index)[2]()
                    wait = min(due, deadline) - now
                else:
                    wait = deadline - now
                if now >= deadline:
                    return None
                self._lock.wait(max(wait, 0.0))

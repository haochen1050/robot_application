"""The interface every navigation adapter implements, mock or HTTP.

The adapter only moves messages. Matching responses to operations, freshness, timeouts, the execution-mode
check and the decision about what a response means all live in ``client.NavigationClient``, so they behave
the same whichever adapter is plugged in.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import Optional

from .contract import CancelRequest, NavigationRequest, NavResponse


class NavigationError(RuntimeError):
    """Raised by ``send_goal`` when the goal was definitely not accepted: nothing was moved."""


class NavigationSubmitUncertainError(NavigationError):
    """``send_goal`` got no usable answer (timeouts, connection errors). The goal may have been accepted and
    the robot may be moving."""


class NavigationConnectionLostError(NavigationError):
    """``receive`` lost the operation: navigation was unreachable for too long, or no longer knows an
    operation it accepted (for example after a restart). Whether the robot stopped is unknown."""


@dataclass(frozen=True)
class NavReadiness:
    """Whether navigation can take a goal now. None means navigation could not say, which never passes."""

    ready: Optional[bool]
    execution_mode: Optional[str]
    regions: Optional[tuple[str, ...]]
    reason: str = ""
    # Reported by room-map since the robot-app integration branch; None when not reported.
    tracking_live: Optional[bool] = None
    bridge_connected: Optional[bool] = None
    base_port_held: Optional[bool] = None


@dataclass(frozen=True)
class BaseHandover:
    """Result of asking navigation to release or re-acquire the wheel port.

    ``ok`` is True only when navigation confirmed it: after a release the bridge has zeroed the wheels and
    closed the port; after an acquire it has reopened it."""

    ok: bool
    port_held: Optional[bool]
    reason: str = ""


class NavigationAdapter(abc.ABC):
    #: True for simulated adapters. Shown in startup output, logs and task reports.
    is_mock: bool = False
    name: str = "navigation"

    @abc.abstractmethod
    def describe(self) -> str:
        """One line for startup output: what this adapter is connected to."""

    @abc.abstractmethod
    def readiness(self) -> NavReadiness:
        """Readiness, effective execution mode and known region ids. Never moves anything; never raises."""

    @abc.abstractmethod
    def session_id(self) -> Optional[str]:
        """Identifies the current navigation map/session, or None if navigation cannot say.

        A start reference captured in one session is not valid in another.
        """

    @abc.abstractmethod
    def send_goal(self, request: NavigationRequest) -> None:
        """Hand a goal to navigation. Must not block until arrival.

        Raises NavigationError if the goal was definitely not accepted, and NavigationSubmitUncertainError if
        it is unknown whether it was."""

    @abc.abstractmethod
    def send_cancel(self, request: CancelRequest) -> bool:
        """Hand a cancel request to navigation. Returns False if cancelling is not supported or the
        request could not be sent. True means only that it was sent."""

    @abc.abstractmethod
    def receive(self, timeout_s: float) -> Optional[NavResponse]:
        """The next response from navigation, for any operation, or None after ``timeout_s``.

        May raise ``MalformedResponseError`` for a response it dropped, and NavigationConnectionLostError."""

    def release_base(self) -> BaseHandover:
        """Ask navigation to stop driving the wheels and free the wheel port for another program."""
        return BaseHandover(False, None, f"{self.name} navigation cannot release the base")

    def acquire_base(self) -> BaseHandover:
        """Ask navigation to take the wheel port back before it drives again."""
        return BaseHandover(False, None, f"{self.name} navigation cannot acquire the base")

    def close(self) -> None:  # noqa: B027 - optional hook
        pass

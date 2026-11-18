"""The interface every navigation adapter implements, mock or real.

The adapter only moves messages. Matching responses to operations, freshness, timeouts and the decision
about what a response means all live in ``client.NavigationClient``, so they behave the same whichever
adapter is plugged in.
"""

from __future__ import annotations

import abc
from typing import Optional

from .contract import CancelRequest, NavigationRequest, NavResponse


class NavigationError(RuntimeError):
    pass


class NavigationNotConfiguredError(NavigationError):
    """The real navigation adapter was selected but no navigation repository is integrated."""


class NavigationAdapter(abc.ABC):
    #: True for simulated adapters. Shown in startup output, logs and task reports.
    is_mock: bool = False
    name: str = "navigation"

    @abc.abstractmethod
    def describe(self) -> str:
        """One line for startup output: what this adapter is connected to."""

    @abc.abstractmethod
    def session_id(self) -> Optional[str]:
        """Identifies the current navigation map/session, or None if navigation cannot say.

        A start reference captured in one session is not valid in another.
        """

    @abc.abstractmethod
    def send_goal(self, request: NavigationRequest) -> None:
        """Hand a goal to navigation. Must not block until arrival. Raises NavigationError if it could
        not be sent at all."""

    @abc.abstractmethod
    def send_cancel(self, request: CancelRequest) -> bool:
        """Hand a cancel request to navigation. Returns False if cancelling is not supported or the
        request could not be sent. True means only that it was sent."""

    @abc.abstractmethod
    def receive(self, timeout_s: float) -> Optional[NavResponse]:
        """The next response from navigation, for any operation, or None after ``timeout_s``."""

    def close(self) -> None:  # noqa: B027 - optional hook
        pass

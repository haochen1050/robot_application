"""Placeholder for the real navigation adapter. NOT IMPLEMENTED.

The navigation repository is not available, so there is nothing to connect to. Selecting
``navigation.adapter: real`` fails at startup with a clear message instead of pretending to connect.

To implement it, see docs/NAVIGATION_CONTRACT.md ("Replacing the mock").
"""

from __future__ import annotations

from typing import Optional

from .base import NavigationAdapter, NavigationNotConfiguredError
from .contract import CancelRequest, NavigationRequest, NavResponse

_MESSAGE = (
    "navigation.adapter is 'real', but no real navigation adapter is implemented: the navigation "
    "repository is not available yet. Use navigation.adapter: mock, or implement "
    "robot_app/navigation/real.py against the navigation repository "
    "(see docs/NAVIGATION_CONTRACT.md, 'Replacing the mock')."
)


class RealNavigationAdapter(NavigationAdapter):
    is_mock = False
    name = "real"

    def __init__(self, **settings) -> None:
        raise NavigationNotConfiguredError(_MESSAGE)

    def describe(self) -> str:  # pragma: no cover - unreachable until implemented
        raise NavigationNotConfiguredError(_MESSAGE)

    def session_id(self) -> Optional[str]:  # pragma: no cover
        raise NavigationNotConfiguredError(_MESSAGE)

    def send_goal(self, request: NavigationRequest) -> None:  # pragma: no cover
        raise NavigationNotConfiguredError(_MESSAGE)

    def send_cancel(self, request: CancelRequest) -> bool:  # pragma: no cover
        raise NavigationNotConfiguredError(_MESSAGE)

    def receive(self, timeout_s: float) -> Optional[NavResponse]:  # pragma: no cover
        raise NavigationNotConfiguredError(_MESSAGE)

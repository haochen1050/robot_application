"""HTTP adapter for the VLN navigation API (room-map ``web/nav_api.py``, api_version 1.0).

Every HTTP detail lives in this file: URLs, status codes, body shapes, retries and polling. The client and
the orchestrator see only the contract types.

Routes, under ``navigation.http.base_url``, which already ends in ``/api/v1``:

  GET  /health                           readiness and the server's effective execution_mode
  GET  /regions                          region ids and names
  POST /navigation                       submit a goal: 202 acknowledgement, or 200 when the same
                                         operation_id is re-posted with an identical body
  GET  /navigation/{operation_id}        progress or final result
  POST /navigation/{operation_id}/cancel cancel; answers with a progress/final snapshot

The server keeps operations and start references in memory only, and ``/health`` carries no server or map
identity, so ``session_id()`` is None. A server restart shows up as 404 for an operation it had accepted
(NavigationConnectionLostError) or as an INVALID_START_REFERENCE rejection of the return goal.
"""

from __future__ import annotations

import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Union
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from .base import (
    BaseHandover,
    NavigationAdapter,
    NavigationConnectionLostError,
    NavigationError,
    NavigationSubmitUncertainError,
    NavReadiness,
)
from .contract import (
    NON_TERMINAL_STATUSES,
    TERMINAL_STATUSES,
    CancelRequest,
    ExecutionFeedback,
    FinalResult,
    GoalAck,
    MalformedResponseError,
    NavigationRequest,
    NavResponse,
    TargetType,
)

logger = logging.getLogger("robot_app.navigation.http")

API_VERSION = "1.0"
_STATUSES = (*NON_TERMINAL_STATUSES, *TERMINAL_STATUSES)

# Wire shapes: (required fields, optional fields), each name -> JSON type. A required field must be present
# with that type. An optional field may be missing or null; None reaches the contract as "unknown".
# execution_mode is optional here so that a missing mode reaches the client, which refuses it.
_IDENTITY = {"api_version": str, "task_id": str, "operation_id": str, "timestamp": str}
_SHARED = {"execution_mode": str, "message": str, "error_code": str}
_ACK_SHAPE = ({**_IDENTITY, "accepted": bool}, {**_SHARED, "start_reference": str})
_SNAPSHOT_SHAPE = (
    {**_IDENTITY, "status": str, "phase": str, "sequence": int},
    {**_SHARED, "goal_reached": bool, "base_stopped": bool, "control_released": bool},
)


def _has_type(value: Any, kind: type) -> bool:
    if kind in (bool, int):
        return type(value) is kind  # bool is an int subclass in Python; JSON keeps them apart
    return isinstance(value, kind)


def _check(body: Any, shape: tuple[dict, dict]) -> dict:
    if not isinstance(body, dict):
        raise MalformedResponseError(f"expected a JSON object, got {type(body).__name__}")
    required, optional = shape
    problems = []
    for name, kind in required.items():
        if name not in body:
            problems.append(f"missing '{name}'")
        elif not _has_type(body[name], kind):
            problems.append(f"'{name}' is not {kind.__name__}")
    for name, kind in optional.items():
        if body.get(name) is not None and not _has_type(body[name], kind):
            problems.append(f"'{name}' is not {kind.__name__} or null")
    if not problems and body["api_version"] != API_VERSION:
        problems.append(f"api_version is {body['api_version']!r}, expected '{API_VERSION}'")
    if problems:
        raise MalformedResponseError(f"{'; '.join(problems)}: {json.dumps(body)[:300]}")
    return {k: v for k, v in body.items() if not (k == "message" and v is None)}


def _validate(model, data: dict):
    try:
        return model.model_validate(data)
    except ValidationError as e:
        raise MalformedResponseError(str(e)) from e


def _parse_ack(body: Any) -> GoalAck:
    return _validate(GoalAck, _check(body, _ACK_SHAPE))


def _parse_snapshot(body: Any) -> Union[ExecutionFeedback, FinalResult]:
    data = _check(body, _SNAPSHOT_SHAPE)
    if data["status"] not in _STATUSES:
        raise MalformedResponseError(f"unknown status {data['status']!r}")
    return _validate(FinalResult if data["status"] in TERMINAL_STATUSES else ExecutionFeedback, data)


def _optional_bool(body: dict, name: str) -> Optional[bool]:
    value = body.get(name)
    return value if type(value) is bool else None


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as e:
        raise MalformedResponseError(f"HTTP {response.status_code} body is not JSON: {response.text[:200]!r}") from e


def _fingerprint(body: dict) -> str:
    """A snapshot without its timestamp, which the server renews on every poll."""
    return json.dumps({k: v for k, v in body.items() if k != "timestamp"}, sort_keys=True)


@dataclass
class _Followed:
    """The operation ``receive`` polls."""

    task_id: str
    operation_id: str
    next_poll: float = 0.0
    last_seen: Optional[str] = None  # fingerprint of the last body handed on
    finished: bool = False  # its final result was handed on, or it was lost
    failing_since: Optional[float] = None  # start of the current run of failed polls


class HttpNavigationAdapter(NavigationAdapter):
    is_mock = False
    name = "http"

    def __init__(
        self,
        base_url: str,
        regions_by_table: Mapping[str, str],
        request_execution_mode: str,
        poll_interval_s: float = 0.5,
        request_timeout_s: float = 5.0,
        submit_retries: int = 2,
        connection_loss_timeout_s: float = 10.0,
        return_match_heading: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.return_match_heading = return_match_heading
        self.regions_by_table = dict(regions_by_table)
        # "simulation" / "physical" (the expected mode) or "auto". See NavigationConfig.request_execution_mode.
        self.request_execution_mode = request_execution_mode
        self.poll_interval_s = poll_interval_s
        self.submit_retries = submit_retries
        self.connection_loss_timeout_s = connection_loss_timeout_s
        self._http = httpx.Client(timeout=request_timeout_s)
        self._inbox: deque[NavResponse] = deque()
        self._followed: Optional[_Followed] = None

    def _url(self, path: str) -> str:
        return self.base_url + path

    # ------------------------------------------------------------------ status

    def describe(self) -> str:
        return (f"VLN navigation service at {self.base_url} (HTTP; goals request execution_mode "
                f"'{self.request_execution_mode}')")

    def session_id(self) -> Optional[str]:
        return None  # the API exposes no server, session or map identity

    def _get(self, path: str) -> Any:
        response = self._http.get(self._url(path))
        if response.status_code != 200:
            raise NavigationError(f"HTTP {response.status_code}: {response.text[:200]!r}")
        return _json(response)

    def readiness(self) -> NavReadiness:
        try:
            health = self._get("/health")
            if not isinstance(health, dict) or health.get("api_version") != API_VERSION:
                raise MalformedResponseError(f"unexpected body {health!r}")
            ready, mode = health.get("ready"), health.get("execution_mode")
            if type(ready) is not bool or not isinstance(mode, str):
                raise MalformedResponseError(f"'ready' or 'execution_mode' missing or of the wrong type: {health!r}")
        except (httpx.HTTPError, NavigationError, MalformedResponseError) as e:
            return NavReadiness(None, None, None, f"GET /health failed: {e}")
        try:
            listing = self._get("/regions")
            regions = listing.get("regions") if isinstance(listing, dict) else None
            if not isinstance(regions, list) or not all(isinstance(r, dict) and isinstance(r.get("id"), str) for r in regions):
                raise MalformedResponseError(f"unexpected body {listing!r}")
        except (httpx.HTTPError, NavigationError, MalformedResponseError) as e:
            return NavReadiness(ready, mode, None, f"GET /regions failed: {e}")
        return NavReadiness(ready, mode, tuple(r["id"] for r in regions),
                            "" if ready else "navigation reports ready: false",
                            **{name: _optional_bool(health, name)
                               for name in ("tracking_live", "bridge_connected", "base_port_held")})

    # ------------------------------------------------------------------ wheel-port handover

    def _base(self, action: str, want_held: bool) -> BaseHandover:
        response, problems = self._post(f"/base/{action}", None)
        if response is None:
            return BaseHandover(False, None, f"POST /base/{action} failed: {'; '.join(problems)}")
        try:
            body = _json(response)
        except MalformedResponseError as e:
            return BaseHandover(False, None, f"POST /base/{action}: HTTP {response.status_code}, {e}")
        if not isinstance(body, dict):
            return BaseHandover(False, None, f"POST /base/{action}: HTTP {response.status_code}, body {body!r}")
        held = _optional_bool(body, "base_port_held")
        message = body.get("message") or body.get("error_code") or ""
        # A release is confirmed by the port being free; an acquire by the port being held. Unknown is neither.
        ok = response.status_code == 200 and body.get("ok") is True and held is want_held
        return BaseHandover(ok, held, f"HTTP {response.status_code}: {message}")

    def release_base(self) -> BaseHandover:
        return self._base("release", False)

    def acquire_base(self) -> BaseHandover:
        return self._base("acquire", True)

    # ------------------------------------------------------------------ requests

    def _goal_body(self, request: NavigationRequest) -> bytes:
        if request.target_type is TargetType.TABLE:
            region = self.regions_by_table.get(request.target_id)
            if region is None:
                raise NavigationError(f"no navigation_region is configured for table '{request.target_id}'")
            target = {"type": "REGION", "id": region}
        else:
            target = {"type": "SAVED_START", "id": request.target_id}
            if not self.return_match_heading:  # sent only when off: the default body is unchanged
                target["match_heading"] = False
        wire = {
            "api_version": API_VERSION,
            "task_id": request.task_id,
            "operation_id": request.operation_id,
            # Sending the expected mode (not "auto") makes the server refuse the goal, without moving, when
            # its ARM state selects another mode, instead of starting it in the wrong mode.
            "execution_mode": self.request_execution_mode,
            "target": target,
        }
        if request.capture_start_reference is not None:  # never set on SAVED_START (NavigationRequest refuses it)
            wire["capture_start_reference"] = request.capture_start_reference
        return json.dumps(wire, separators=(",", ":")).encode()

    def _post(self, path: str, content: Optional[bytes]) -> tuple[Optional[httpx.Response], list[str]]:
        """POST, repeating the byte-identical request after a timeout, connection error or 5xx, at most
        ``submit_retries`` times. Returns the first other answer, or None and what went wrong."""
        problems: list[str] = []
        headers = {"Content-Type": "application/json"} if content is not None else None
        for attempt in range(1, self.submit_retries + 2):
            try:
                response = self._http.post(self._url(path), content=content, headers=headers)
            except httpx.TransportError as e:
                problems.append(f"attempt {attempt}: {type(e).__name__} {e}".rstrip())
            else:
                if response.status_code < 500:
                    return response, problems
                problems.append(f"attempt {attempt}: HTTP {response.status_code}")
            logger.warning("POST %s%s: %s", self.base_url, path, problems[-1])
        return None, problems

    def send_goal(self, request: NavigationRequest) -> None:
        body = self._goal_body(request)
        response, problems = self._post("/navigation", body)
        if response is None:
            raise NavigationSubmitUncertainError("; ".join(problems))
        code = response.status_code
        if code in (200, 202):
            try:
                ack = _parse_ack(_json(response))
                if not ack.accepted:
                    raise MalformedResponseError("accepted is false")
            except MalformedResponseError as e:
                raise NavigationSubmitUncertainError(f"HTTP {code} acceptance with an unusable body: {e}") from e
            self._followed = _Followed(request.task_id, request.operation_id,
                                       next_poll=time.monotonic() + self.poll_interval_s)
            self._inbox.append(ack)
            return
        if 400 <= code < 500:
            # The server refuses before any motion (BUSY, ID_CONFLICT, MODE_MISMATCH, NOT_READY, ...).
            try:
                ack = _parse_ack(_json(response))
                if ack.accepted:
                    raise MalformedResponseError("accepted is true")
            except MalformedResponseError as e:
                raise NavigationError(f"HTTP {code} without a rejection body ({e}); the goal was not accepted") from e
            self._inbox.append(ack)
            return
        raise NavigationError(f"unexpected HTTP {code}; the goal was not accepted")

    def send_cancel(self, request: CancelRequest) -> bool:
        response, problems = self._post(f"/navigation/{quote(request.operation_id, safe='')}/cancel", None)
        if response is None:
            raise NavigationError(f"cancel could not be sent: {'; '.join(problems)}")
        if response.status_code == 404:
            raise NavigationError(f"navigation does not know operation {request.operation_id} (HTTP 404) and "
                                  "cannot cancel it; it may have restarted")
        if response.status_code != 200:
            raise NavigationError(f"cancel answered HTTP {response.status_code}")
        followed = self._followed
        if followed is None or followed.operation_id != request.operation_id:
            followed = self._followed = _Followed(request.task_id, request.operation_id)
        followed.next_poll = time.monotonic() + self.poll_interval_s
        followed.failing_since = None
        try:
            body = _json(response)
            snapshot = _parse_snapshot(body)
        except MalformedResponseError as e:
            logger.warning("cancel of %s answered with a malformed body, dropped: %s", request.operation_id, e)
            followed.finished = False  # keep polling for the result
            return True
        # Always handed on, even if unchanged: it answers this cancel.
        followed.last_seen = _fingerprint(body)
        followed.finished = self._is_final_for(snapshot, followed)
        self._inbox.append(snapshot)
        return True

    # ------------------------------------------------------------------ responses

    @staticmethod
    def _is_final_for(snapshot: NavResponse, followed: _Followed) -> bool:
        return (isinstance(snapshot, FinalResult)
                and (snapshot.task_id, snapshot.operation_id) == (followed.task_id, followed.operation_id))

    def receive(self, timeout_s: float) -> Optional[NavResponse]:
        deadline = time.monotonic() + timeout_s
        while True:
            if self._inbox:
                return self._inbox.popleft()
            followed = self._followed
            now = time.monotonic()
            if followed is None or followed.finished or followed.next_poll >= deadline:
                time.sleep(max(deadline - now, 0.0))
                return None
            if followed.next_poll > now:
                time.sleep(followed.next_poll - now)
            snapshot = self._poll(followed)
            if snapshot is not None:
                return snapshot
            if time.monotonic() >= deadline:
                return None

    def _failed_poll(self, followed: _Followed, started: float, problem: str) -> None:
        if followed.failing_since is None:
            followed.failing_since = started
        lost_for = time.monotonic() - followed.failing_since
        logger.warning("poll of %s failed (%s), no valid answer for %.1f s", followed.operation_id, problem, lost_for)
        if lost_for >= self.connection_loss_timeout_s:
            followed.finished = True
            raise NavigationConnectionLostError(
                f"no valid answer from {self.base_url} for {lost_for:.1f} s (last: {problem})")

    def _poll(self, followed: _Followed) -> Optional[NavResponse]:
        """One GET of the followed operation. Returns a response only if something changed."""
        started = time.monotonic()
        followed.next_poll = started + self.poll_interval_s
        try:
            response = self._http.get(self._url(f"/navigation/{quote(followed.operation_id, safe='')}"))
        except httpx.TransportError as e:
            self._failed_poll(followed, started, f"{type(e).__name__} {e}".rstrip())
            return None
        if response.status_code == 404:
            followed.finished = True
            raise NavigationConnectionLostError(
                f"navigation answered 404 for operation {followed.operation_id}, which it had accepted "
                "(restarted?)")
        if response.status_code != 200:
            self._failed_poll(followed, started, f"HTTP {response.status_code}")
            return None
        try:
            body = _json(response)
            snapshot = _parse_snapshot(body)
        except MalformedResponseError:
            self._failed_poll(followed, started, "malformed body")
            seen = "malformed:" + response.text
            if seen == followed.last_seen:
                return None
            followed.last_seen = seen
            raise  # the client logs it; nothing in it is used
        followed.failing_since = None
        seen = _fingerprint(body)
        if seen == followed.last_seen:
            return None
        followed.last_seen = seen
        followed.finished = self._is_final_for(snapshot, followed)
        return snapshot

    def close(self) -> None:
        self._http.close()

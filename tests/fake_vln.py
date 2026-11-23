"""A scriptable stand-in for the VLN navigation service (room-map ``web/nav_api.py``), for tests.

A real threaded HTTP server on 127.0.0.1 and an ephemeral port. It answers the five routes with the shapes
``nav_api.py`` uses and follows its rules: idempotent re-POST, ID_CONFLICT, mode check, readiness, BUSY,
start references. Switches inject the faults the adapter must survive. Progress advances one script step per
poll, so tests do not depend on timing. It never moves anything.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import unquote

PREFIX = "/api/v1"
TERMINAL = ("SUCCEEDED", "FAILED", "CANCELLED")
# A script step that makes the service "restart": all operations and start references are forgotten.
FORGET = "FORGET"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def running(phase: str, **fields) -> dict:
    return {"status": "RUNNING", "phase": phase, "base_stopped": False, "control_released": False,
            "message": "Executing", **fields}


def succeeded(**fields) -> dict:
    return {"status": "SUCCEEDED", "phase": "IDLE", "goal_reached": True, "base_stopped": True,
            "control_released": True, "message": "Arrived and stopped", **fields}


def failed(code: str = "NO_PATH", **fields) -> dict:
    return {"status": "FAILED", "phase": "IDLE", "goal_reached": False, "base_stopped": True,
            "control_released": True, "error_code": code, "message": "No path to target", **fields}


SUCCESS = [running("PLANNING"), running("MOVING"), running("TURNING"), succeeded()]
# The last step repeats, so this never finishes.
NEVER_FINISHES = [running("PLANNING"), running("MOVING")]


class FakeVln:
    def __init__(self, mode: str = "simulation") -> None:
        self.mode = mode
        self.health_mode: Optional[str] = None  # reported by /health instead of `mode` (a lying server)
        self.ready = True
        # Extra /health fields (tracking_live, bridge_connected, base_port_held), as the integration branch reports.
        self.health_extra: dict = {}
        # Wheel-port handover (POST /base/release, /base/acquire).
        self.base_port_held = True
        self.base_obey = True  # False: the bridge never confirms (HTTP 504)
        self.base_requests: list[str] = []
        self.regions = [{"id": "home", "name": "home"}, {"id": "coffee_table", "name": "Coffee Table"},
                        {"id": "computer_table", "name": "Computer Table"}]
        # One script per accepted goal, in order; goals beyond the list use default_script.
        self.scripts: list[list] = []
        self.default_script: list = SUCCESS
        # ---- faults
        self.reject_next: Optional[tuple[int, str]] = None  # (HTTP status, error_code) for the next goal
        # Per POST /navigation, in order: "drop" (process, then hang up without answering) or "hang" (never
        # process; hang up after hang_s). Later POSTs are answered normally.
        self.post_faults: list[str] = []
        self.drop_delay_s = 0.0
        self.hang_s = 1.0
        self.ack_patch: dict = {}  # fields overwritten in every acceptance (not stored)
        self.poll_patch: dict = {}  # fields overwritten in every poll body (not stored)
        self.raw_polls: list[Any] = []  # served, one per poll and before anything else, instead of a snapshot
        self.cancel_mode = "confirm"  # confirm | pending | pending_then_confirm
        self.stop_after_polls: Optional[int] = None  # the server goes away after this many polls
        # ---- what the service received
        self.posts: list[bytes] = []  # raw bodies of POST /navigation
        self.cancels: list[str] = []
        self.gets: list[str] = []
        self.ops: dict[str, dict] = {}
        self.starts: dict[str, dict] = {}
        self._goals = 0
        self._polls = 0
        self._lock = threading.Lock()
        self._server: Optional[ThreadingHTTPServer] = None

    # ------------------------------------------------------------------ server

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}{PREFIX}"

    def start(self) -> "FakeVln":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fake._handle(self, "GET")

            def do_POST(self):
                fake._handle(self, "POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        """The service goes away: new connections are refused. Safe to call more than once."""
        self._server.shutdown()
        self._server.server_close()

    def restart(self) -> None:
        """Lose all in-memory state, as nav_api.py does on a restart."""
        with self._lock:
            self.ops.clear()
            self.starts.clear()

    def post_bodies(self) -> list[dict]:
        return [json.loads(raw) for raw in self.posts]

    def seed_active_operation(self) -> None:
        """Another client's goal, still running."""
        with self._lock:
            self.ops["someone_elses_op"] = self._new_op({"task_id": "other_task"}, "other_task", "someone_elses_op",
                                                        None, NEVER_FINISHES)

    # ------------------------------------------------------------------ routing

    def _handle(self, handler: BaseHTTPRequestHandler, method: str) -> None:
        length = int(handler.headers.get("Content-Length") or 0)
        raw = handler.rfile.read(length) if length else b""
        path = handler.path.split("?")[0]
        if not path.startswith(PREFIX):
            return self._send(handler, 404, {"detail": "Not Found"})
        route = path[len(PREFIX):]
        parts = [unquote(p) for p in route.strip("/").split("/")]
        if method == "GET":
            self.gets.append(route)
            if route == "/health":
                return self._send(handler, 200, {"api_version": "1.0", "timestamp": now(),
                                                 "execution_mode": self.health_mode or self.mode, "ready": self.ready,
                                                 **self.health_extra})
            if route == "/regions":
                return self._send(handler, 200, {"regions": self.regions})
            if len(parts) == 2 and parts[0] == "navigation":
                return self._poll(handler, parts[1])
        elif method == "POST":
            if route == "/navigation":
                return self._submit(handler, raw)
            if len(parts) == 3 and parts[0] == "navigation" and parts[2] == "cancel":
                return self._cancel(handler, parts[1])
            if route in ("/base/release", "/base/acquire"):
                return self._base(handler, route.rsplit("/", 1)[1])
        return self._send(handler, 404, {"detail": "Not Found"})

    def _base(self, handler, action: str) -> None:
        self.base_requests.append(action)
        if self.base_obey:
            self.base_port_held = action == "acquire"
        body = {"api_version": "1.0", "timestamp": now(), "ok": self.base_obey,
                "error_code": None if self.base_obey else "BRIDGE_NO_CONFIRM", "message": action,
                "bridge_connected": True, "base_port_held": self.base_port_held}
        return self._send(handler, 200 if self.base_obey else 504, body)

    @staticmethod
    def _send(handler: BaseHTTPRequestHandler, code: int, body: Any) -> None:
        data = body if isinstance(body, bytes) else (body.encode() if isinstance(body, str) else json.dumps(body).encode())
        handler.send_response(code)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    @staticmethod
    def _hang_up(handler: BaseHTTPRequestHandler) -> None:
        handler.close_connection = True

    # ------------------------------------------------------------------ submit

    def _reject(self, task, op_id, code, message, http=422):
        return http, {"api_version": "1.0", "task_id": task, "operation_id": op_id, "timestamp": now(),
                      "execution_mode": self.mode, "accepted": False, "error_code": code, "message": message}

    def _new_op(self, body, task, op_id, ref, script) -> dict:
        ack = {"api_version": "1.0", "task_id": task, "operation_id": op_id, "timestamp": now(),
               "execution_mode": self.mode, "accepted": True, "start_reference": ref, "error_code": None,
               "message": "Accepted"}
        response = {"api_version": "1.0", "task_id": task, "operation_id": op_id, "timestamp": now(),
                    "execution_mode": self.mode, "sequence": 0, "status": "RUNNING", "phase": "PLANNING",
                    "goal_reached": False, "base_stopped": None, "control_released": False, "error_code": None,
                    "message": "Accepted"}
        return {"request": body, "ack": ack, "response": response, "script": list(script), "step": 0, "polls": 0}

    def _submit(self, handler, raw: bytes) -> None:
        with self._lock:
            self.posts.append(raw)
            fault = self.post_faults.pop(0) if self.post_faults else None
        if fault == "hang":
            time.sleep(self.hang_s)
            return self._hang_up(handler)
        with self._lock:
            code, body = self._accept_or_reject(raw)
        if fault == "drop":
            time.sleep(self.drop_delay_s)
            return self._hang_up(handler)
        self._send(handler, code, {**body, **self.ack_patch} if code in (200, 202) else body)

    def _accept_or_reject(self, raw: bytes) -> tuple[int, dict]:
        try:
            body = json.loads(raw)
        except ValueError:
            return 400, {"error_code": "INVALID_REQUEST", "message": "Body is not valid JSON"}
        if not isinstance(body, dict):
            return self._reject(None, None, "INVALID_REQUEST", "Expected a JSON object", 400)
        task, op_id, target = body.get("task_id"), body.get("operation_id"), body.get("target", {})
        if not isinstance(task, str) or not isinstance(op_id, str) or not isinstance(target, dict):
            return self._reject(task, op_id, "INVALID_REQUEST", "task_id, operation_id and target are required", 400)
        if op_id in self.ops:
            existing = self.ops[op_id]
            if existing["request"] == body:
                return 200, existing["ack"]
            return self._reject(task, op_id, "ID_CONFLICT", "operation_id already used with a different payload", 409)
        if self.reject_next is not None:
            (http, code), self.reject_next = self.reject_next, None
            return self._reject(task, op_id, code, f"{code} (fake)", http)
        if body.get("execution_mode") not in (self.mode, "auto"):
            return self._reject(task, op_id, "MODE_MISMATCH", f"Server execution_mode is '{self.mode}'")
        if not self.ready:
            return self._reject(task, op_id, "NOT_READY", "Navigation is not ready")
        if any(self._peek(op)["status"] not in TERMINAL for op in self.ops.values()):
            return self._reject(task, op_id, "BUSY", "Another navigation operation is active", 409)
        ref = body.get("capture_start_reference")
        if ref is not None and ref in self.starts:
            return self._reject(task, op_id, "START_REFERENCE_EXISTS", "Start references cannot be overwritten")
        if target.get("type") == "REGION":
            if target.get("id") not in {r["id"] for r in self.regions}:
                return self._reject(task, op_id, "UNKNOWN_TARGET", f"Unknown region id: {target.get('id')!r}")
        elif target.get("type") == "SAVED_START":
            if self.starts.get(target.get("id"), {}).get("task") != task:
                return self._reject(task, op_id, "INVALID_START_REFERENCE", "Missing or wrong-task start reference")
            if ref:
                return self._reject(task, op_id, "INVALID_REQUEST", "A return (SAVED_START) cannot also capture a start")
        else:
            return self._reject(task, op_id, "INVALID_REQUEST", "target.type must be REGION or SAVED_START", 400)
        if ref:
            self.starts[ref] = {"task": task}
        script = self.scripts[self._goals] if self._goals < len(self.scripts) else self.default_script
        self._goals += 1
        self.ops[op_id] = op = self._new_op(body, task, op_id, ref, script)
        return 202, op["ack"]

    # ------------------------------------------------------------------ poll and cancel

    @staticmethod
    def _peek(op: dict) -> dict:
        return {**op["response"], "timestamp": now()}

    def _advance(self, op: dict) -> Optional[dict]:
        """Apply the next script step (one per poll). None: the step was FORGET."""
        response = op["response"]
        if response["status"] == "CANCELLING" and op.get("confirm_cancel_on_poll"):
            self._cancelled(response)
        elif response["status"] not in TERMINAL and response["status"] != "CANCELLING" and op["script"]:
            step = op["script"][min(op["step"], len(op["script"]) - 1)]
            op["step"] += 1
            if step == FORGET:
                return None
            changed = any(response.get(k) != v for k, v in step.items())
            response.update(step)
            response["sequence"] += 1 if changed else 0
        return self._peek(op)

    @staticmethod
    def _cancelled(response: dict) -> None:
        response.update(status="CANCELLED", phase="IDLE", base_stopped=True, control_released=True,
                        sequence=response["sequence"] + 1, message="Cancellation completed")

    def _poll(self, handler, op_id: str) -> None:
        with self._lock:
            self._polls += 1
            stop = self.stop_after_polls is not None and self._polls >= self.stop_after_polls
            raw = self.raw_polls.pop(0) if self.raw_polls else None
            op = self.ops.get(op_id)
            if raw is None and op is not None:
                body = self._advance(op)
                if body is None:
                    self.ops.clear()
                    self.starts.clear()
                    op = None
        if stop:
            threading.Thread(target=self.stop, daemon=True).start()
        if raw is not None:
            return self._send(handler, 200, raw)
        if op is None:
            return self._send(handler, 404, {"error_code": "NOT_FOUND", "message": "Unknown operation_id"})
        self._send(handler, 200, {**body, **self.poll_patch})

    def _cancel(self, handler, op_id: str) -> None:
        with self._lock:
            self.cancels.append(op_id)
            op = self.ops.get(op_id)
            if op is not None and op["response"]["status"] not in TERMINAL:
                response = op["response"]
                if self.cancel_mode == "confirm":
                    self._cancelled(response)
                elif response["status"] != "CANCELLING":
                    response.update(status="CANCELLING", phase="STOPPING", sequence=response["sequence"] + 1,
                                    message="Cancelling")
                    op["confirm_cancel_on_poll"] = self.cancel_mode == "pending_then_confirm"
            body = self._peek(op) if op is not None else None
        if body is None:
            return self._send(handler, 404, {"error_code": "NOT_FOUND", "message": "Unknown operation_id"})
        self._send(handler, 200, body)

"""Pose adjustment adapters.

``AlignToTableAdapter`` is the ACTUAL integration: a thin wrapper that runs the adjustment repository's
``align_to_table.py`` unchanged, as a subprocess, and reads its exit code and its trial log. No alignment
logic lives here.

``MockAdjustmentAdapter`` is SIMULATED.
"""

from __future__ import annotations

import abc
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..config import AlignToTableConfig, MockAdjustmentConfig
from .process import ManagedProcess, ProcessResult


@dataclass
class AdjustmentResult:
    # The base is at the taught pose (the script's BASE_READY), verified by the adjustment controller.
    ready: bool
    # The adjustment controller has exited and its last base stop was confirmed. None = unknown.
    stopped: Optional[bool]
    reason: str = ""
    simulated: bool = False
    details: dict[str, Any] = field(default_factory=dict)


class AdjustmentAdapter(abc.ABC):
    is_mock: bool = False

    @abc.abstractmethod
    def describe(self) -> str: ...

    def preflight(self) -> list[str]:
        """Problems that would stop this adapter from running. Empty when fine."""
        return []

    @abc.abstractmethod
    def run(self, task_id: str, table_id: str, table_args: list[str]) -> AdjustmentResult:
        """Run the adjustment to the end. Blocks. Returns only after the controller has let go of the
        base, or with ``stopped`` not True if that could not be established."""

    @abc.abstractmethod
    def request_stop(self) -> bool:
        """Ask a running adjustment to stop. True means the request was sent, not that it stopped."""


class MockAdjustmentAdapter(AdjustmentAdapter):
    is_mock = True

    def __init__(self, config: MockAdjustmentConfig = MockAdjustmentConfig()) -> None:
        self.config = config
        self.calls: list[tuple[str, str]] = []

    def describe(self) -> str:
        return f"MOCK adjustment (simulated, no robot motion): outcome={self.config.outcome}"

    def run(self, task_id: str, table_id: str, table_args: list[str]) -> AdjustmentResult:
        self.calls.append((task_id, table_id))
        time.sleep(self.config.duration_s)
        if self.config.outcome == "ready":
            return AdjustmentResult(True, True, "BASE_READY (simulated)", simulated=True)
        if self.config.outcome == "fault":
            return AdjustmentResult(False, True, "FAULT: tag lost (simulated)", simulated=True)
        return AdjustmentResult(False, None, "base stop not confirmed (simulated)", simulated=True)

    def request_stop(self) -> bool:
        return False


def port_holders(port: str) -> list[str]:
    """Other processes that have the serial device ``port`` open, as "pid command" strings.

    Read from /proc, so it sees every process this user may inspect. The room-map base bridge holds the wheel
    port for as long as it runs and writes zero velocities to the wheels many times a second, even while
    disarmed; the alignment's pulses would be overridden.
    """
    try:
        device = os.path.realpath(port)
    except OSError:
        return []
    holders = []
    for pid in filter(str.isdigit, os.listdir("/proc")):
        if int(pid) == os.getpid():
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"/proc/{pid}/fd/{fd}") == device:
                    cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
                    holders.append(f"{pid} {cmd.strip()[:120]}")
                    break
            except OSError:
                continue
    return holders


def _option(args: list[str], name: str) -> Optional[str]:
    for i, arg in enumerate(args):
        if arg == name and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


class AlignToTableAdapter(AdjustmentAdapter):
    """Wraps ``python align_to_table.py ... --yes`` from the adjustment repository.

    What the script reports, as read from its source:
      exit 0  BASE_READY (or, with --dry-run, "measured, no motion")
      exit 1  fault, refusal to start, or Ctrl-C/SIGTERM; the final base stop was confirmed
      exit 2  the final base stop was NOT confirmed
    and a JSONL trial log whose last "summary" event carries the final state.
    """

    def __init__(self, config: AlignToTableConfig, log_dir: Path) -> None:
        self.config = config
        self.log_dir = Path(log_dir)
        self._process: Optional[ManagedProcess] = None

    def describe(self) -> str:
        mode = "DRY-RUN (measures only, base does not move)" if self.config.dry_run else "REAL MOTION"
        return f"align_to_table.py in {self.config.workdir} [{mode}]"

    def preflight(self, port_released_first: bool = False) -> list[str]:
        """``port_released_first``: navigation frees the wheel port before the alignment runs
        (navigation.base_handover), so another program holding it now is expected. ``run`` still checks."""
        problems = []
        workdir = Path(self.config.workdir)
        if not (workdir / self.config.script).is_file():
            problems.append(f"adjustment script not found: {workdir / self.config.script}")
        if not Path(self.config.python).is_file():
            problems.append(f"adjustment Python not found: {self.config.python}")
        if not self.config.dry_run and not port_released_first and (busy := self._wheel_port_busy()):
            problems.append(busy)
        return problems

    def _wheel_port_busy(self) -> Optional[str]:
        port = _option(self.config.args, "--port")
        if port is None:
            return None
        holders = port_holders(port)
        if not holders:
            return None
        return (f"wheel port {port} is in use by another program ({'; '.join(holders)}). Only one program may "
                "drive the wheels: stop the room-map base bridge (stop_bridge.sh) before a real alignment")

    def command(self, table_args: list[str]) -> list[str]:
        command = [self.config.python, self.config.script, *self.config.args, *table_args, "--yes"]
        if self.config.dry_run:
            command.append("--dry-run")
        return command

    def run(self, task_id: str, table_id: str, table_args: list[str]) -> AdjustmentResult:
        if not self.config.dry_run and (busy := self._wheel_port_busy()):
            # Refused before the script starts: nothing has moved.
            return AdjustmentResult(False, True, busy, details={"dry_run": False})
        self._process = ManagedProcess(
            self.command(table_args), self.config.workdir, self.config.timeout_s, self.config.stop_grace_s,
            output_path=self.log_dir / f"{task_id}_adjustment.log",
        )
        result = self._process.run()
        self._process = None
        return self.interpret(result)

    def request_stop(self) -> bool:
        return self._process.request_stop() if self._process is not None else False

    # ------------------------------------------------------------------ reading the result

    def _summary(self, result: ProcessResult) -> Optional[dict]:
        # With --retries every attempt prints its own "Log:" line. The last one is the attempt the exit code
        # belongs to; an earlier one is a faulted attempt that was retried.
        matches = re.findall(r"^Log: (.+)$", result.output, re.MULTILINE)
        if not matches:
            return None
        path = Path(matches[-1].strip())
        if not path.is_absolute():
            path = Path(self.config.workdir) / path
        try:
            lines = path.read_text().splitlines()
        except OSError:
            return None
        for line in reversed(lines):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("event") == "summary":
                event["log_path"] = str(path)
                return event
        return None

    def interpret(self, result: ProcessResult) -> AdjustmentResult:
        details: dict[str, Any] = {
            "command": result.command,
            "exit_code": result.exit_code,
            "duration_s": round(result.duration_s, 1),
            "output_log": str(result.output_path) if result.output_path else None,
            "dry_run": self.config.dry_run,
        }
        if result.start_error:
            return AdjustmentResult(False, True, f"adjustment could not be started: {result.start_error}", details=details)
        why = "timed out" if result.timed_out else "stop requested" if result.cancelled else ""
        if not result.exited:
            return AdjustmentResult(
                False, None,
                f"adjustment {why or 'did not finish'} and the script did not exit after SIGTERM; "
                "whether the base stopped is unknown",
                details=details,
            )
        if result.exit_code == 2:
            return AdjustmentResult(False, False, "adjustment reported: final base stop NOT confirmed", details=details)
        if result.exit_code not in (0, 1) or "Traceback (most recent call last)" in result.output:
            return AdjustmentResult(
                False, None,
                f"adjustment ended abnormally (exit {result.exit_code}); whether the base stopped is unknown: "
                f"{result.tail(3)}",
                details=details,
            )

        # Exit 0 or 1 without a crash: the script either never opened the wheel bus or confirmed its final stop.
        if self.config.dry_run:
            if result.exit_code == 0 and "Dry run: no motion." in result.output:
                measured = next((l.strip() for l in result.output.splitlines() if l.startswith("Current error:")), None)
                if measured is None:
                    # The script exits 0 in dry-run even when it saw no usable tag. That is not a measurement.
                    return AdjustmentResult(
                        False, True,
                        f"dry-run could not measure the table pose (base NOT moved): {result.tail(2)}",
                        simulated=True, details=details,
                    )
                return AdjustmentResult(
                    True, True, f"dry-run only: {measured} Base NOT moved, alignment NOT performed",
                    simulated=True, details=details,
                )
            return AdjustmentResult(False, True, f"adjustment dry-run failed: {result.tail(3)}", details=details)

        summary = self._summary(result)
        if summary is not None:
            details["summary"] = {k: summary.get(k) for k in ("state", "reason", "steps", "duration_s", "final_error", "log_path")}
        if result.exit_code == 0 and summary is not None and summary.get("state") == "BASE_READY":
            return AdjustmentResult(True, True, "BASE_READY", details=details)
        if result.exit_code == 0:
            return AdjustmentResult(
                False, True, "adjustment exited 0 but its log has no BASE_READY summary; not treating as ready",
                details=details,
            )
        reason = why or (f"{summary.get('state')}: {summary.get('reason')}" if summary else result.tail(3))
        return AdjustmentResult(False, True, f"adjustment did not reach BASE_READY ({reason})", details=details)

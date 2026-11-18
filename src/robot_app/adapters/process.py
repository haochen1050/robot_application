"""Runs an external controller (alignment script, policy rollout) as a child process.

The child owns the motors while it runs. This module never sends SIGKILL: killing a controller mid-command
could leave the wheels or arms at their last commanded value. On timeout or cancel it sends SIGTERM, which
both controllers handle by stopping the robot, and waits. If the child still does not exit, that is
reported as "stop unknown" and left for the operator.
"""

from __future__ import annotations

import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


@dataclass
class ProcessResult:
    command: list[str]
    exit_code: Optional[int]  # None: the process was still running when we gave up
    timed_out: bool
    cancelled: bool
    duration_s: float
    output: str
    output_path: Optional[Path] = None
    start_error: str = ""

    @property
    def exited(self) -> bool:
        return self.exit_code is not None

    def tail(self, lines: int = 6) -> str:
        return "\n".join(self.output.strip().splitlines()[-lines:])


class ManagedProcess:
    def __init__(self, command: list[str], cwd: str, timeout_s: float, stop_grace_s: float,
                 output_path: Optional[Path] = None) -> None:
        self.command = [str(c) for c in command]
        self.cwd = cwd
        self.timeout_s = timeout_s
        self.stop_grace_s = stop_grace_s
        self.output_path = output_path
        self._proc: Optional[subprocess.Popen] = None
        self._cancelled = threading.Event()

    def request_stop(self) -> bool:
        """Ask the child to stop (SIGTERM). Returns False if there is nothing running."""
        self._cancelled.set()
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return False
        proc.send_signal(signal.SIGTERM)
        return True

    def run(self) -> ProcessResult:
        start = time.monotonic()
        if self.output_path is not None:
            self.output_path.parent.mkdir(parents=True, exist_ok=True)
            sink = self.output_path.open("w+")
        else:
            import tempfile

            sink = tempfile.TemporaryFile("w+")
        timed_out = False
        exit_code: Optional[int] = None
        try:
            try:
                self._proc = subprocess.Popen(
                    self.command, cwd=self.cwd, stdin=subprocess.DEVNULL,
                    stdout=sink, stderr=subprocess.STDOUT, text=True,
                )
            except OSError as e:
                return ProcessResult(self.command, None, False, False, 0.0, "", self.output_path, start_error=str(e))
            deadline = start + self.timeout_s
            while True:
                try:
                    exit_code = self._proc.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    pass
                except KeyboardInterrupt:
                    # Ctrl-C: do not abandon the child. Ask it to stop and wait for it below.
                    self._cancelled.set()
                if self._cancelled.is_set() or time.monotonic() >= deadline:
                    timed_out = not self._cancelled.is_set()
                    if self._proc.poll() is None:
                        self._proc.send_signal(signal.SIGTERM)
                    try:
                        exit_code = self._proc.wait(timeout=self.stop_grace_s)
                    except subprocess.TimeoutExpired:
                        exit_code = None  # still running; deliberately not killed
                    break
            sink.flush()
            sink.seek(0)
            output = sink.read()
        finally:
            sink.close()
        return ProcessResult(
            self.command, exit_code, timed_out, self._cancelled.is_set(),
            time.monotonic() - start, output, self.output_path,
        )

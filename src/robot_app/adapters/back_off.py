"""Back off from the table before the return leg.

``WheelBackOffAdapter`` is REAL: it runs ``scripts/back_off.py`` with the XLeRobot Python, which reverses the
base straight back (-x) a short distance with one pulse and a verified stop. It needs the wheel port, so with
physical navigation it runs while room-map has freed the port (navigation.base_handover).

``MockBackOffAdapter`` is SIMULATED.
"""

from __future__ import annotations

import abc
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..config import BackOffConfig
from .adjustment import port_holders
from .process import ManagedProcess, ProcessResult


@dataclass
class BackOffResult:
    done: bool
    # The base is stopped and the script has let go of it. None = unknown.
    stopped: Optional[bool]
    reason: str = ""
    simulated: bool = False
    details: dict[str, Any] = field(default_factory=dict)


class BackOffAdapter(abc.ABC):
    is_mock: bool = False

    def __init__(self, config: BackOffConfig) -> None:
        self.config = config

    @abc.abstractmethod
    def describe(self) -> str: ...

    def preflight(self, port_released_first: bool = False) -> list[str]:
        return []

    @abc.abstractmethod
    def run(self, task_id: str) -> BackOffResult: ...


class MockBackOffAdapter(BackOffAdapter):
    is_mock = True

    def __init__(self, config: BackOffConfig) -> None:
        super().__init__(config)
        self.calls: list[str] = []

    def describe(self) -> str:
        return f"MOCK back-off (simulated, no robot motion): {self.config.distance_m:.2f} m, outcome={self.config.mock.outcome}"

    def run(self, task_id: str) -> BackOffResult:
        self.calls.append(task_id)
        time.sleep(self.config.mock.duration_s)
        outcome = self.config.mock.outcome
        if outcome == "done":
            return BackOffResult(True, True, f"reversed {self.config.distance_m:.2f} m (simulated)", simulated=True)
        if outcome == "fault":
            return BackOffResult(False, True, "back-off refused (simulated)", simulated=True)
        return BackOffResult(False, None, "base stop not confirmed (simulated)", simulated=True)


class WheelBackOffAdapter(BackOffAdapter):
    def __init__(self, config: BackOffConfig, log_dir: Path) -> None:
        super().__init__(config)
        self.log_dir = Path(log_dir)

    @property
    def _wheels(self):
        return self.config.wheels

    def describe(self) -> str:
        return (f"{self._wheels.script}: reverse {self.config.distance_m:.2f} m at {self._wheels.speed_mps:.2f} m/s "
                "[REAL MOTION]")

    def command(self) -> list[str]:
        return [self._wheels.python, self._wheels.script, "--port", self._wheels.port,
                "--distance", f"{self.config.distance_m}", "--speed", f"{self._wheels.speed_mps}"]

    def _port_busy(self) -> Optional[str]:
        holders = port_holders(self._wheels.port)
        if not holders:
            return None
        return (f"wheel port {self._wheels.port} is in use by another program ({'; '.join(holders)}); "
                "the back-off needs navigation to have freed it (navigation.base_handover)")

    def preflight(self, port_released_first: bool = False) -> list[str]:
        problems = []
        if not Path(self._wheels.script).is_file():
            problems.append(f"back-off script not found: {self._wheels.script}")
        if not Path(self._wheels.python).is_file():
            problems.append(f"back-off Python not found: {self._wheels.python}")
        if not port_released_first and (busy := self._port_busy()):
            problems.append(busy)
        return problems

    def run(self, task_id: str) -> BackOffResult:
        if busy := self._port_busy():
            return BackOffResult(False, True, f"{busy}. Base NOT moved")
        process = ManagedProcess(
            self.command(), str(Path(self._wheels.script).parent), self._wheels.timeout_s, self._wheels.stop_grace_s,
            output_path=self.log_dir / f"{task_id}_back_off.log",
        )
        return self.interpret(process.run())

    @staticmethod
    def interpret(result: ProcessResult) -> BackOffResult:
        details: dict[str, Any] = {"command": result.command, "exit_code": result.exit_code,
                                   "duration_s": round(result.duration_s, 1),
                                   "output_log": str(result.output_path) if result.output_path else None}
        if result.start_error:
            return BackOffResult(False, True, f"back-off could not be started: {result.start_error}", details=details)
        if not result.exited:
            why = "timed out" if result.timed_out else "stop requested" if result.cancelled else "did not finish"
            return BackOffResult(False, None, f"back-off {why} and the script did not exit; whether the base stopped "
                                 "is unknown", details=details)
        if result.exit_code == 2:
            return BackOffResult(False, False, "back-off reported: final base stop NOT confirmed", details=details)
        if result.exit_code not in (0, 1) or "Traceback (most recent call last)" in result.output:
            return BackOffResult(False, None, f"back-off ended abnormally (exit {result.exit_code}); whether the base "
                                 f"stopped is unknown: {result.tail(3)}", details=details)
        done = re.search(r"^BACKED_OFF (.+)$", result.output, re.MULTILINE)
        if result.exit_code == 0 and done:
            return BackOffResult(True, True, done.group(1), details=details)
        return BackOffResult(False, True, f"back-off did not complete: {result.tail(2)}", details=details)

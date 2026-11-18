"""VLA manipulation adapters.

``LerobotRolloutAdapter`` is the ACTUAL integration: it runs ``lerobot-rollout`` (lerobot 0.7.0, installed in
the XLeRobot environment) as a subprocess with a pi0.5 checkpoint. No policy code lives here.

A rollout that finishes says nothing about whether the cups are gone: ``lerobot-rollout`` runs the policy
for a fixed duration and stops. So this adapter reports only "rollout completed"; clearing is verified
separately (see ``orchestrator`` and ``operator``).

``MockVlaAdapter`` is SIMULATED.
"""

from __future__ import annotations

import abc
import json
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..config import LerobotRolloutConfig, MockVlaConfig
from .process import ManagedProcess, ProcessResult


@dataclass
class RolloutResult:
    # The policy ran to the end of its rollout without a fault. NOT the same as the task succeeding.
    completed: bool
    # The rollout process has exited and released the robot. None = unknown.
    stopped: Optional[bool]
    reason: str = ""
    simulated: bool = False
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class TravelPreparation:
    # True/False if the adapter itself put the robot into a travel pose; None if it cannot.
    performed: Optional[bool]
    note: str = ""


class VlaAdapter(abc.ABC):
    is_mock: bool = False

    @abc.abstractmethod
    def describe(self) -> str: ...

    def preflight(self) -> list[str]:
        return []

    @abc.abstractmethod
    def run(self, task_id: str, instruction: str) -> RolloutResult:
        """Run one policy rollout for ``instruction``. Blocks until the rollout process has exited."""

    @abc.abstractmethod
    def request_stop(self) -> bool: ...

    @abc.abstractmethod
    def prepare_for_travel(self) -> TravelPreparation:
        """Put the arms into a pose that is safe to drive with, if this adapter can."""


class MockVlaAdapter(VlaAdapter):
    is_mock = True

    def __init__(self, config: MockVlaConfig = MockVlaConfig()) -> None:
        self.config = config
        self.calls: list[tuple[str, str]] = []
        self.prepare_calls = 0

    def describe(self) -> str:
        return f"MOCK VLA (simulated, no robot motion): outcome={self.config.outcome}"

    def run(self, task_id: str, instruction: str) -> RolloutResult:
        self.calls.append((task_id, instruction))
        time.sleep(self.config.duration_s)
        if self.config.outcome == "completed":
            return RolloutResult(True, True, "rollout completed (simulated)", simulated=True)
        if self.config.outcome == "fault":
            return RolloutResult(False, True, "rollout fault (simulated)", simulated=True)
        return RolloutResult(False, None, "rollout process did not exit (simulated)", simulated=True)

    def request_stop(self) -> bool:
        return False

    def prepare_for_travel(self) -> TravelPreparation:
        self.prepare_calls += 1
        return TravelPreparation(True, "arms stowed (simulated)")


class LerobotRolloutAdapter(VlaAdapter):
    """Wraps ``lerobot-rollout --policy.path=<pi0.5> --robot.type=xlerobot_nohead --task=... --duration=...``.

    What the command reports, as read from lerobot/scripts/lerobot_rollout.py:
      exit 0  the duration elapsed (or it was signalled) and teardown ran
      exit 1  "Rollout ended by a terminal fault", after teardown ran
    Teardown returns the arms to the joint positions they had when the rollout started
    (``return_to_initial_position``), stops the base and, with the XLeRobot defaults, disables torque.
    """

    def __init__(self, config: LerobotRolloutConfig, log_dir: Path) -> None:
        self.config = config
        self.log_dir = Path(log_dir)
        self._process: Optional[ManagedProcess] = None

    def describe(self) -> str:
        return f"lerobot-rollout with {self.config.policy_path} [REAL MOTION]"

    def preflight(self) -> list[str]:
        problems = []
        executable = Path(self.config.executable)
        if not executable.is_file():
            problems.append(f"lerobot-rollout not found: {executable}")
        policy = Path(self.config.policy_path)
        for name in ("config.json", "model.safetensors"):
            if not (policy / name).is_file():
                problems.append(f"policy checkpoint incomplete: {policy / name} missing")
        problems.extend(self._tokenizer_problems(policy))
        python = executable.parent / "python"
        if python.is_file():
            modules = [
                ("datasets", "pip install 'lerobot[dataset]'; lerobot-rollout does not start without it"),
                ("transformers", "pip install 'lerobot[pi]'"),
                ("lerobot_robot_xlerobot", "pip install -e software/plugins/lerobot_robot_xlerobot"),
            ]
            if "--robot.type=xlerobot_nohead" in self.config.robot_args:
                modules.append((
                    "lerobot_robot_xlerobot_nohead",
                    "pip install --no-deps -e <robot_application>/plugins/lerobot_robot_xlerobot_nohead",
                ))
            for module, fix in modules:
                found = subprocess.run(
                    [str(python), "-c", f"import importlib.util,sys;sys.exit(importlib.util.find_spec('{module}') is None)"],
                    capture_output=True,
                ).returncode == 0
                if not found:
                    problems.append(f"'{module}' is not installed in {executable.parent.parent} (in that environment: {fix})")
        return problems

    @staticmethod
    def _tokenizer_problems(policy: Path) -> list[str]:
        """The checkpoint's preprocessor may name a tokenizer that lerobot fetches from Hugging Face at start.

        Only the local cache is looked at; nothing is requested from the network.
        """
        try:
            steps = json.loads((policy / "policy_preprocessor.json").read_text()).get("steps", [])
        except (OSError, ValueError):
            return []
        cache = Path(os.environ.get("HF_HUB_CACHE") or Path(os.environ.get("HF_HOME", "~/.cache/huggingface")) / "hub")
        problems = []
        for step in steps:
            name = (step.get("config") or {}).get("tokenizer_name")
            if name and not (cache.expanduser() / f"models--{name.replace('/', '--')}" / "snapshots").is_dir():
                problems.append(
                    f"tokenizer '{name}' is not in the Hugging Face cache; the rollout stops before connecting to "
                    f"the robot. If it is a gated model: accept its terms at https://huggingface.co/{name}, then "
                    "'hf auth login' and run the rollout once online"
                )
        return problems

    def command(self, instruction: str) -> list[str]:
        return [
            self.config.executable,
            f"--policy.path={self.config.policy_path}",
            *self.config.robot_args,
            *self.config.extra_args,
            f"--task={instruction}",
            f"--duration={self.config.duration_s:g}",
            "--return_to_initial_position=true",
        ]

    def run(self, task_id: str, instruction: str) -> RolloutResult:
        self._process = ManagedProcess(
            self.command(instruction), self.config.workdir,
            self.config.duration_s + self.config.startup_margin_s, self.config.stop_grace_s,
            output_path=self.log_dir / f"{task_id}_vla.log",
        )
        result = self._process.run()
        self._process = None
        return self.interpret(result)

    def request_stop(self) -> bool:
        return self._process.request_stop() if self._process is not None else False

    def interpret(self, result: ProcessResult) -> RolloutResult:
        details: dict[str, Any] = {
            "command": result.command,
            "exit_code": result.exit_code,
            "duration_s": round(result.duration_s, 1),
            "output_log": str(result.output_path) if result.output_path else None,
        }
        if result.start_error:
            return RolloutResult(False, True, f"rollout could not be started: {result.start_error}", details=details)
        if not result.exited:
            return RolloutResult(
                False, None,
                "rollout process did not exit after SIGTERM; whether the arms stopped is unknown",
                details=details,
            )
        ran_to_end = "Duration limit reached" in result.output
        finished = "Rollout finished" in result.output
        if result.exit_code == 0 and finished and ran_to_end and not result.cancelled and not result.timed_out:
            return RolloutResult(True, True, "policy rollout ran for its full duration", details=details)
        if result.exit_code == 0 and finished:
            return RolloutResult(False, True, "rollout was stopped before its duration elapsed", details=details)
        if result.exit_code == 1 and "Rollout ended by a terminal fault" in result.output:
            return RolloutResult(False, True, f"rollout ended by a terminal fault: {result.tail(2)}", details=details)
        return RolloutResult(
            False, None,
            f"rollout ended abnormally (exit {result.exit_code}); teardown is not confirmed: {result.tail(3)}",
            details=details,
        )

    def prepare_for_travel(self) -> TravelPreparation:
        return TravelPreparation(
            None,
            "No stow routine exists in the VLA or XLeRobot repositories. lerobot-rollout moved the arms back to "
            "the joint positions they had when the rollout started and then released them (torque off by default).",
        )

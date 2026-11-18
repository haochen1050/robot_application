"""Operator confirmation for conditions that no repository can measure.

An answer is True, False or None. None means unknown (no answer, no terminal) and is never treated as yes.
"""

from __future__ import annotations

import abc
import sys
from typing import Optional


class Operator(abc.ABC):
    simulated: bool = False

    @abc.abstractmethod
    def confirm(self, question: str) -> Optional[bool]: ...


class ConsoleOperator(Operator):
    def confirm(self, question: str) -> Optional[bool]:
        if not sys.stdin.isatty():
            print(f"[OPERATOR] {question} -> no terminal to ask on; recorded as UNKNOWN")
            return None
        while True:
            try:
                answer = input(f"[OPERATOR] {question} [y = yes / n = no / u = cannot tell]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return None
            if answer in ("y", "yes"):
                return True
            if answer in ("n", "no"):
                return False
            if answer in ("u", "unknown", ""):
                return None


class FixedOperator(Operator):
    """SIMULATED answer, for mock runs and tests."""

    simulated = True

    def __init__(self, answer: Optional[bool]) -> None:
        self.answer = answer
        self.questions: list[str] = []

    def confirm(self, question: str) -> Optional[bool]:
        self.questions.append(question)
        return self.answer


def answer_from_config(value: str) -> Optional[bool]:
    return {"yes": True, "no": False, "unknown": None}[value]

"""Task validation: ParsedIntent -> typed Command, or a list of reasons it was refused.

The language model's output is treated as a suggestion. A command is accepted only if the table and object
are configured, the operator's own text actually names them, and the task is one the pipeline supports.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .commands import Command, NavigateCommand, ParsedIntent, PickUpAllCommand
from .config import AppConfig


@dataclass
class ValidationResult:
    command: Optional[Command] = None
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.command is not None and not self.errors


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _mentions(text: str, name: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(_norm(name))}(?![a-z0-9])", _norm(text)) is not None


def _lookup(value: Optional[str], entries: dict) -> Optional[str]:
    """Configured ID for a name the model produced, by ID or alias."""
    if not value:
        return None
    wanted = _norm(value)
    for entry_id, entry in entries.items():
        if wanted in {_norm(entry_id), *(_norm(a) for a in entry.aliases)}:
            return entry_id
    return None


def _named_in(text: str, entry_id: str, entries: dict) -> bool:
    return any(_mentions(text, name) for name in (entry_id, *entries[entry_id].aliases))


def validate(intent: ParsedIntent, original_text: str, config: AppConfig) -> ValidationResult:
    result = ValidationResult()
    if intent.intent == "unsupported":
        result.errors.append(f"unsupported command: {intent.reason or 'not a task this robot can do'}")
        return result

    table_id = _lookup(intent.table, config.tables)
    if not intent.table:
        result.errors.append("no table was named")
    elif table_id is None:
        result.errors.append(f"unknown table '{intent.table}' (known: {', '.join(config.tables)})")
    elif not _named_in(original_text, table_id, config.tables):
        result.errors.append(f"the command does not name {table_id}; refusing the parser's guess")
    tables_named = [t for t in config.tables if _named_in(original_text, t, config.tables)]
    if len(tables_named) > 1:
        result.errors.append(f"more than one table named ({', '.join(tables_named)}); one task, one table")

    if intent.intent == "navigate":
        if not result.errors:
            result.command = NavigateCommand(table_id=table_id)
        return result

    object_id = _lookup(intent.object, config.objects)
    if not intent.object:
        result.errors.append("no object to pick up was named")
    elif object_id is None:
        result.errors.append(f"unsupported object '{intent.object}' (supported: {', '.join(config.objects)})")
    elif not _named_in(original_text, object_id, config.objects):
        result.errors.append(f"the command does not name a {object_id}; refusing the parser's guess")
    if intent.quantity != "all":
        result.errors.append(
            f"only 'pick up all <object>' is supported; the command asks for quantity '{intent.quantity or 'unspecified'}'"
        )
    if not result.errors:
        result.command = PickUpAllCommand(table_id=table_id, object=object_id)
    return result


def validate_command(command: Command, config: AppConfig) -> ValidationResult:
    """Checks for a command given directly as typed JSON."""
    result = ValidationResult()
    if command.table_id not in config.tables:
        result.errors.append(f"unknown table '{command.table_id}' (known: {', '.join(config.tables)})")
    if isinstance(command, PickUpAllCommand) and command.object not in config.objects:
        result.errors.append(f"unsupported object '{command.object}' (supported: {', '.join(config.objects)})")
    if not result.errors:
        result.command = command
    return result

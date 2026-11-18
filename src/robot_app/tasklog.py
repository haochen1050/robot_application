"""Task logging: one JSONL file per task, mirrored to the Python logger."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("robot_app.task")


class TaskLog:
    def __init__(self, task_id: str, log_dir: Optional[str | Path]) -> None:
        self.task_id = task_id
        self.events: list[dict[str, Any]] = []
        self.path: Optional[Path] = None
        self._lock = threading.Lock()
        self._file = None
        if log_dir is not None:
            directory = Path(log_dir) / "tasks"
            directory.mkdir(parents=True, exist_ok=True)
            self.path = directory / f"{task_id}.jsonl"
            self._file = self.path.open("a")

    def event(self, kind: str, data: Optional[dict[str, Any]] = None) -> None:
        record = {
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "task_id": self.task_id,
            "event": kind,
            **(data or {}),
        }
        with self._lock:
            self.events.append(record)
            if self._file is not None:
                self._file.write(json.dumps(record, default=str) + "\n")
                self._file.flush()
        logger.info("%s %s %s", self.task_id, kind, json.dumps(data or {}, default=str))

    def of_kind(self, kind: str) -> list[dict[str, Any]]:
        return [e for e in self.events if e["event"] == kind]

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
            self._file = None

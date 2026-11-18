"""Two safeguards shared by every task: one task at a time, and a latch that blocks motion.

``TaskSlot`` lets one task own the robot. A second task is refused, not queued. The lock is a file lock
too, so two application processes on the same machine cannot both command the robot.

``MotionBlock`` is set when the application cannot confirm that something it started has stopped. While it
is set no new task starts. It is kept in a file, so restarting the application does not clear it; an
operator clears it after checking the robot.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional


class TaskSlot:
    def __init__(self, runtime_dir: Optional[str | Path]) -> None:
        self._thread_lock = threading.Lock()
        self._path = Path(runtime_dir) / "task.lock" if runtime_dir is not None else None
        self._file = None
        self.owner: Optional[str] = None

    def acquire(self, task_id: str) -> bool:
        if not self._thread_lock.acquire(blocking=False):
            return False
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            handle = self._path.open("a+")
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                handle.close()
                self._thread_lock.release()
                return False
            handle.seek(0)
            handle.truncate()
            handle.write(f"{task_id} pid={os.getpid()}\n")
            handle.flush()
            self._file = handle
        self.owner = task_id
        return True

    def release(self) -> None:
        self.owner = None
        if self._file is not None:
            fcntl.flock(self._file, fcntl.LOCK_UN)
            self._file.close()
            self._file = None
        self._thread_lock.release()


class MotionBlock:
    def __init__(self, runtime_dir: Optional[str | Path]) -> None:
        self._path = Path(runtime_dir) / "motion_block.json" if runtime_dir is not None else None
        self._memory: Optional[dict] = None

    def get(self) -> Optional[dict]:
        if self._path is None:
            return self._memory
        try:
            return json.loads(self._path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError):
            # An unreadable latch is treated as set.
            return {"reason": f"unreadable motion block file {self._path}", "task_id": None}

    def set(self, task_id: str, reason: str) -> None:
        record = {"task_id": task_id, "reason": reason, "time": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        self._memory = record
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(record, indent=2) + "\n")

    def clear(self) -> bool:
        was_set = self.get() is not None
        self._memory = None
        if self._path is not None:
            self._path.unlink(missing_ok=True)
        return was_set

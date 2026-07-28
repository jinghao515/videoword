from __future__ import annotations

import json
import os
import socket
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path


class ProjectLockedError(RuntimeError):
    pass


class ProjectLock(AbstractContextManager["ProjectLock"]):
    def __init__(self, project_dir: Path, operation: str, input_project: str | None = None):
        self.path = (
            project_dir / ".locks" / "runs" / f"{input_project}.lock"
            if input_project
            else project_dir / ".locks" / "workflow.lock"
        )
        self.global_path = project_dir / ".locks" / "workflow.lock" if input_project else None
        self.operation = operation
        self.acquired = False
        self._global_acquired = False

    def __enter__(self) -> "ProjectLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.global_path is not None:
            self.global_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "operation": self.operation,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            if self.global_path is not None:
                global_descriptor = os.open(self.global_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                with os.fdopen(global_descriptor, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, indent=2)
                self._global_acquired = True
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            if self._global_acquired and self.global_path is not None:
                self.global_path.unlink(missing_ok=True)
                self._global_acquired = False
            locked_path = self.global_path if self.global_path and self.global_path.exists() else self.path
            detail = locked_path.read_text(encoding="utf-8", errors="replace")
            raise ProjectLockedError(
                f"Project is locked. Remove only after confirming it is stale: {locked_path}\n{detail}"
            ) from exc
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        self.acquired = True
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if self.acquired:
            self.path.unlink(missing_ok=True)
            self.acquired = False
        if self._global_acquired and self.global_path is not None:
            self.global_path.unlink(missing_ok=True)
            self._global_acquired = False

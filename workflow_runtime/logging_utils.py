from __future__ import annotations

import json
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any


def new_run_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]


class RunLogger:
    def __init__(
        self,
        project_dir: Path,
        logs_name: str,
        operation: str,
        debug: bool = False,
        *,
        input_project: str | None = None,
        run_id: str | None = None,
    ):
        self.run_id = run_id or new_run_id()
        base = project_dir / logs_name
        if input_project:
            base /= input_project
        self.directory = base / self.run_id
        self.directory.mkdir(parents=True, exist_ok=False)
        self.path = self.directory / "events.jsonl"
        self.debug = debug
        self.event("run_started", operation=operation, debug=debug)

    def event(self, event: str, **details: Any) -> None:
        payload = {
            "timestamp": datetime.now().astimezone().isoformat(),
            "event": event,
            **details,
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def debug_artifact(self, name: str, content: str) -> Path | None:
        if not self.debug:
            return None
        path = self.directory / name
        path.write_text(content, encoding="utf-8")
        return path


def prune_logs(logs_dir: Path, keep: int) -> list[str]:
    if keep < 1 or not logs_dir.exists():
        return []
    directories = sorted((path for path in logs_dir.iterdir() if path.is_dir()), key=lambda p: p.name)
    removed: list[str] = []
    for path in directories[:-keep]:
        shutil.rmtree(path)
        removed.append(path.name)
    return removed

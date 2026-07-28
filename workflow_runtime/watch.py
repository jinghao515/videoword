from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from .documents import SUPPORTED_EXTENSIONS
from .index import build_index
from .locking import ProjectLock
from .prepare import prepare_scope, synchronize_deletions


EventCallback = Callable[..., None]
Snapshot = dict[str, tuple[int, int]]


def source_snapshot(project_dir: Path, config: dict[str, Any]) -> Snapshot:
    snapshot: Snapshot = {}
    for scope in ("zhishi", "geng"):
        base = project_dir / config["paths"][scope]
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            stat = path.stat()
            snapshot[f"{scope}/{path.relative_to(base).as_posix()}"] = (stat.st_size, stat.st_mtime_ns)
    return snapshot


def watch_project(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    *,
    poll_seconds: int = 3,
    stable_seconds: int = 5,
    once: bool = False,
    approve_native_pdf: bool = False,
    approve_quality: bool = False,
    approve_mineru_low_memory: bool = False,
    progress: EventCallback | None = None,
) -> dict[str, Any]:
    emit = progress or (lambda *_args, **_kwargs: None)
    poll_seconds = max(1, poll_seconds)
    stable_seconds = max(0, stable_seconds)
    previous: Snapshot = {}
    pending: dict[str, tuple[tuple[int, int], float]] = {}
    cycles = 0
    idle_cycles = 0
    emit("watch_started", project=str(project_dir), poll_seconds=poll_seconds, stable_seconds=stable_seconds)
    while True:
        current = source_snapshot(project_dir, config)
        detected = {path for path, signature in current.items() if previous.get(path) != signature}
        deleted = set(previous) - set(current)
        now = time.monotonic()
        for path in deleted:
            pending.pop(path, None)
        for path in detected:
            pending[path] = (current[path], now)
        for path, (signature, first_seen) in list(pending.items()):
            if path not in current:
                pending.pop(path, None)
            elif current[path] != signature:
                pending[path] = (current[path], now)

        if deleted:
            emit("watch_change_detected", changed=len(pending), deleted=len(deleted))
            rebuild_scopes: list[str] = []
            with ProjectLock(project_dir, "watch-delete-sync"):
                for scope in ("zhishi", "geng"):
                    removed = synchronize_deletions(root, project_dir, config, scope, progress=emit)
                    if removed:
                        rebuild_scopes.append(scope)
            for scope in rebuild_scopes:
                try:
                    build_index(root, project_dir, config, scope, progress=emit)
                except RuntimeError as exc:
                    if "already building" not in str(exc):
                        raise

        stable_changed = {
            path for path, (_signature, first_seen) in pending.items() if now - first_seen >= stable_seconds
        }
        if pending and stable_changed == set(pending):
            emit("watch_change_detected", changed=len(pending), deleted=len(deleted))
            rebuild_scopes = []
            with ProjectLock(project_dir, "watch-prepare"):
                for scope in ("zhishi", "geng"):
                    result = prepare_scope(
                        root,
                        project_dir,
                        config,
                        scope,
                        approve_native_pdf=approve_native_pdf,
                        approve_quality=approve_quality,
                        approve_mineru_low_memory=approve_mineru_low_memory,
                        progress=emit,
                    )
                    blocked = result["failed"] or result["approval_required"] or result["quality_warning"]
                    if not blocked and (result["converted"] or result["deleted"]):
                        rebuild_scopes.append(scope)
            for scope in rebuild_scopes:
                try:
                    build_index(root, project_dir, config, scope, progress=emit)
                except RuntimeError as exc:
                    if "already building" not in str(exc):
                        raise
            cycles += 1
            pending.clear()
            idle_cycles = 0
            if once:
                return {"status": "completed", "cycles": cycles, "files": len(current)}
        elif pending:
            emit("watch_waiting_for_stable_files", count=len(pending), stable_seconds=stable_seconds)
        else:
            idle_cycles += 1
            if idle_cycles % 20 == 0:
                emit("watch_idle", files=len(current))
            if once:
                return {"status": "unchanged", "cycles": cycles, "files": len(current)}

        previous = current
        time.sleep(poll_seconds)

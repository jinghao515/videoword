from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import time
import uuid
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import RUNTIME_VERSION
from .documents import sha256_file


INDEX_SCHEMA = 2
POINTER_SCHEMA = 1
CHECKPOINT_SCHEMA = 1


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return default


def write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + f".{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def scope_paths(project_dir: Path, config: dict[str, Any], scope: str) -> dict[str, Path]:
    rag_dir = project_dir / config["paths"]["rag"]
    index_dir = rag_dir / "index"
    return {
        "rag": rag_dir,
        "index": index_dir,
        "pointer": index_dir / f"{scope}.current.json",
        "legacy_index": index_dir / f"{scope}.json",
        "legacy_embeddings": index_dir / f"{scope}.embeddings.npy",
        "generations": index_dir / "generations" / scope,
        "build": rag_dir / "build" / scope,
        "quarantine": rag_dir / "quarantine" / scope,
        "lock": project_dir / ".locks" / f"index-{scope}.lock",
    }


def _sha256_optional(path: Path) -> str | None:
    return sha256_file(path) if path.is_file() else None


def source_snapshot(project_dir: Path, config: dict[str, Any], scope: str) -> dict[str, dict[str, Any]]:
    paths = scope_paths(project_dir, config, scope)
    manifest = read_json(paths["rag"] / "manifest.json", {"files": {}})
    snapshot: dict[str, dict[str, Any]] = {}
    for key, entry in sorted(manifest.get("files", {}).items()):
        if not key.startswith(f"{scope}/") or entry.get("status") != "ready":
            continue
        source_path = str(entry.get("source_path") or key)
        metadata = project_dir / str(entry.get("metadata_path", ""))
        source = project_dir.parent.parent / source_path
        user_meta = source.with_name(source.name + ".meta.yaml")
        snapshot[source_path] = {
            "source_path": source_path,
            "source_hash": entry.get("sha256"),
            "metadata_path": entry.get("metadata_path"),
            "metadata_hash": _sha256_optional(metadata),
            "authority_hash": _sha256_optional(user_meta),
            "parser": entry.get("parser"),
            "quality": entry.get("quality"),
        }

    corrections = project_dir / config["paths"]["corrections"] / scope
    if corrections.exists():
        root = project_dir.parent.parent
        for path in sorted(corrections.rglob("*.md")):
            relative = path.resolve().relative_to(root.resolve()).as_posix()
            snapshot[relative] = {
                "source_path": relative,
                "source_hash": sha256_file(path),
                "metadata_path": None,
                "metadata_hash": None,
                "authority_hash": None,
                "parser": "human-correction",
                "quality": "ok",
            }
    return snapshot


def build_fingerprint(
    snapshot: dict[str, dict[str, Any]],
    config: dict[str, Any],
    scope: str,
    model_fingerprint: str | None,
) -> str:
    payload = {
        "schema_version": INDEX_SCHEMA,
        "runtime_version": RUNTIME_VERSION,
        "scope": scope,
        "sources": snapshot,
        "chunk_policy": config["rag"][scope],
        "embedding_model_fingerprint": model_fingerprint,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _resolve_project_path(project_dir: Path, value: str | None) -> Path | None:
    if not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else project_dir / path


def active_index(project_dir: Path, config: dict[str, Any], scope: str) -> dict[str, Any] | None:
    paths = scope_paths(project_dir, config, scope)
    pointer = read_json(paths["pointer"], None)
    if isinstance(pointer, dict):
        index_path = _resolve_project_path(project_dir, pointer.get("index_path"))
        embeddings_path = _resolve_project_path(project_dir, pointer.get("embeddings_path"))
        if index_path and index_path.is_file():
            return {
                "kind": "generation",
                "generation_id": pointer.get("generation_id"),
                "index_path": index_path,
                "embeddings_path": embeddings_path,
                "pointer": pointer,
            }
    if paths["legacy_index"].is_file():
        return {
            "kind": "legacy",
            "generation_id": "legacy",
            "index_path": paths["legacy_index"],
            "embeddings_path": paths["legacy_embeddings"],
            "pointer": None,
        }
    return None


def _payload_source_snapshot(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    saved = payload.get("source_snapshot")
    if isinstance(saved, dict):
        return saved
    result: dict[str, dict[str, Any]] = {}
    for chunk in payload.get("chunks", []):
        occurrences = chunk.get("occurrences") or [chunk]
        for occurrence in occurrences:
            path = occurrence.get("source_path")
            if not path:
                continue
            result[str(path)] = {
                "source_path": str(path),
                "source_hash": occurrence.get("source_hash"),
            }
    return result


def source_entry_matches(saved: dict[str, Any], current: dict[str, Any]) -> bool:
    if current.get("source_hash") != saved.get("source_hash"):
        return False
    for field in ("metadata_hash", "authority_hash", "parser", "quality"):
        if saved.get(field) is not None and current.get(field) != saved.get(field):
            return False
    return True


def index_status(root: Path, project_dir: Path, config: dict[str, Any], scope: str) -> dict[str, Any]:
    paths = scope_paths(project_dir, config, scope)
    active = active_index(project_dir, config, scope)
    current_sources = source_snapshot(project_dir, config, scope)
    result: dict[str, Any] = {
        "scope": scope,
        "status": "missing",
        "active_generation": None,
        "active_index": None,
        "building": read_json(paths["build"] / "status.json", None),
        "source_count": len(current_sources),
        "quarantined_sources": [],
        "pending_sources": sorted(current_sources),
    }
    if active is None:
        if result["building"]:
            result["status"] = "index_building"
        return result

    payload = read_json(active["index_path"], None)
    if not isinstance(payload, dict):
        result.update({"status": "invalid", "reason": "active index JSON is unreadable"})
        return result
    saved_sources = _payload_source_snapshot(payload)
    quarantined = sorted(
        path
        for path, saved in saved_sources.items()
        if path not in current_sources
        or not source_entry_matches(saved, current_sources[path])
    )
    pending = sorted(
        path
        for path, current in current_sources.items()
        if path not in saved_sources
        or not source_entry_matches(saved_sources[path], current)
    )
    embedding = payload.get("embedding", {})
    embedding_path = active.get("embeddings_path")
    if embedding.get("available"):
        if not embedding_path or not Path(embedding_path).is_file():
            result.update({"status": "invalid", "reason": "active embedding matrix is missing"})
            return result
        try:
            import numpy as np

            matrix = np.load(embedding_path, mmap_mode="r")
            if len(matrix) != int(payload.get("chunk_count", -1)):
                result.update({"status": "invalid", "reason": "embedding row count does not match chunk_count"})
                return result
        except (OSError, ValueError) as exc:
            result.update({"status": "invalid", "reason": f"embedding matrix is unreadable: {exc}"})
            return result

    is_building = isinstance(result["building"], dict) and result["building"].get("status") == "index_building"
    status = "current" if not quarantined and not pending else "stale_building" if is_building else "stale"
    result.update(
        {
            "status": status,
            "active_generation": active["generation_id"],
            "active_index": active["index_path"].resolve().relative_to(root.resolve()).as_posix(),
            "active_source_count": int(payload.get("source_count", len(saved_sources))),
            "chunk_count": int(payload.get("chunk_count", len(payload.get("chunks", [])))),
            "quarantined_sources": quarantined,
            "pending_sources": pending,
            "legacy": active["kind"] == "legacy",
        }
    )
    return result


def process_start_time(pid: int | None = None) -> float:
    value = pid or os.getpid()
    try:
        import psutil

        return float(psutil.Process(value).create_time())
    except (ImportError, OSError):
        native = _windows_process_start_time(value)
        return native if native is not None else time.time()


def _windows_process_start_time(pid: int) -> float | None:
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return None
        creation = wintypes.FILETIME()
        exit_time = wintypes.FILETIME()
        kernel = wintypes.FILETIME()
        user = wintypes.FILETIME()
        try:
            if not ctypes.windll.kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ):
                return None
            ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            return ticks / 10_000_000 - 11_644_473_600
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    except (AttributeError, OSError, ValueError):
        return None


def process_matches(pid: int, expected_start: float | None) -> bool:
    try:
        import psutil

        process = psutil.Process(pid)
        if not process.is_running():
            return False
        return expected_start is None or abs(float(process.create_time()) - float(expected_start)) < 1.0
    except ImportError:
        native = _windows_process_start_time(pid)
        if native is not None:
            return expected_start is None or abs(native - float(expected_start)) < 1.0
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    except (OSError, ValueError):
        return False


def lock_is_live(payload: dict[str, Any], stale_after: int = 30) -> bool:
    if payload.get("host") != socket.gethostname():
        heartbeat = payload.get("heartbeat_epoch")
        return bool(heartbeat and time.time() - float(heartbeat) <= stale_after)
    try:
        pid = int(payload["pid"])
    except (KeyError, TypeError, ValueError):
        return False
    if not process_matches(pid, payload.get("process_start_time")):
        return False
    heartbeat = payload.get("heartbeat_epoch")
    return heartbeat is None or time.time() - float(heartbeat) <= stale_after


class IndexBuildLock(AbstractContextManager["IndexBuildLock"]):
    def __init__(self, project_dir: Path, config: dict[str, Any], scope: str, operation: str):
        self.paths = scope_paths(project_dir, config, scope)
        self.path = self.paths["lock"]
        self.scope = scope
        self.operation = operation
        self.token = uuid.uuid4().hex
        self.acquired = False
        self.payload: dict[str, Any] = {}

    def __enter__(self) -> "IndexBuildLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existing = read_json(self.path, None)
        if isinstance(existing, dict) and lock_is_live(existing):
            raise RuntimeError(f"Index {self.scope} is already building in pid {existing.get('pid')}")
        if self.path.exists():
            quarantine = self.paths["quarantine"]
            quarantine.mkdir(parents=True, exist_ok=True)
            destination = quarantine / f"stale-lock-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
            shutil.move(str(self.path), str(destination))
        self.payload = {
            "schema_version": 1,
            "token": self.token,
            "pid": os.getpid(),
            "process_start_time": process_start_time(),
            "host": socket.gethostname(),
            "scope": self.scope,
            "operation": self.operation,
            "created_at": utc_now(),
            "heartbeat_at": utc_now(),
            "heartbeat_epoch": time.time(),
        }
        descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(self.payload, handle, ensure_ascii=False, indent=2)
        self.acquired = True
        return self

    def heartbeat(self) -> None:
        if not self.acquired:
            return
        self.payload["heartbeat_at"] = utc_now()
        self.payload["heartbeat_epoch"] = time.time()
        write_json_atomic(self.path, self.payload)

    def __exit__(self, exc_type, exc, traceback) -> None:
        if not self.acquired:
            return
        current = read_json(self.path, {})
        if current.get("token") == self.token:
            self.path.unlink(missing_ok=True)
        self.acquired = False

from __future__ import annotations

import hashlib
import json
import math
import re
import gc
import shutil
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .config import RUNTIME_VERSION, relative_to_root
from .documents import Block, content_hash, read_text_file
from .index_state import (
    CHECKPOINT_SCHEMA,
    INDEX_SCHEMA,
    POINTER_SCHEMA,
    IndexBuildLock,
    active_index,
    build_fingerprint,
    index_status,
    read_json,
    scope_paths,
    source_entry_matches,
    source_snapshot,
    utc_now,
    write_json_atomic,
)
from .rag_models import embedding_status, rag_runtime_status



def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _read_mapping(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw = path.read_text(encoding="utf-8-sig")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        try:
            import yaml
        except ImportError:
            return {}
        value = yaml.safe_load(raw) or {}
    return value if isinstance(value, dict) else {}


def _auto_authority(source_path: str) -> dict[str, Any]:
    lowered = source_path.lower()
    level = 2
    reason = "attributed secondary or structured project source"
    if any(token in lowered for token in ("法律", "条约", "档案", "公报", "原文", "书信", "全集")):
        level, reason = 5, "filename suggests a primary or official source"
    elif any(token in lowered for token in ("学报", "论文", "研究", "journal", "doi")):
        level, reason = 4, "filename suggests an academic source"
    elif any(token in lowered for token in ("大学", "博物馆", "出版社", "university", "museum")):
        level, reason = 3, "filename suggests an institutional or formal publisher source"
    elif any(token in lowered for token in ("未知", "未署名", "网络摘录", "待核实")):
        level, reason = 0, "source attribution is too weak for factual support"
    return {"trust_level": level, "reason": reason, "estimated": True, "local_only": False}


def _authority(root: Path, source_relative: str, authority_path: Path) -> dict[str, Any]:
    source = root / source_relative
    user_meta = source.with_name(source.name + ".meta.yaml")
    automatic = _auto_authority(source_relative)
    supplied = _read_mapping(user_meta)
    if supplied:
        level = supplied.get("trust_level", supplied.get("authority", automatic["trust_level"]))
        try:
            level = max(0, min(5, int(level)))
        except (TypeError, ValueError):
            level = automatic["trust_level"]
        authority = {
            **automatic,
            **supplied,
            "trust_level": level,
            "estimated": False,
            "metadata_path": relative_to_root(user_meta, root),
        }
    else:
        authority = automatic
    _write_json(authority_path, authority)
    return authority


def _split_long(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    sentences = [part.strip() for part in re.split(r"(?<=[。！？!?；;])\s*|\n+", text) if part.strip()]
    parts: list[str] = []
    current = ""
    for sentence in sentences:
        if len(current) + len(sentence) <= max_chars:
            current += sentence
            continue
        if current:
            parts.append(current)
        while len(sentence) > max_chars:
            boundary = sentence.rfind("，", 0, max_chars)
            if boundary < max_chars // 2:
                boundary = max_chars
            parts.append(sentence[: boundary + (1 if boundary < max_chars else 0)])
            sentence = sentence[boundary + (1 if boundary < max_chars else 0) :]
        current = sentence
    if current:
        parts.append(current)
    return parts or [text[index : index + max_chars] for index in range(0, len(text), max_chars)]


def _make_chunk(source: dict[str, Any], blocks: list[dict[str, Any]], text: str, index: int) -> dict[str, Any]:
    digest = hashlib.sha256(f"{source['source_path']}\0{index}\0{text}".encode("utf-8")).hexdigest()
    headings = list(dict.fromkeys(block.get("heading") for block in blocks if block.get("heading")))
    locators = [block.get("locator", {}) for block in blocks]
    return {
        "chunk_id": digest[:24],
        "source_path": source["source_path"],
        "source_name": Path(source["source_path"]).name,
        "source_hash": source.get("sha256"),
        "content_hash": content_hash(text),
        "heading": " / ".join(headings) if headings else None,
        "locators": locators,
        "text": text.strip(),
        "trust_level": source["authority"]["trust_level"],
        "authority_reason": source["authority"].get("reason", ""),
        "authority_estimated": source["authority"].get("estimated", True),
        "local_only": bool(source["authority"].get("local_only", False)),
        "parser": source.get("parser_name", source.get("parser")),
        "parser_quality": source.get("quality", "ok"),
        "correction": bool(source.get("correction", False)),
    }


def _chunks_for_source(source: dict[str, Any], blocks: list[dict[str, Any]], policy: dict[str, int], scope: str) -> list[dict[str, Any]]:
    target = int(policy["target_chars"])
    overlap = int(policy["overlap_chars"])
    maximum = int(policy["max_chars"])
    chunks: list[dict[str, Any]] = []
    if scope == "geng":
        for block in blocks:
            for part in _split_long(block.get("text", ""), maximum):
                if part.strip():
                    chunks.append(_make_chunk(source, [block], part, len(chunks)))
        return chunks

    current_blocks: list[dict[str, Any]] = []
    current_text = ""
    for block in blocks:
        text = block.get("text", "").strip()
        if not text:
            continue
        parts = _split_long(text, maximum)
        for part in parts:
            candidate = f"{current_text}\n\n{part}".strip()
            heading_changed = current_blocks and block.get("heading") and block.get("heading") != current_blocks[-1].get("heading")
            if current_text and (len(candidate) > target or heading_changed):
                chunks.append(_make_chunk(source, current_blocks, current_text, len(chunks)))
                tail = current_text[-overlap:].strip() if overlap else ""
                current_text = f"{tail}\n\n{part}".strip()
                current_blocks = ([current_blocks[-1]] if tail and current_blocks else []) + [block]
            else:
                current_text = candidate
                current_blocks.append(block)
    if current_text:
        chunks.append(_make_chunk(source, current_blocks, current_text, len(chunks)))
    return chunks


def _correction_sources(root: Path, project_dir: Path, config: dict[str, Any], scope: str) -> Iterable[tuple[dict[str, Any], list[dict[str, Any]]]]:
    directory = project_dir / config["paths"]["corrections"] / scope
    if not directory.exists():
        return []
    result = []
    for path in sorted(directory.rglob("*.md")):
        text = read_text_file(path)
        blocks = []
        heading = None
        for line_number, paragraph in enumerate(re.split(r"\n\s*\n", text), start=1):
            value = paragraph.strip()
            if not value:
                continue
            if value.startswith("#"):
                heading = value.lstrip("# ").strip()
            blocks.append(
                {
                    "block_id": f"correction-{line_number}",
                    "text": value,
                    "heading": heading,
                    "locator": {"correction_block": line_number},
                }
            )
        source_relative = relative_to_root(path, root)
        source = {
            "source_path": source_relative,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "parser": "human-correction",
            "parser_name": "human-correction",
            "quality": "ok",
            "correction": True,
            "authority": {"trust_level": 5, "reason": "project-owned human correction", "estimated": False, "local_only": False},
        }
        result.append((source, blocks))
    return result


class IndexBuildError(RuntimeError):
    def __init__(self, message: str, status: str = "index_build_failed_retryable"):
        super().__init__(message)
        self.status = status


def _collect_chunks(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    scope: str,
) -> tuple[list[dict[str, Any]], int]:
    rag_dir = project_dir / config["paths"]["rag"]
    manifest = _read_json(rag_dir / "manifest.json", {"files": {}})
    chunks: list[dict[str, Any]] = []
    source_count = 0
    policy = config["rag"][scope]
    for key, entry in sorted(manifest.get("files", {}).items()):
        if not key.startswith(f"{scope}/") or entry.get("status") != "ready":
            continue
        metadata_path = project_dir / entry["metadata_path"]
        if not metadata_path.exists():
            continue
        metadata = _read_json(metadata_path, {})
        authority_path = metadata_path.with_suffix(".authority.json")
        source = {**entry, "authority": _authority(root, entry["source_path"], authority_path)}
        chunks.extend(_chunks_for_source(source, metadata.get("blocks", []), policy, scope))
        source_count += 1
    for source, blocks in _correction_sources(root, project_dir, config, scope):
        chunks.extend(_chunks_for_source(source, blocks, policy, scope))
        source_count += 1
    return chunks, source_count


def _occurrence(chunk: dict[str, Any]) -> dict[str, Any]:
    return {
        "occurrence_id": chunk["chunk_id"],
        "source_path": chunk["source_path"],
        "source_name": chunk["source_name"],
        "source_hash": chunk.get("source_hash"),
        "heading": chunk.get("heading"),
        "locators": chunk.get("locators", []),
        "trust_level": int(chunk.get("trust_level", 0)),
        "authority_reason": chunk.get("authority_reason", ""),
        "authority_estimated": bool(chunk.get("authority_estimated", True)),
        "local_only": bool(chunk.get("local_only", False)),
        "parser": chunk.get("parser"),
        "parser_quality": chunk.get("parser_quality", "ok"),
        "correction": bool(chunk.get("correction", False)),
    }


def _primary_occurrence(occurrences: list[dict[str, Any]]) -> dict[str, Any]:
    return sorted(
        occurrences,
        key=lambda item: (
            int(item.get("trust_level", 0)),
            bool(item.get("correction", False)),
            not bool(item.get("authority_estimated", True)),
            item.get("source_path", ""),
        ),
        reverse=True,
    )[0]


def _canonicalize(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for chunk in chunks:
        digest = str(chunk["content_hash"])
        if digest not in grouped:
            grouped[digest] = {
                "chunk_id": digest[:24],
                "content_hash": digest,
                "text": chunk["text"],
                "occurrences": [],
            }
        grouped[digest]["occurrences"].append(_occurrence(chunk))
    canonical: list[dict[str, Any]] = []
    for item in grouped.values():
        occurrences = item["occurrences"]
        primary = _primary_occurrence(occurrences)
        canonical.append(
            {
                **item,
                **{key: value for key, value in primary.items() if key != "occurrence_id"},
                "occurrence_count": len(occurrences),
                "source_note": f"该内容同时见于 {len(occurrences)} 个出处" if len(occurrences) > 1 else None,
            }
        )
    return canonical


def _active_vectors_by_content(
    project_dir: Path,
    config: dict[str, Any],
    scope: str,
    model_fingerprint: str | None,
) -> dict[str, Any]:
    active = active_index(project_dir, config, scope)
    if active is None or not active.get("embeddings_path"):
        return {}
    payload = read_json(active["index_path"], {})
    embedding = payload.get("embedding", {})
    if embedding.get("model_fingerprint") != model_fingerprint or not embedding.get("available"):
        return {}
    try:
        import numpy as np

        matrix = np.load(active["embeddings_path"], mmap_mode="r")
        chunks = payload.get("chunks", [])
        if len(matrix) != len(chunks):
            return {}
        return {str(chunk["content_hash"]): matrix[index].copy() for index, chunk in enumerate(chunks)}
    except (OSError, ValueError, KeyError):
        return {}


def _quarantine_build(paths: dict[str, Path], reason: str) -> Path | None:
    build_dir = paths["build"]
    if not build_dir.exists():
        return None
    paths["quarantine"].mkdir(parents=True, exist_ok=True)
    destination = paths["quarantine"] / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{reason}-{uuid.uuid4().hex[:8]}"
    shutil.move(str(build_dir), str(destination))
    return destination


def _write_npy_atomic(path: Path, value: Any) -> None:
    import numpy as np

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + f".{uuid.uuid4().hex}.tmp")
    with temporary.open("wb") as handle:
        np.save(handle, value)
    temporary.replace(path)


class _BuildMonitor:
    def __init__(self, lock: IndexBuildLock, status_path: Path, initial: dict[str, Any]):
        self.lock = lock
        self.status_path = status_path
        self.state = initial
        self.guard = threading.Lock()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name=f"videoword-index-{lock.scope}", daemon=True)

    def __enter__(self) -> "_BuildMonitor":
        self.update()
        self.thread.start()
        return self

    def update(self, **details: Any) -> None:
        with self.guard:
            self.state.update(details)
            self.state["heartbeat_at"] = utc_now()
            write_json_atomic(self.status_path, self.state)

    def _run(self) -> None:
        while not self.stopped.wait(10):
            with self.guard:
                self.lock.heartbeat()
                self.state["heartbeat_at"] = utc_now()
                write_json_atomic(self.status_path, self.state)

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.stopped.set()
        self.thread.join(timeout=2)
        if exc is not None:
            self.update(status=getattr(exc, "status", "index_build_failed_retryable"), reason=str(exc))


def _batch_checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _valid_saved_batch(path: Path, detail: dict[str, Any], expected_count: int) -> Any | None:
    if not path.is_file() or detail.get("count") != expected_count:
        return None
    if detail.get("sha256") != _batch_checksum(path):
        return None
    try:
        import numpy as np

        value = np.load(path)
        return value if len(value) == expected_count else None
    except (OSError, ValueError):
        return None


def _prune_generations(paths: dict[str, Path], current_generation: str) -> None:
    generations = paths["generations"]
    if not generations.exists():
        return
    candidates = sorted(
        (path for path in generations.iterdir() if path.is_dir()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    keep = {current_generation}
    keep.update([path.name for path in candidates if path.name != current_generation][:1])
    for path in candidates:
        if path.name not in keep:
            shutil.rmtree(path)
    if len(candidates) >= 2:
        paths["legacy_index"].unlink(missing_ok=True)
        paths["legacy_embeddings"].unlink(missing_ok=True)


def _build_once(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    scope: str,
    lock: IndexBuildLock,
    emit: Callable[..., None],
    *,
    force_rebuild: bool,
    restart: bool,
    extra_vectors: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    import numpy as np

    paths = scope_paths(project_dir, config, scope)
    model_path, embedding_error, model_fingerprint = embedding_status(root, config)
    snapshot = source_snapshot(project_dir, config, scope)
    fingerprint = build_fingerprint(snapshot, config, scope, model_fingerprint)
    status = index_status(root, project_dir, config, scope)
    if not force_rebuild and status["status"] == "current" and not paths["build"].exists():
        return ({"status": "unchanged", "scope": scope, **status}, {})
    if restart:
        _quarantine_build(paths, "restarted")

    raw_chunks, source_count = _collect_chunks(root, project_dir, config, scope)
    chunks = _canonicalize(raw_chunks)
    emit(
        "index_chunks",
        scope=scope,
        source_count=source_count,
        chunk_count=len(chunks),
        occurrence_count=len(raw_chunks),
    )
    checkpoint_path = paths["build"] / "checkpoint.json"
    checkpoint = read_json(checkpoint_path, None)
    if checkpoint_path.exists() and not isinstance(checkpoint, dict):
        _quarantine_build(paths, "corrupt-checkpoint")
        checkpoint = None
    if isinstance(checkpoint, dict) and checkpoint.get("fingerprint") != fingerprint:
        _quarantine_build(paths, "obsolete")
        checkpoint = None

    generation_id = (
        str(checkpoint.get("generation_id"))
        if isinstance(checkpoint, dict)
        else f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{fingerprint[:8]}"
    )
    batch_size = max(1, int(config["rag"].get("embedding_batch_size", 16)))
    previous_vectors = _active_vectors_by_content(project_dir, config, scope, model_fingerprint)
    if extra_vectors:
        previous_vectors.update(extra_vectors)
    vectors_by_position: list[Any | None] = [previous_vectors.get(chunk["content_hash"]) for chunk in chunks]
    missing_positions = [position for position, vector in enumerate(vectors_by_position) if vector is None]
    reused_count = len(chunks) - len(missing_positions)
    expected_batches = [missing_positions[offset : offset + batch_size] for offset in range(0, len(missing_positions), batch_size)]
    checkpoint = checkpoint or {
        "schema_version": CHECKPOINT_SCHEMA,
        "fingerprint": fingerprint,
        "generation_id": generation_id,
        "scope": scope,
        "batch_size": batch_size,
        "missing_positions": missing_positions,
        "batches": {},
        "stop_requested": False,
        "created_at": utc_now(),
    }
    checkpoint["updated_at"] = utc_now()
    paths["build"].mkdir(parents=True, exist_ok=True)
    write_json_atomic(paths["build"] / "plan.json", {"fingerprint": fingerprint, "chunks": chunks, "source_snapshot": snapshot})
    write_json_atomic(checkpoint_path, checkpoint)

    embedding_state: dict[str, Any] = {
        "model_path": relative_to_root(model_path, root),
        "available": embedding_error is None,
        "reason": embedding_error,
        "model_fingerprint": model_fingerprint,
    }
    initial_status = {
        "status": "index_building",
        "scope": scope,
        "generation_id": generation_id,
        "fingerprint": fingerprint,
        "pid": lock.payload.get("pid"),
        "process_start_time": lock.payload.get("process_start_time"),
        "started_at": checkpoint.get("created_at"),
        "completed": 0,
        "total": len(missing_positions),
        "reused": reused_count,
        "eta_status": "estimating",
    }
    encoded_count = 0
    batch_durations: list[float] = []
    with _BuildMonitor(lock, paths["build"] / "status.json", initial_status) as monitor:
        if embedding_error is None and chunks:
            required = max(512 * 1024 * 1024, int(len(chunks) * 1024 * 4 * 2.5))
            free = shutil.disk_usage(paths["build"].parent).free
            if free < required:
                monitor.update(status="index_build_insufficient_space", required_bytes=required, available_bytes=free)
                raise IndexBuildError(
                    f"insufficient disk space: need {required} bytes, have {free}",
                    status="index_build_insufficient_space",
                )
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(str(model_path), local_files_only=True)
            for batch_index, positions in enumerate(expected_batches):
                batch_path = paths["build"] / "batches" / f"{batch_index:08d}.npy"
                detail = checkpoint.get("batches", {}).get(str(batch_index), {})
                encoded = _valid_saved_batch(batch_path, detail, len(positions))
                if encoded is None and batch_path.exists() and detail:
                    corrupt_dir = paths["quarantine"] / f"corrupt-batches-{generation_id}"
                    corrupt_dir.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(batch_path), str(corrupt_dir / batch_path.name))
                    checkpoint.setdefault("batches", {}).pop(str(batch_index), None)
                if encoded is None:
                    started = time.monotonic()
                    last_error: Exception | None = None
                    for attempt in range(1, 4):
                        try:
                            encoded = model.encode(
                                [chunks[position]["text"] for position in positions],
                                normalize_embeddings=True,
                                show_progress_bar=False,
                            )
                            break
                        except Exception as exc:
                            last_error = exc
                            emit(
                                "embedding_batch_retry",
                                scope=scope,
                                batch=batch_index,
                                attempt=attempt,
                                max_attempts=3,
                                reason=str(exc),
                            )
                            if attempt < 3:
                                time.sleep(2 ** (attempt - 1))
                    if encoded is None:
                        raise IndexBuildError(f"embedding batch {batch_index} failed after 3 attempts: {last_error}")
                    _write_npy_atomic(batch_path, encoded)
                    duration = time.monotonic() - started
                    batch_durations.append(duration)
                    checkpoint.setdefault("batches", {})[str(batch_index)] = {
                        "count": len(positions),
                        "sha256": _batch_checksum(batch_path),
                        "duration_seconds": round(duration, 3),
                        "completed_at": utc_now(),
                    }
                    encoded_count += len(positions)
                for position, vector in zip(positions, encoded):
                    vectors_by_position[position] = vector
                current = sum(len(batch) for batch in expected_batches[: batch_index + 1])
                latest = read_json(checkpoint_path, {})
                checkpoint["stop_requested"] = bool(latest.get("stop_requested", checkpoint.get("stop_requested")))
                checkpoint["updated_at"] = utc_now()
                write_json_atomic(checkpoint_path, checkpoint)
                recent = batch_durations[-10:]
                eta_seconds = None
                if len(recent) >= 3:
                    remaining_batches = len(expected_batches) - batch_index - 1
                    eta_seconds = round(sum(recent) / len(recent) * remaining_batches)
                monitor.update(
                    completed=current,
                    total=len(missing_positions),
                    eta_status="ready" if eta_seconds is not None else "estimating",
                    eta_seconds=eta_seconds,
                )
                emit(
                    "embedding_progress",
                    scope=scope,
                    current=current,
                    total=max(1, len(missing_positions)),
                    reused=reused_count,
                    eta_seconds=eta_seconds,
                )
                if checkpoint.get("stop_requested"):
                    monitor.update(status="index_build_stopped", stopped_at=utc_now())
                    emit("index_build_stopped", scope=scope, completed=current, total=len(missing_positions))
                    return (
                        {
                            "status": "index_build_stopped",
                            "scope": scope,
                            "generation_id": generation_id,
                            "completed": current,
                            "total": len(missing_positions),
                        },
                        {},
                    )
            if any(vector is None for vector in vectors_by_position):
                raise IndexBuildError("checkpoint completed without vectors for every canonical chunk")
            vectors = np.asarray(vectors_by_position)
            embedding_state.update(
                {
                    "count": int(vectors.shape[0]),
                    "dimensions": int(vectors.shape[1]),
                    "reused_count": reused_count,
                    "encoded_count": len(missing_positions),
                    "resumed_count": len(missing_positions) - encoded_count,
                }
            )
        else:
            vectors = None

        current_snapshot = source_snapshot(project_dir, config, scope)
        current_fingerprint = build_fingerprint(current_snapshot, config, scope, model_fingerprint)
        vector_cache = {
            chunk["content_hash"]: vectors[index]
            for index, chunk in enumerate(chunks)
        } if vectors is not None else {}
        if current_fingerprint != fingerprint:
            monitor.update(status="index_build_obsolete", obsolete_at=utc_now())
            emit("index_build_obsolete", scope=scope, generation_id=generation_id)
            return ({"status": "index_build_obsolete", "scope": scope, "generation_id": generation_id}, vector_cache)

        generation = paths["generations"] / generation_id
        if generation.exists():
            paths["quarantine"].mkdir(parents=True, exist_ok=True)
            shutil.move(
                str(generation),
                str(paths["quarantine"] / f"unpublished-{generation_id}-{uuid.uuid4().hex[:8]}"),
            )
        generation.mkdir(parents=True, exist_ok=False)
        embedding_path = generation / "embeddings.npy"
        if vectors is not None:
            _write_npy_atomic(embedding_path, vectors)
        payload = {
            "schema_version": INDEX_SCHEMA,
            "runtime_version": RUNTIME_VERSION,
            "scope": scope,
            "generation_id": generation_id,
            "build_fingerprint": fingerprint,
            "created_at": utc_now(),
            "source_count": source_count,
            "chunk_count": len(chunks),
            "occurrence_count": len(raw_chunks),
            "source_snapshot": snapshot,
            "embedding": embedding_state,
            "chunks": chunks,
        }
        index_path = generation / "index.json"
        _write_json(index_path, payload)
        if embedding_state.get("available"):
            matrix = np.load(embedding_path, mmap_mode="r")
            if len(matrix) != len(chunks):
                raise IndexBuildError("published embedding row count does not match canonical chunk count")
        final_snapshot = source_snapshot(project_dir, config, scope)
        if build_fingerprint(final_snapshot, config, scope, model_fingerprint) != fingerprint:
            paths["quarantine"].mkdir(parents=True, exist_ok=True)
            shutil.move(
                str(generation),
                str(paths["quarantine"] / f"obsolete-generation-{generation_id}-{uuid.uuid4().hex[:8]}"),
            )
            monitor.update(status="index_build_obsolete", obsolete_at=utc_now())
            emit("index_build_obsolete", scope=scope, generation_id=generation_id)
            return ({"status": "index_build_obsolete", "scope": scope, "generation_id": generation_id}, vector_cache)
        pointer = {
            "schema_version": POINTER_SCHEMA,
            "scope": scope,
            "generation_id": generation_id,
            "index_path": index_path.relative_to(project_dir).as_posix(),
            "embeddings_path": embedding_path.relative_to(project_dir).as_posix() if vectors is not None else None,
            "published_at": utc_now(),
        }
        write_json_atomic(paths["pointer"], pointer)
        monitor.update(status="completed", completed=len(missing_positions), published_at=pointer["published_at"])
        emit("index_completed", scope=scope, source_count=source_count, chunk_count=len(chunks))
    shutil.rmtree(paths["build"], ignore_errors=True)
    _prune_generations(paths, generation_id)
    return (
        {
            "status": "ok",
            "scope": scope,
            "generation_id": generation_id,
            "source_count": source_count,
            "chunk_count": len(chunks),
            "occurrence_count": len(raw_chunks),
            "index_path": relative_to_root(index_path, root),
            "embedding": embedding_state,
        },
        {},
    )


def build_index(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    scope: str,
    *,
    progress: Callable[..., None] | None = None,
    force_rebuild: bool = False,
    restart: bool = False,
) -> dict[str, Any]:
    emit = progress or (lambda *_args, **_kwargs: None)
    extra_vectors: dict[str, Any] = {}
    with IndexBuildLock(project_dir, config, scope, "build-index") as lock:
        for attempt in range(3):
            result, reusable = _build_once(
                root,
                project_dir,
                config,
                scope,
                lock,
                emit,
                force_rebuild=force_rebuild,
                restart=restart and attempt == 0,
                extra_vectors=extra_vectors,
            )
            if result.get("status") != "index_build_obsolete":
                return result
            extra_vectors.update(reusable)
            force_rebuild = True
        raise IndexBuildError("source snapshot changed during three consecutive index builds")


def _tokens(text: str) -> list[str]:
    lowered = text.lower()
    tokens = re.findall(r"[a-z0-9]+(?:[-_.][a-z0-9]+)*", lowered)
    for segment in re.findall(r"[\u3400-\u9fff]+", lowered):
        tokens.extend(f"c1:{char}" for char in segment)
        tokens.extend(f"c2:{segment[index:index + 2]}" for index in range(max(0, len(segment) - 1)))
        tokens.extend(f"c3:{segment[index:index + 3]}" for index in range(max(0, len(segment) - 2)))
    return tokens


def _bm25(query: str, documents: list[str], k1: float = 1.5, b: float = 0.75) -> list[float]:
    if not documents:
        return []
    tokenized = [_tokens(document) for document in documents]
    query_tokens = list(dict.fromkeys(_tokens(query)))
    average_length = sum(map(len, tokenized)) / max(1, len(tokenized))
    document_frequency = Counter()
    for tokens in tokenized:
        document_frequency.update(set(tokens))
    scores: list[float] = []
    count = len(documents)
    for tokens in tokenized:
        frequencies = Counter(tokens)
        score = 0.0
        length_norm = k1 * (1 - b + b * len(tokens) / max(1, average_length))
        for token in query_tokens:
            frequency = frequencies[token]
            if not frequency:
                continue
            df = document_frequency[token]
            inverse = math.log(1 + (count - df + 0.5) / (df + 0.5))
            score += inverse * (frequency * (k1 + 1)) / (frequency + length_norm)
        scores.append(score)
    return scores


def _rank(scores: list[float]) -> list[int]:
    return [index for index, score in sorted(enumerate(scores), key=lambda item: item[1], reverse=True) if score > 0]


def search_index(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    scope: str,
    query: str,
    top_k: int,
    *,
    allow_bm25_only: bool = False,
    include_leads: bool = False,
) -> dict[str, Any]:
    active = active_index(project_dir, config, scope)
    if active is None:
        return {"status": "index_missing", "scope": scope, "query": query, "results": []}
    index_path = active["index_path"]
    index = _read_json(index_path, None)
    if index is None:
        return {"status": "index_invalid", "scope": scope, "query": query, "results": []}
    current_sources = source_snapshot(project_dir, config, scope)
    saved_sources = index.get("source_snapshot") or {
        occurrence.get("source_path"): {
            "source_hash": occurrence.get("source_hash"),
        }
        for chunk in index.get("chunks", [])
        for occurrence in (chunk.get("occurrences") or [_occurrence(chunk)])
        if occurrence.get("source_path")
    }
    quarantined_sources = sorted(
        path
        for path, saved in saved_sources.items()
        if path not in current_sources or not source_entry_matches(saved, current_sources[path])
    )
    pending_sources = sorted(
        path
        for path, current in current_sources.items()
        if path not in saved_sources or not source_entry_matches(saved_sources[path], current)
    )
    chunks: list[dict[str, Any]] = []
    source_positions: list[int] = []
    for position, chunk in enumerate(index.get("chunks", [])):
        occurrences = chunk.get("occurrences") or [_occurrence(chunk)]
        available = [
            occurrence
            for occurrence in occurrences
            if occurrence.get("source_path") in current_sources
            and occurrence.get("source_path") in saved_sources
            and source_entry_matches(saved_sources[occurrence["source_path"]], current_sources[occurrence["source_path"]])
        ]
        if not available:
            continue
        primary = _primary_occurrence(available)
        chunks.append(
            {
                **chunk,
                **{key: value for key, value in primary.items() if key != "occurrence_id"},
                "occurrences": available,
                "occurrence_count": len(available),
                "source_note": f"该内容同时见于 {len(available)} 个出处" if len(available) > 1 else None,
            }
        )
        source_positions.append(position)
    eligible_pairs = [
        (position, chunk)
        for position, chunk in enumerate(chunks)
        if include_leads or scope != "zhishi" or int(chunk.get("trust_level", 0)) > 0
    ]
    original_positions = [source_positions[position] for position, _ in eligible_pairs]
    eligible = [chunk for _, chunk in eligible_pairs]
    bm25_scores = _bm25(query, [chunk["text"] for chunk in eligible])
    bm25_rank = _rank(bm25_scores)
    embedding = index.get("embedding", {})
    embeddings_file = active.get("embeddings_path")
    embedding_rank: list[int] = []
    embedding_scores: list[float] = [0.0] * len(eligible)
    embedding_used = False
    runtime = rag_runtime_status(root, config)
    current_fingerprint = runtime["embedding"].get("fingerprint")
    index_fingerprint = embedding.get("model_fingerprint")
    if embedding.get("available") and current_fingerprint and index_fingerprint != current_fingerprint:
        embedding = {
            **embedding,
            "available": False,
            "reason": "embedding index was built with a different shared-model fingerprint; rebuild the project index",
        }
    if embedding.get("available") and embeddings_file and Path(embeddings_file).exists():
        model = None
        matrix = None
        try:
            import numpy as np
            from sentence_transformers import SentenceTransformer

            model_path = root / config["rag"]["embedding_model"]
            model = SentenceTransformer(str(model_path), local_files_only=True)
            query_vector = model.encode([query], normalize_embeddings=True, show_progress_bar=False)[0]
            matrix = np.load(embeddings_file, mmap_mode="r")
            embedding_scores = (matrix[original_positions] @ query_vector).tolist()
            embedding_rank = _rank(embedding_scores)
            embedding_used = True
        except Exception as exc:
            embedding = {**embedding, "available": False, "reason": f"embedding search failed: {exc}"}
        finally:
            # Reranking loads another multi-gigabyte model. Release the embedder
            # before constructing it to keep the CPU memory peak bounded.
            del model, matrix
            gc.collect()
    if not embedding_used and not allow_bm25_only:
        return {
            "status": "approval_required",
            "scope": scope,
            "query": query,
            "reason": embedding.get("reason") or "embedding index is unavailable",
            "risk": "BM25-only retrieval can miss semantic matches and synonyms",
            "requested_fallback": "bm25-only",
            "results": [],
        }

    rrf_k = int(config["rag"].get("rrf_k", 60))
    combined: dict[int, float] = {}
    for rank, index_value in enumerate(bm25_rank, start=1):
        combined[index_value] = combined.get(index_value, 0.0) + 1.0 / (rrf_k + rank)
    for rank, index_value in enumerate(embedding_rank, start=1):
        combined[index_value] = combined.get(index_value, 0.0) + 1.0 / (rrf_k + rank)
    ordered = sorted(combined, key=lambda value: combined[value], reverse=True)
    reranker_state: dict[str, Any] = {"used": False}
    reranker_path = (root / config["rag"]["reranker_model"]).resolve()
    reranker_runtime = runtime["reranker"]
    if reranker_runtime.get("available") and ordered:
        reranker = None
        try:
            from sentence_transformers import CrossEncoder

            reranker = CrossEncoder(str(reranker_path), local_files_only=True)
            candidate_count = min(max(top_k * 2, 12), 20, len(ordered))
            candidate_indexes = ordered[:candidate_count]
            candidate_pairs = [(query, eligible[index]["text"][:1600]) for index in candidate_indexes]
            reranker_scores = reranker.predict(candidate_pairs, batch_size=4, show_progress_bar=False)
            reranked = [
                index
                for index, _ in sorted(
                    zip(candidate_indexes, reranker_scores), key=lambda item: float(item[1]), reverse=True
                )
            ]
            ordered = reranked + [index for index in ordered if index not in set(reranked)]
            reranker_state = {"used": True, "model_path": relative_to_root(reranker_path, root)}
        except Exception as exc:
            reranker_state = {"used": False, "warning": f"reranker failed; using semantic and keyword fusion without reranking: {exc}"}
        finally:
            del reranker
            gc.collect()
    elif not reranker_runtime.get("available"):
        reranker_state = {
            "used": False,
            "warning": f"reranker is unavailable; using semantic and keyword fusion without reranking: {reranker_runtime.get('reason')}",
        }
    results: list[dict[str, Any]] = []
    seen_content: set[str] = set()
    for index_value in ordered:
        chunk = eligible[index_value]
        if chunk["content_hash"] in seen_content:
            continue
        seen_content.add(chunk["content_hash"])
        result = {
            **chunk,
            "rank": len(results) + 1,
            "score": round(combined[index_value], 8),
            "bm25_score": round(float(bm25_scores[index_value]), 6),
            "embedding_score": round(float(embedding_scores[index_value]), 6) if embedding_used else None,
            "send_to_model": not chunk.get("local_only", False),
        }
        results.append(result)
        if len(results) >= top_k:
            break
    context_parts = []
    for result in results:
        if not result["send_to_model"]:
            continue
        locator = json.dumps(result["locators"], ensure_ascii=False, separators=(",", ":"))
        additional = ""
        if result.get("occurrence_count", 1) > 1:
            sources = "; ".join(
                f"{item['source_path']} @ {json.dumps(item.get('locators', []), ensure_ascii=False, separators=(',', ':'))}"
                for item in result.get("occurrences", [])
            )
            additional = f"; also found in: {sources}"
        context_parts.append(
            f"[source: {result['source_path']}; locator: {locator}; trust: {result['trust_level']}{additional}]\n{result['text']}"
        )
    return {
        "status": "ok",
        "scope": scope,
        "query": query,
        "mode": "hybrid" if embedding_used else "bm25-only",
        "reranker": reranker_state,
        "index_path": relative_to_root(index_path, root),
        "index_freshness": "current" if not quarantined_sources and not pending_sources else "stale",
        "quarantined_sources": quarantined_sources,
        "pending_sources": pending_sources,
        "results": results,
        "model_context": "\n\n".join(context_parts),
    }

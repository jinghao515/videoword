from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout


MODELS = {
    "embedding": {"model_id": "BAAI/bge-m3", "relative_path": ".runtime/models/BAAI/bge-m3"},
    "reranker": {"model_id": "BAAI/bge-reranker-v2-m3", "relative_path": ".runtime/models/BAAI/bge-reranker-v2-m3"},
}
SIGNATURE_FILENAMES = {
    "config.json",
    "modules.json",
    "sentence_bert_config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "model.safetensors.index.json",
    "pytorch_model.bin.index.json",
}


def fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    for child in sorted(path.rglob("*")):
        if not child.is_file():
            continue
        relative = child.relative_to(path).as_posix()
        digest.update(f"{relative}\0{child.stat().st_size}\0".encode("utf-8"))
        if child.name in SIGNATURE_FILENAMES:
            digest.update(hashlib.sha256(child.read_bytes()).digest())
    return digest.hexdigest()


def relative(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def download_model(root: Path, kind: str, revision: str | None, replace: bool) -> dict[str, Any]:
    from modelscope import snapshot_download

    spec = MODELS[kind]
    destination = root / spec["relative_path"]
    if destination.exists() and not replace:
        if not (destination / "config.json").is_file():
            raise RuntimeError(f"Existing {kind} directory is incomplete: {destination}. Re-run with --replace.")
        return {
            "kind": kind,
            "model_id": spec["model_id"],
            "path": relative(destination, root),
            "downloaded": False,
            "fingerprint": fingerprint(destination),
        }
    backup: Path | None = None
    if destination.exists() and replace:
        backup = destination.with_name(f"{destination.name}.backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
        destination.rename(backup)
    staging = root / ".runtime" / "models" / ".staging" / f"{kind}-{uuid.uuid4().hex}"
    staging.parent.mkdir(parents=True, exist_ok=True)
    try:
        snapshot_download(model_id=spec["model_id"], revision=revision, local_dir=str(staging))
        if not (staging / "config.json").is_file():
            raise RuntimeError(f"ModelScope download did not produce config.json for {spec['model_id']}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # A second invocation may have finished while this one was downloading.
        # Reuse its complete destination instead of replacing a non-empty Windows directory.
        if destination.exists():
            if (destination / "config.json").is_file():
                shutil.rmtree(staging, ignore_errors=True)
                return {
                    "kind": kind,
                    "model_id": spec["model_id"],
                    "path": relative(destination, root),
                    "downloaded": False,
                    "reused_concurrent_download": True,
                    "fingerprint": fingerprint(destination),
                }
            raise RuntimeError(f"Destination appeared during download and is incomplete: {destination}")
        os.replace(staging, destination)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        if backup is not None and backup.exists() and not destination.exists():
            backup.rename(destination)
        raise
    return {
        "kind": kind,
        "model_id": spec["model_id"],
        "path": relative(destination, root),
        "downloaded": True,
        "fingerprint": fingerprint(destination),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="One-time ModelScope setup for videoword shared RAG models")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--revision", default=None, help="Optional ModelScope revision shared by both models")
    parser.add_argument("--replace", action="store_true", help="Replace existing model directories after preserving timestamped backups")
    args = parser.parse_args()
    root = args.root.resolve()
    if not (root / ".videoword-root").is_file():
        raise SystemExit(f"Workspace marker not found: {root / '.videoword-root'}")
    lock_path = root / ".runtime" / "models" / ".rag-setup.lock"
    try:
        with FileLock(str(lock_path), timeout=0):
            installed = [download_model(root, kind, args.revision, args.replace) for kind in MODELS]
    except Timeout as exc:
        raise SystemExit("Another RAG model setup is already running; wait for it to finish and retry.") from exc
    registry = {
        "schema_version": 1,
        "source": "modelscope",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "python": sys.executable,
        "models": {item["kind"]: {key: value for key, value in item.items() if key != "kind"} for item in installed},
    }
    registry_path = root / ".runtime" / "models" / "rag-model-manifest.json"
    registry_path.write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(registry, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

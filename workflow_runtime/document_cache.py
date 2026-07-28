from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return default


def _write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def cache_root(root: Path, config: dict[str, Any]) -> Path:
    configured = Path(config["conversion"].get("shared_cache", ".runtime/document-cache"))
    return configured if configured.is_absolute() else root / configured


def cache_key(
    source_hash: str,
    parser: str,
    config_fingerprint: str,
    converter_version: str,
) -> str:
    value = json.dumps(
        {
            "sha256": source_hash,
            "parser": parser,
            "config": config_fingerprint,
            "converter": converter_version,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def _registry(root: Path, config: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    base = cache_root(root, config)
    path = base / "registry.json"
    payload = _read(path, {"schema_version": SCHEMA_VERSION, "objects": {}, "refs": {}})
    payload.setdefault("schema_version", SCHEMA_VERSION)
    payload.setdefault("objects", {})
    payload.setdefault("refs", {})
    return path, payload


def _object_dir(root: Path, config: dict[str, Any], key: str) -> Path:
    return cache_root(root, config) / "objects" / key


def preflight_gc(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    path, registry = _registry(root, config)
    removed_refs: list[str] = []
    for ref, entry in list(registry["refs"].items()):
        source = root / ref
        if not source.exists():
            removed_refs.append(ref)
            del registry["refs"][ref]
    referenced = {entry.get("key") for entry in registry["refs"].values()}
    removed_objects: list[str] = []
    for key in list(registry["objects"]):
        if key not in referenced:
            shutil.rmtree(_object_dir(root, config, key), ignore_errors=True)
            removed_objects.append(key)
            del registry["objects"][key]
    registry["updated_at"] = _now()
    _write(path, registry)
    return {"removed_refs": removed_refs, "removed_objects": removed_objects}


def lookup(
    root: Path,
    config: dict[str, Any],
    key: str,
) -> dict[str, Any] | None:
    _, registry = _registry(root, config)
    entry = registry["objects"].get(key)
    object_dir = _object_dir(root, config, key)
    if not entry or not (object_dir / "markdown.md").exists() or not (object_dir / "metadata.json").exists():
        return None
    return entry


def materialize(
    root: Path,
    config: dict[str, Any],
    key: str,
    markdown_path: Path,
    metadata_path: Path,
    assets_path: Path,
    mineru_metadata_path: Path,
) -> bool:
    if lookup(root, config, key) is None:
        return False
    object_dir = _object_dir(root, config, key)
    markdown_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(object_dir / "markdown.md", markdown_path)
    shutil.copy2(object_dir / "metadata.json", metadata_path)
    cached_assets = object_dir / "assets"
    if cached_assets.exists():
        if assets_path.exists():
            shutil.rmtree(assets_path)
        shutil.copytree(cached_assets, assets_path)
    cached_mineru = object_dir / "mineru"
    if cached_mineru.exists():
        if mineru_metadata_path.exists():
            if mineru_metadata_path.is_dir():
                shutil.rmtree(mineru_metadata_path)
            else:
                mineru_metadata_path.unlink()
        if cached_mineru.is_dir():
            shutil.copytree(cached_mineru, mineru_metadata_path)
        else:
            mineru_metadata_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cached_mineru, mineru_metadata_path)
    return True


def publish(
    root: Path,
    config: dict[str, Any],
    key: str,
    *,
    source_ref: str,
    source_hash: str,
    parser: str,
    markdown_path: Path,
    metadata_path: Path,
    assets_path: Path,
    mineru_metadata_path: Path,
) -> None:
    base = cache_root(root, config)
    object_dir = _object_dir(root, config, key)
    object_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(markdown_path, object_dir / "markdown.md")
    shutil.copy2(metadata_path, object_dir / "metadata.json")
    if assets_path.exists():
        if (object_dir / "assets").exists():
            shutil.rmtree(object_dir / "assets")
        shutil.copytree(assets_path, object_dir / "assets")
    if mineru_metadata_path.exists():
        target = object_dir / "mineru"
        if target.exists():
            shutil.rmtree(target) if target.is_dir() else target.unlink()
        if mineru_metadata_path.is_dir():
            shutil.copytree(mineru_metadata_path, target)
        else:
            shutil.copy2(mineru_metadata_path, target)
    path, registry = _registry(root, config)
    registry["objects"][key] = {
        "key": key,
        "sha256": source_hash,
        "parser": parser,
        "updated_at": _now(),
    }
    registry["refs"][source_ref] = {
        "key": key,
        "sha256": source_hash,
        "updated_at": _now(),
    }
    registry["updated_at"] = _now()
    _write(path, registry)


def bind_reference(
    root: Path,
    config: dict[str, Any],
    *,
    source_ref: str,
    source_hash: str,
    key: str,
) -> None:
    path, registry = _registry(root, config)
    previous = registry["refs"].get(source_ref)
    if previous and previous.get("key") != key:
        _release_key(root, config, registry, previous.get("key"))
    registry["refs"][source_ref] = {"key": key, "sha256": source_hash, "updated_at": _now()}
    registry["updated_at"] = _now()
    _write(path, registry)


def release_reference(root: Path, config: dict[str, Any], source_ref: str) -> bool:
    path, registry = _registry(root, config)
    previous = registry["refs"].pop(source_ref, None)
    if not previous:
        return False
    removed = _release_key(root, config, registry, previous.get("key"))
    registry["updated_at"] = _now()
    _write(path, registry)
    return removed


def _release_key(root: Path, config: dict[str, Any], registry: dict[str, Any], key: str | None) -> bool:
    if not key:
        return False
    if any(entry.get("key") == key for entry in registry["refs"].values()):
        return False
    registry["objects"].pop(key, None)
    shutil.rmtree(_object_dir(root, config, key), ignore_errors=True)
    return True

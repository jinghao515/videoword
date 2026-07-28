from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import RUNTIME_VERSION, relative_to_root
from .document_cache import (
    bind_reference,
    cache_key,
    lookup,
    materialize,
    preflight_gc,
    publish,
    release_reference,
)
from .documents import (
    CONVERTER_VERSION,
    MINERU_EXTENSIONS,
    NATIVE_EXTENSIONS,
    SUPPORTED_EXTENSIONS,
    MinerUAdapter,
    convert_native,
    pdf_has_text_layer,
    sha256_file,
    write_converted,
)
from .mineru_api import MinerUApiAdapter


MANIFEST_SCHEMA = 1
EventCallback = Callable[..., None]
STABLE_NATIVE_PARSERS = {"native", "native-pdf-text", "native-pdf-fallback"}


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _fingerprint(value: Any) -> str:
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _derived_paths(project_dir: Path, rag_name: str, scope: str, source_relative_scope: Path) -> tuple[Path, Path]:
    markdown = project_dir / rag_name / "markdown" / scope / source_relative_scope
    metadata = project_dir / rag_name / "metadata" / scope / source_relative_scope
    return markdown.with_suffix(markdown.suffix + ".md"), metadata.with_suffix(metadata.suffix + ".json")


def _remove_entry_outputs(project_dir: Path, rag_dir: Path, entry: dict[str, Any]) -> None:
    for field in ("markdown_path", "metadata_path"):
        value = entry.get(field)
        if not value:
            continue
        target = (project_dir / value).resolve()
        try:
            target.relative_to(rag_dir.resolve())
        except ValueError:
            continue
        target.unlink(missing_ok=True)
    for directory_field, allowed_root in (
        ("assets_path", rag_dir / "assets"),
        ("mineru_metadata_path", rag_dir / "metadata"),
    ):
        value = entry.get(directory_field)
        if not value:
            continue
        target = (project_dir / value).resolve()
        try:
            target.relative_to(allowed_root.resolve())
        except ValueError:
            continue
        if target.is_dir():
            shutil.rmtree(target)


def _approval_key(source_key: str, source_hash: str, parser: str, config_fingerprint: str) -> str:
    return _fingerprint(
        {
            "source": source_key,
            "hash": source_hash,
            "parser": parser,
            "version": CONVERTER_VERSION,
            "config": config_fingerprint,
        }
    )


def _ready_entry_is_current(
    entry: dict[str, Any] | None,
    source_hash: str,
    config_fingerprint: str,
) -> bool:
    if not entry or entry.get("status") != "ready":
        return False
    if entry.get("sha256") != source_hash or entry.get("converter_version") != CONVERTER_VERSION:
        return False
    return entry.get("config_fingerprint") == config_fingerprint or entry.get("parser") in STABLE_NATIVE_PARSERS


def prepare_scope(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    scope: str,
    *,
    approve_native_pdf: bool = False,
    approve_quality: bool = False,
    approve_mineru_low_memory: bool = False,
    max_files: int | None = None,
    progress: EventCallback | None = None,
) -> dict[str, Any]:
    emit = progress or (lambda *_args, **_kwargs: None)
    paths = config["paths"]
    rag_dir = project_dir / paths["rag"]
    manifest_path = rag_dir / "manifest.json"
    approvals_path = rag_dir / "approvals.json"
    manifest = _read_json(
        manifest_path,
        {"schema_version": MANIFEST_SCHEMA, "runtime_version": RUNTIME_VERSION, "files": {}},
    )
    approvals = _read_json(approvals_path, {"fallback": {}, "quality": {}})
    entries: dict[str, dict[str, Any]] = manifest.setdefault("files", {})
    source_dir = project_dir / paths[scope]
    source_dir.mkdir(parents=True, exist_ok=True)
    mineru_api = MinerUApiAdapter(root, config["conversion"], progress=emit)
    api_fingerprint = {
        key: value
        for key, value in mineru_api.settings.items()
        if not key.startswith("_") and key not in {"token", "api_token"}
    }
    config_fingerprint = _fingerprint({"conversion": config["conversion"], "mineru_api": api_fingerprint})
    configured_mineru_command = str(config["conversion"]["mineru_command"])
    mineru_command = Path(configured_mineru_command)
    if not mineru_command.is_absolute():
        mineru_command = root / mineru_command
    mineru = MinerUAdapter(
        str(mineru_command),
        config["conversion"].get("mineru_expected_version"),
        display_command=configured_mineru_command,
        config_path=(root / config["conversion"]["mineru_config"]).resolve(),
        display_config_path=str(config["conversion"]["mineru_config"]),
        model_source=str(config["conversion"].get("mineru_model_source", "local")),
        device_mode=str(config["conversion"].get("mineru_device_mode", "cpu")),
        backend=str(config["conversion"].get("mineru_backend", "pipeline")),
        method=str(config["conversion"].get("mineru_method", "auto")),
        language=str(config["conversion"].get("mineru_language", "ch")),
        base_dir=root,
        formula_enable=bool(config["conversion"].get("mineru_formula_enable", True)),
        table_enable=bool(config["conversion"].get("mineru_table_enable", True)),
    )
    max_bytes = int(config["conversion"]["max_source_mb"] * 1024 * 1024)
    pdf_probe_python = Path(str(config["conversion"].get("pdf_probe_python", "")))
    if not pdf_probe_python.is_absolute():
        pdf_probe_python = root / pdf_probe_python
    summary: dict[str, Any] = {
        "scope": scope,
        "converted": [],
        "unchanged": [],
        "deleted": [],
        "approval_required": [],
        "quality_warning": [],
        "failed": [],
        "ignored": [],
        "shared_cache": preflight_gc(root, config),
        "reused_shared_cache": [],
    }

    candidates = [
        path
        for path in sorted(source_dir.rglob("*"))
        if path.is_file() and not path.name.endswith(".meta.yaml") and path.suffix.lower() in SUPPORTED_EXTENSIONS
    ]
    if max_files is not None:
        candidates = candidates[: max(0, max_files)]
    emit("scope_scan_started", scope=scope, total=len(candidates))
    preflight: dict[Path, dict[str, Any]] = {}
    api_sources: list[tuple[Path, str, str]] = []
    strategy = str(mineru_api.settings.get("strategy", "hybrid")).lower()
    if mineru_api.ready and strategy in {"api", "api-only", "api-preferred", "hybrid"}:
        for source in candidates:
            source_scope_relative = source.relative_to(source_dir)
            source_key = f"{scope}/{source_scope_relative.as_posix()}"
            source_hash = sha256_file(source)
            detail: dict[str, Any] = {"sha256": source_hash}
            preflight[source] = detail
            if source.stat().st_size > max_bytes:
                continue
            existing = entries.get(source_key)
            unchanged = _ready_entry_is_current(existing, source_hash, config_fingerprint)
            if unchanged or source.suffix.lower() in NATIVE_EXTENSIONS:
                continue
            use_api = source.suffix.lower() != ".pdf"
            if source.suffix.lower() == ".pdf":
                has_text, text_layer = pdf_has_text_layer(
                    source,
                    minimum_chars=int(config["conversion"].get("pdf_text_layer_min_chars", 80)),
                    minimum_ratio=float(config["conversion"].get("pdf_text_layer_min_ratio", 0.6)),
                    probe_python=pdf_probe_python,
                )
                detail["has_text_layer"] = has_text
                detail["text_layer"] = text_layer
                use_api = not has_text
            api_key = cache_key(source_hash, "mineru-api", config_fingerprint, CONVERTER_VERSION)
            if use_api and lookup(root, config, api_key) is None:
                api_sources.append((source, source_hash, source_key))
        if api_sources:
            try:
                summary["api_submission"] = mineru_api.submit_many(api_sources)
            except Exception as exc:
                summary["api_submission"] = {"status": "failed", "reason": str(exc), "total": len(api_sources)}
                emit("api_submission_failed", reason=str(exc), total=len(api_sources))
    seen: set[str] = set()
    reusable: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in entries.values():
        if entry.get("status") == "ready":
            reusable[(entry.get("sha256", ""), entry.get("parser", ""))] = entry

    for candidate_index, source in enumerate(candidates, start=1):
        source_scope_relative = source.relative_to(source_dir)
        source_key = f"{scope}/{source_scope_relative.as_posix()}"
        emit("file_started", scope=scope, path=source_key, current=candidate_index, total=len(candidates))
        seen.add(source_key)
        source_relative_root = relative_to_root(source, root)
        source_hash = str(preflight.get(source, {}).get("sha256") or sha256_file(source))
        extension = source.suffix.lower()
        markdown_path, metadata_path = _derived_paths(project_dir, paths["rag"], scope, source_scope_relative)
        markdown_relative_project = markdown_path.relative_to(project_dir).as_posix()
        metadata_relative_project = metadata_path.relative_to(project_dir).as_posix()
        assets_path = rag_dir / "assets" / scope / source_scope_relative
        mineru_metadata_path = metadata_path.with_suffix(metadata_path.suffix + ".mineru")
        existing = entries.get(source_key)
        if (
            _ready_entry_is_current(existing, source_hash, config_fingerprint)
            and markdown_path.exists()
            and metadata_path.exists()
        ):
            existing_cache_key = existing.get("cache_key") or cache_key(
                source_hash,
                str(existing.get("parser", "native")),
                config_fingerprint,
                CONVERTER_VERSION,
            )
            if lookup(root, config, existing_cache_key) is None:
                publish(
                    root,
                    config,
                    existing_cache_key,
                    source_ref=source_relative_root,
                    source_hash=source_hash,
                    parser=str(existing.get("parser", "native")),
                    markdown_path=markdown_path,
                    metadata_path=metadata_path,
                    assets_path=assets_path,
                    mineru_metadata_path=mineru_metadata_path,
                )
            else:
                bind_reference(
                    root,
                    config,
                    source_ref=source_relative_root,
                    source_hash=source_hash,
                    key=existing_cache_key,
                )
            existing["cache_key"] = existing_cache_key
            summary["unchanged"].append(source_key)
            emit("file_unchanged", scope=scope, path=source_key)
            continue

        if existing:
            if existing.get("source_path"):
                release_reference(root, config, str(existing["source_path"]))
            _remove_entry_outputs(project_dir, rag_dir, existing)

        if source.stat().st_size > max_bytes:
            entries[source_key] = {
                "source_path": source_relative_root,
                "sha256": source_hash,
                "size": source.stat().st_size,
                "status": "failed",
                "reason": f"Source exceeds configured limit of {config['conversion']['max_source_mb']} MB",
                "config_fingerprint": config_fingerprint,
            }
            summary["failed"].append({"path": source_key, "reason": entries[source_key]["reason"]})
            emit("file_failed", scope=scope, path=source_key, reason=entries[source_key]["reason"])
            continue

        parser = "native"
        parser_reason = "native document format"
        allow_pdf_fallback = False
        mineru_cache_key = cache_key(source_hash, "mineru", config_fingerprint, CONVERTER_VERSION)
        mineru_cached = lookup(root, config, mineru_cache_key) is not None
        if extension in NATIVE_EXTENSIONS:
            parser = "native"
        elif extension == ".pdf":
            if "has_text_layer" in preflight.get(source, {}):
                has_text = bool(preflight[source]["has_text_layer"])
                text_layer = preflight[source]["text_layer"]
            else:
                has_text, text_layer = pdf_has_text_layer(
                    source,
                    minimum_chars=int(config["conversion"].get("pdf_text_layer_min_chars", 80)),
                    minimum_ratio=float(config["conversion"].get("pdf_text_layer_min_ratio", 0.6)),
                    probe_python=pdf_probe_python,
                )
            emit("pdf_text_layer_sampled", path=source_key, **text_layer)
            if has_text:
                parser = "native-pdf-text"
                parser_reason = "PDF text-layer sampling passed"
                allow_pdf_fallback = True
            elif mineru_api.ready and strategy in {"api", "api-only", "api-preferred", "hybrid"}:
                parser = "mineru-api"
                parser_reason = "scanned/sparse PDF; MinerU API is configured"
            elif mineru.ready or mineru_cached:
                parser = "mineru"
                parser_reason = "scanned/sparse PDF; local MinerU selected"
            else:
                parser = "native-pdf-fallback"
        elif extension in MINERU_EXTENSIONS and mineru_api.ready and strategy in {"api", "api-only", "api-preferred", "hybrid"}:
            parser = "mineru-api"
            parser_reason = "MinerU API is configured for this format"
        elif extension in MINERU_EXTENSIONS and (mineru.ready or mineru_cached):
            parser = "mineru"
            parser_reason = "local MinerU selected"
        else:
            entries[source_key] = {
                "source_path": source_relative_root,
                "sha256": source_hash,
                "size": source.stat().st_size,
                "status": "approval_required",
                "reason": f"{mineru_api.unavailable_reason()}; {mineru.unavailable_reason()}; no native fallback is implemented for this format",
                "config_fingerprint": config_fingerprint,
            }
            summary["approval_required"].append({"path": source_key, "reason": entries[source_key]["reason"]})
            continue

        if parser == "mineru":
            low_memory_mode = not mineru.formula_enable or not mineru.table_enable
            if low_memory_mode and not approve_mineru_low_memory:
                disabled = []
                if not mineru.formula_enable:
                    disabled.append("formula")
                if not mineru.table_enable:
                    disabled.append("table")
                reason = (
                    "MinerU low-memory mode disables "
                    + " and ".join(disabled)
                    + " recognition; pass --approve-mineru-low-memory to confirm this quality tradeoff"
                )
                entries[source_key] = {
                    "source_path": source_relative_root,
                    "sha256": source_hash,
                    "size": source.stat().st_size,
                    "status": "approval_required",
                    "reason": reason,
                    "requested_parser": "mineru",
                    "config_fingerprint": config_fingerprint,
                }
                summary["approval_required"].append({"path": source_key, "reason": reason})
                continue
        if parser == "native-pdf-fallback":
            approval_key = _approval_key(source_key, source_hash, parser, config_fingerprint)
            approved = approval_key in approvals["fallback"]
            if approve_native_pdf:
                approvals["fallback"][approval_key] = {
                    "source": source_key,
                    "sha256": source_hash,
                    "parser": parser,
                    "converter_version": CONVERTER_VERSION,
                    "config_fingerprint": config_fingerprint,
                    "approved_at": datetime.now(timezone.utc).isoformat(),
                }
                approved = True
            if not approved:
                entries[source_key] = {
                    "source_path": source_relative_root,
                    "sha256": source_hash,
                    "size": source.stat().st_size,
                    "status": "approval_required",
                    "reason": f"{mineru_api.unavailable_reason()}; {mineru.unavailable_reason()}; native PDF extraction may lose layout, tables, formulas, and OCR text",
                    "requested_fallback": parser,
                    "config_fingerprint": config_fingerprint,
                }
                summary["approval_required"].append({"path": source_key, "reason": entries[source_key]["reason"]})
                continue
            allow_pdf_fallback = True

        emit("parser_selected", scope=scope, path=source_key, parser=parser, reason=parser_reason)

        try:
            shared_key = cache_key(source_hash, parser, config_fingerprint, CONVERTER_VERSION)
            reused_shared = materialize(
                root,
                config,
                shared_key,
                markdown_path,
                metadata_path,
                assets_path,
                mineru_metadata_path,
            )
            reuse = None if reused_shared else reusable.get((source_hash, parser))
            if reused_shared:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                metadata["source_path"] = source_relative_root
                metadata_path.write_text(
                    json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                quality = metadata.get("quality", "ok")
                warnings = metadata.get("warnings", [])
                parser_name = metadata.get("parser", parser)
                summary["reused_shared_cache"].append(source_key)
            if reuse:
                old_markdown = project_dir / reuse["markdown_path"]
                old_metadata = project_dir / reuse["metadata_path"]
                same_targets = (
                    old_markdown.resolve() == markdown_path.resolve()
                    or old_metadata.resolve() == metadata_path.resolve()
                )
                if not same_targets and old_markdown.exists() and old_metadata.exists():
                    markdown_path.parent.mkdir(parents=True, exist_ok=True)
                    metadata_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(old_markdown, markdown_path)
                    metadata = json.loads(old_metadata.read_text(encoding="utf-8"))
                    metadata["source_path"] = source_relative_root
                    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    quality = metadata.get("quality", "ok")
                    warnings = metadata.get("warnings", [])
                    parser_name = metadata.get("parser", parser)
                else:
                    reuse = None
            if not reuse and not reused_shared:
                if parser == "mineru":
                    document = mineru.convert(source, source_hash, assets_path, mineru_metadata_path)
                elif parser == "mineru-api":
                    document = mineru_api.convert(
                        source,
                        source_hash,
                        assets_path,
                        mineru_metadata_path,
                        source_ref=source_key,
                    )
                else:
                    document = convert_native(
                        source,
                        source_hash,
                        allow_pdf_fallback=allow_pdf_fallback,
                        pdf_probe_python=pdf_probe_python,
                    )
                write_converted(document, markdown_path, metadata_path, source_relative_root)
                quality = document.quality
                warnings = document.warnings
                parser_name = document.parser

            quality_key = _approval_key(source_key, source_hash, f"quality:{parser_name}", config_fingerprint)
            quality_approved = quality_key in approvals["quality"]
            if quality == "warning" and approve_quality:
                approvals["quality"][quality_key] = {
                    "source": source_key,
                    "sha256": source_hash,
                    "parser": parser_name,
                    "warnings": warnings,
                    "approved_at": datetime.now(timezone.utc).isoformat(),
                }
                quality_approved = True
            status = "ready" if quality == "ok" or quality_approved else "quality_warning"
            entries[source_key] = {
                "source_path": source_relative_root,
                "sha256": source_hash,
                "size": source.stat().st_size,
                "mtime_ns": source.stat().st_mtime_ns,
                "extension": extension,
                "parser": parser,
                "parser_name": parser_name,
                "converter_version": CONVERTER_VERSION,
                "config_fingerprint": config_fingerprint,
                "cache_key": shared_key,
                "quality": quality,
                "warnings": warnings,
                "status": status,
                "markdown_path": markdown_relative_project,
                "metadata_path": metadata_relative_project,
                "assets_path": assets_path.relative_to(project_dir).as_posix() if parser in {"mineru", "mineru-api"} else None,
                "mineru_metadata_path": (
                    mineru_metadata_path.relative_to(project_dir).as_posix() if parser in {"mineru", "mineru-api"} else None
                ),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            reusable[(source_hash, parser)] = entries[source_key]
            publish(
                root,
                config,
                shared_key,
                source_ref=source_relative_root,
                source_hash=source_hash,
                parser=parser,
                markdown_path=markdown_path,
                metadata_path=metadata_path,
                assets_path=assets_path,
                mineru_metadata_path=mineru_metadata_path,
            )
            if status == "ready":
                summary["converted"].append(source_key)
                emit(
                    "file_converted",
                    scope=scope,
                    path=source_key,
                    parser=parser_name,
                    block_count=len(metadata.get("blocks", [])) if reused_shared else len(document.blocks) if not reuse else len(metadata.get("blocks", [])),
                )
            else:
                summary["quality_warning"].append({"path": source_key, "warnings": warnings})
        except Exception as exc:
            entries[source_key] = {
                "source_path": source_relative_root,
                "sha256": source_hash,
                "size": source.stat().st_size,
                "status": "failed",
                "reason": str(exc),
                "config_fingerprint": config_fingerprint,
            }
            summary["failed"].append({"path": source_key, "reason": str(exc)})
            emit("file_failed", scope=scope, path=source_key, reason=str(exc))

    if max_files is None:
        for source_key in list(entries):
            if source_key.startswith(f"{scope}/") and source_key not in seen:
                source_ref = entries[source_key].get("source_path")
                if source_ref:
                    release_reference(root, config, str(source_ref))
                _remove_entry_outputs(project_dir, rag_dir, entries[source_key])
                del entries[source_key]
                summary["deleted"].append(source_key)
                emit("file_deleted", scope=scope, path=source_key)

    manifest["runtime_version"] = RUNTIME_VERSION
    manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
    manifest["config_fingerprint"] = config_fingerprint
    _write_json(manifest_path, manifest)
    _write_json(approvals_path, approvals)
    summary["manifest_path"] = relative_to_root(manifest_path, root)
    summary["source_count"] = len(candidates)
    return summary


def manifest_status(project_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    manifest_path = project_dir / config["paths"]["rag"] / "manifest.json"
    manifest = _read_json(manifest_path, {"files": {}})
    counts: dict[str, int] = {}
    by_scope = {"zhishi": {}, "geng": {}}
    for key, entry in manifest.get("files", {}).items():
        status = entry.get("status", "unknown")
        counts[status] = counts.get(status, 0) + 1
        scope = key.split("/", 1)[0]
        if scope in by_scope:
            by_scope[scope][status] = by_scope[scope].get(status, 0) + 1
    return {"manifest": str(manifest_path), "counts": counts, "scopes": by_scope}


def synchronize_deletions(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    scope: str,
    *,
    progress: EventCallback | None = None,
) -> list[str]:
    """Remove derived artifacts immediately without parsing new/changed files."""
    emit = progress or (lambda *_args, **_kwargs: None)
    rag_dir = project_dir / config["paths"]["rag"]
    manifest_path = rag_dir / "manifest.json"
    manifest = _read_json(manifest_path, {"schema_version": MANIFEST_SCHEMA, "files": {}})
    entries: dict[str, dict[str, Any]] = manifest.setdefault("files", {})
    removed: list[str] = []
    for source_key in list(entries):
        if not source_key.startswith(f"{scope}/"):
            continue
        source_ref = entries[source_key].get("source_path")
        source = root / str(source_ref) if source_ref else project_dir / source_key
        if source.exists():
            continue
        if source_ref:
            release_reference(root, config, str(source_ref))
        _remove_entry_outputs(project_dir, rag_dir, entries[source_key])
        del entries[source_key]
        removed.append(source_key)
        emit("file_deleted", scope=scope, path=source_key)
    if removed:
        manifest["runtime_version"] = RUNTIME_VERSION
        manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
        _write_json(manifest_path, manifest)
        preflight_gc(root, config)
    return removed

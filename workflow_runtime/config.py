from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
from typing import Any


RUNTIME_VERSION = "0.5.0"
ROOT_MARKER = ".videoword-root"
PROJECT_SCHEMA_VERSION = 2

DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": PROJECT_SCHEMA_VERSION,
    "paths": {
        "input": "input",
        "zhishi": "zhishi",
        "geng": "geng",
        "prompts": "propmt",
        "output": "output",
        "logs": "logs",
        "corrections": "corrections",
        "rag": ".rag",
    },
    "conversion": {
        "shared_cache": ".runtime/document-cache",
        "mineru_settings": "mineru/config.json",
        "mineru_command": ".runtime/mineru-env/Scripts/mineru.exe",
        "mineru_expected_version": "3.4.4",
        "mineru_config": ".runtime/mineru.json",
        "mineru_model_source": "local",
        "mineru_device_mode": "cpu",
        "mineru_backend": "pipeline",
        "mineru_method": "auto",
        "mineru_language": "ch",
        "mineru_formula_enable": True,
        "mineru_table_enable": True,
        "pdf_text_layer_min_chars": 80,
        "pdf_text_layer_min_ratio": 0.6,
        "pdf_probe_python": ".runtime/mineru-env/Scripts/python.exe",
        "max_source_mb": 512,
        "native": [".md", ".markdown", ".txt", ".csv", ".xlsx", ".docx"],
        "mineru_preferred": [".pdf", ".pptx", ".png", ".jpg", ".jpeg", ".tif", ".tiff"],
    },
    "rag": {
        "top_k": 8,
        "rrf_k": 60,
        "runtime_python": ".runtime/rag-env/Scripts/python.exe",
        "model_registry": ".runtime/models/rag-model-manifest.json",
        "model_source": "modelscope",
        "embedding_model_id": "BAAI/bge-m3",
        "reranker_model_id": "BAAI/bge-reranker-v2-m3",
        "embedding_model": ".runtime/models/BAAI/bge-m3",
        "reranker_model": ".runtime/models/BAAI/bge-reranker-v2-m3",
        "zhishi": {"target_chars": 900, "overlap_chars": 120, "max_chars": 1400},
        "geng": {"target_chars": 700, "overlap_chars": 0, "max_chars": 1800},
    },
    "retention": {"logs": 20},
    "generation": {
        "unsupported_claims": "ask_at_article_start",
        "freeform_default_type": "叙事",
    },
}


class WorkspaceError(RuntimeError):
    pass


def discover_root(start: Path | None = None, explicit: Path | None = None) -> Path:
    if explicit is not None:
        candidate = explicit.expanduser().resolve()
        if not (candidate / ROOT_MARKER).is_file():
            raise WorkspaceError(f"Workspace marker not found: {candidate / ROOT_MARKER}")
        return candidate

    current = (start or Path.cwd()).expanduser().resolve()
    for candidate in (current, *current.parents):
        if (candidate / ROOT_MARKER).is_file():
            return candidate

    env_value = os.environ.get("VIDEOWORD_ROOT")
    if env_value:
        candidate = Path(env_value).expanduser().resolve()
        if (candidate / ROOT_MARKER).is_file():
            return candidate
        raise WorkspaceError(f"VIDEOWORD_ROOT has no {ROOT_MARKER}: {candidate}")
    raise WorkspaceError(
        f"Cannot find {ROOT_MARKER}. Run from the videoword workspace or set VIDEOWORD_ROOT."
    )


def resolve_project(root: Path, project: str | Path) -> Path:
    value = Path(project)
    if value.is_absolute():
        candidate = value.resolve()
    elif value.parts and value.parts[0].lower() == "word":
        candidate = (root / value).resolve()
    else:
        candidate = (root / "word" / value).resolve()
    word_root = (root / "word").resolve()
    try:
        candidate.relative_to(word_root)
    except ValueError as exc:
        raise WorkspaceError(f"Project must be below {word_root}: {candidate}") from exc
    return candidate


def relative_to_root(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _merge(base: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(base)
    for key, value in update.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config(project_dir: Path) -> dict[str, Any]:
    path = project_dir / "config.yaml"
    if not path.exists():
        return deepcopy(DEFAULT_CONFIG)
    raw = path.read_text(encoding="utf-8-sig")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        try:
            import yaml
        except ImportError as exc:
            raise WorkspaceError("PyYAML is required to read non-JSON config.yaml") from exc
        payload = yaml.safe_load(raw) or {}
    if not isinstance(payload, dict):
        raise WorkspaceError(f"Project config must be a mapping: {path}")
    return _merge(DEFAULT_CONFIG, payload)


def save_config(project_dir: Path, config: dict[str, Any]) -> Path:
    path = project_dir / "config.yaml"
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def initialize_project(project_dir: Path) -> list[Path]:
    project_dir.mkdir(parents=True, exist_ok=True)
    config = load_config(project_dir)
    created: list[Path] = []
    for key in ("input", "zhishi", "geng", "prompts", "output", "logs", "corrections", "rag"):
        path = project_dir / config["paths"][key]
        path.mkdir(parents=True, exist_ok=True)
        created.append(path)
    for scope in ("zhishi", "geng"):
        (project_dir / config["paths"]["corrections"] / scope).mkdir(parents=True, exist_ok=True)
        (project_dir / config["paths"]["rag"] / "markdown" / scope).mkdir(parents=True, exist_ok=True)
        (project_dir / config["paths"]["rag"] / "metadata" / scope).mkdir(parents=True, exist_ok=True)
        (project_dir / config["paths"]["rag"] / "assets" / scope).mkdir(parents=True, exist_ok=True)
        (project_dir / config["paths"]["rag"] / "index").mkdir(parents=True, exist_ok=True)
    (project_dir / ".locks" / "runs").mkdir(parents=True, exist_ok=True)
    (project_dir / ".workflow-state" / "audit").mkdir(parents=True, exist_ok=True)
    if not (project_dir / "config.yaml").exists():
        save_config(project_dir, config)
    return created

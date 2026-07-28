from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .documents import sha256_file


INPUT_EXTENSIONS = {".docx", ".md", ".txt"}
REGISTRY_NAME = ".input-projects.json"


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return default


def validate_input_project_name(value: str) -> str:
    name = value.strip()
    if not name or name in {".", ".."} or Path(name).name != name or any(char in name for char in "\\/"):
        raise ValueError(f"Invalid input project name: {value!r}")
    return name


def input_project_paths(project_dir: Path, config: dict[str, Any], input_project: str) -> dict[str, Path]:
    name = validate_input_project_name(input_project)
    return {
        "input": project_dir / config["paths"]["input"] / name,
        "output": project_dir / config["paths"]["output"] / name,
        "logs": project_dir / config["paths"]["logs"] / name,
        "state": project_dir / ".workflow-state" / f"{name}.json",
        "lock": project_dir / ".locks" / "runs" / f"{name}.lock",
    }


def _supported_files(directory: Path) -> list[Path]:
    return sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in INPUT_EXTENSIONS
    )


def organize_root_inputs(project_dir: Path, config: dict[str, Any]) -> dict[str, list[Any]]:
    input_dir = project_dir / config["paths"]["input"]
    input_dir.mkdir(parents=True, exist_ok=True)
    moved: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []
    for source in _supported_files(input_dir):
        target_dir = input_dir / source.stem
        target = target_dir / source.name
        if target_dir.exists():
            conflicts.append(
                {
                    "path": str(source),
                    "input_project": source.stem,
                    "reason": "A same-name input project directory already exists",
                }
            )
            continue
        target_dir.mkdir(parents=False, exist_ok=False)
        source.replace(target)
        moved.append({"from": str(source), "to": str(target), "input_project": source.stem})
    return {"moved": moved, "conflicts": conflicts}


def inspect_input_projects(project_dir: Path, config: dict[str, Any]) -> list[dict[str, Any]]:
    input_dir = project_dir / config["paths"]["input"]
    input_dir.mkdir(parents=True, exist_ok=True)
    projects: list[dict[str, Any]] = []
    for directory in sorted((path for path in input_dir.iterdir() if path.is_dir()), key=lambda path: path.name):
        files = _supported_files(directory)
        nested = [
            path
            for path in directory.rglob("*")
            if path.is_file() and path.parent != directory and path.suffix.lower() in INPUT_EXTENSIONS
        ]
        if nested:
            projects.append(
                {
                    "name": directory.name,
                    "status": "invalid",
                    "reason": "Nested input files are not supported",
                    "files": [str(path) for path in files + nested],
                }
            )
            continue
        if len(files) != 1:
            projects.append(
                {
                    "name": directory.name,
                    "status": "invalid",
                    "reason": f"Expected exactly one DOCX, MD, or TXT input; found {len(files)}",
                    "files": [str(path) for path in files],
                }
            )
            continue
        source = files[0]
        projects.append(
            {
                "name": directory.name,
                "status": "ready",
                "source": str(source),
                "source_name": source.name,
                "sha256": sha256_file(source),
                "size": source.stat().st_size,
            }
        )
    return projects


def _remove_path(path: Path) -> bool:
    if path.is_dir():
        shutil.rmtree(path)
        return True
    if path.exists():
        path.unlink()
        return True
    return False


def _move_associated_paths(
    project_dir: Path,
    config: dict[str, Any],
    old_name: str,
    new_name: str,
) -> list[dict[str, str]]:
    old_paths = input_project_paths(project_dir, config, old_name)
    new_paths = input_project_paths(project_dir, config, new_name)
    collisions = [
        str(new_paths[key])
        for key in ("output", "logs", "state", "lock")
        if old_paths[key].exists() and new_paths[key].exists()
    ]
    if collisions:
        raise ValueError(
            "Cannot synchronize input-project rename because targets already exist: "
            + ", ".join(collisions)
        )
    moved: list[dict[str, str]] = []
    for key in ("output", "logs", "state", "lock"):
        source = old_paths[key]
        target = new_paths[key]
        if not source.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        source.replace(target)
        moved.append({"kind": key, "from": str(source), "to": str(target)})
    return moved


def _delete_associated_paths(
    project_dir: Path,
    config: dict[str, Any],
    input_project: str,
) -> list[str]:
    paths = input_project_paths(project_dir, config, input_project)
    deleted: list[str] = []
    for key in ("output", "logs", "state", "lock"):
        if _remove_path(paths[key]):
            deleted.append(str(paths[key]))
    return deleted


def sync_input_projects(project_dir: Path, config: dict[str, Any]) -> dict[str, Any]:
    organization = organize_root_inputs(project_dir, config)
    inspected = inspect_input_projects(project_dir, config)
    ready = {item["name"]: item for item in inspected if item["status"] == "ready"}
    present_names = {item["name"] for item in inspected}
    registry_path = project_dir / REGISTRY_NAME
    previous_payload = _read_json(registry_path, {"projects": {}})
    previous = previous_payload.get("projects", {}) if isinstance(previous_payload, dict) else {}
    summary: dict[str, Any] = {
        "organized": organization["moved"],
        "organization_conflicts": organization["conflicts"],
        "renamed": [],
        "deleted": [],
        "projects": inspected,
        "registry": str(registry_path),
    }
    if organization["conflicts"]:
        summary["status"] = "conflict"
        summary["reason"] = "Root input files could not be organized; no registry or deletion changes were applied"
        return summary

    missing = {name: item for name, item in previous.items() if name not in present_names}
    added = {name: item for name, item in ready.items() if name not in previous}
    consumed_added: set[str] = set()
    consumed_missing: set[str] = set()

    for old_name, old_entry in missing.items():
        matches = [
            name
            for name, item in added.items()
            if name not in consumed_added and item.get("sha256") == old_entry.get("sha256")
        ]
        if len(matches) == 1:
            new_name = matches[0]
            moved = _move_associated_paths(project_dir, config, old_name, new_name)
            summary["renamed"].append({"from": old_name, "to": new_name, "moved": moved})
            consumed_added.add(new_name)
            consumed_missing.add(old_name)
        elif len(matches) > 1:
            summary.setdefault("rename_conflicts", []).append(
                {
                    "from": old_name,
                    "candidates": matches,
                    "reason": "Multiple new input projects have the same source hash",
                }
            )

    if summary.get("rename_conflicts"):
        summary["status"] = "conflict"
        summary["reason"] = "Input-project rename is ambiguous; no registry or deletion changes were applied"
        return summary

    for old_name in sorted(set(missing) - consumed_missing):
        deleted_paths = _delete_associated_paths(project_dir, config, old_name)
        summary["deleted"].append({"input_project": old_name, "paths": deleted_paths})

    registry_projects = {
        name: {
            "source_name": item["source_name"],
            "sha256": item["sha256"],
            "size": item["size"],
        }
        for name, item in ready.items()
    }
    for name in present_names - set(ready):
        if name in previous:
            registry_projects[name] = previous[name]
    _write_json(
        registry_path,
        {
            "schema_version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "projects": registry_projects,
        },
    )
    summary["status"] = "ok"
    return summary


def resolve_input_source(
    project_dir: Path,
    config: dict[str, Any],
    input_project: str,
) -> Path:
    name = validate_input_project_name(input_project)
    projects = {item["name"]: item for item in inspect_input_projects(project_dir, config)}
    item = projects.get(name)
    if item is None:
        raise FileNotFoundError(f"Input project does not exist: {name}")
    if item["status"] != "ready":
        raise ValueError(f"Input project {name} is invalid: {item['reason']}")
    return Path(item["source"])

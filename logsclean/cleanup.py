from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LEVELS = {"A": 1, "B": 2, "C": 3}
FINAL_SUFFIXES = (
    "_clean.md", "_clean.txt", "_cited.md", "_citations.json",
    "_validation.md", "_clean.docx", "_cited.docx",
)


class Blocked(RuntimeError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise Blocked(f"JSON is missing or damaged: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise Blocked(f"JSON root must be an object: {path}")
    return value


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def valid_name(value: str, label: str) -> str:
    name = value.strip()
    if not name or name in {".", ".."} or Path(name).name != name or any(c in name for c in "\\/"):
        raise Blocked(f"Invalid {label}: {value!r}")
    return name


def parse_target(value: str) -> tuple[str, str | None, str]:
    parts = [part.strip() for part in value.replace("\\", "/").split("/")]
    if len(parts) == 2:
        project, level = parts
        article = None
    elif len(parts) == 3:
        project, article, level = parts
        article = valid_name(article, "article")
    else:
        raise Blocked("Target must be <project>/<level> or <project>/<article>/<level>")
    project = valid_name(project, "project")
    level = level.upper()
    if level not in LEVELS:
        raise Blocked("Cleanup level must be A, B, or C")
    return project, article, level


def file_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file()) if path.exists() else 0


def registered_articles(project_dir: Path) -> list[str]:
    registry = read_json(project_dir / ".input-projects.json")
    projects = registry.get("projects")
    if not isinstance(projects, dict) or not projects:
        raise Blocked(f"Input-project registry is empty or invalid: {project_dir / '.input-projects.json'}")
    return sorted(valid_name(str(name), "registered article") for name in projects)


def ensure_unlocked(project_dir: Path) -> None:
    lock_root = project_dir / ".locks"
    locks = [path for path in lock_root.rglob("*.lock") if path.is_file()] if lock_root.exists() else []
    if locks:
        raise Blocked("Project locks require manual process verification: " + ", ".join(map(str, locks)))


def final_files(final_dir: Path) -> list[Path]:
    if not final_dir.is_dir():
        raise Blocked(f"Final directory is missing: {final_dir}")
    files = sorted(path for path in final_dir.iterdir() if path.is_file())
    matched: list[Path] = []
    for suffix in FINAL_SUFFIXES:
        candidates = [path for path in files if path.name.endswith(suffix)]
        if len(candidates) != 1:
            raise Blocked(f"Expected exactly one {suffix} in {final_dir}; found {len(candidates)}")
        matched.append(candidates[0])
    bases = {path.name[:-len(suffix)] for path, suffix in zip(matched, FINAL_SUFFIXES)}
    if len(bases) != 1:
        raise Blocked(f"Final files do not share one title basename: {final_dir}")
    extras = set(files) - set(matched)
    if extras:
        raise Blocked(f"Unrecognized files in {final_dir}: {', '.join(path.name for path in extras)}")
    return matched


def validate_article(project_dir: Path, article: str, require_workflow_state: bool = True) -> dict[str, Any]:
    output_root = project_dir / "output" / article
    latest_path = output_root / "latest.json"
    latest = read_json(latest_path)
    latest_run = str(latest.get("run_id", ""))
    if not latest_run:
        raise Blocked(f"Latest run ID is missing: {latest_path}")
    run_dirs = sorted(path for path in output_root.iterdir() if path.is_dir()) if output_root.exists() else []
    if not run_dirs:
        raise Blocked(f"No run directories exist for article {article}")
    runs: list[dict[str, Any]] = []
    for run_dir in run_dirs:
        files = final_files(run_dir / "fin")
        runs.append({"run_id": run_dir.name, "run_dir": run_dir, "files": files})
    if latest_run not in {item["run_id"] for item in runs}:
        raise Blocked(f"latest.json points to a missing run: {article}/{latest_run}")
    expected = {(project_dir.parent.parent / value).resolve() for value in latest.get("outputs", [])}
    actual = set(next(item["files"] for item in runs if item["run_id"] == latest_run))
    if expected != actual:
        raise Blocked(f"latest.json outputs do not match the seven final files for {article}/{latest_run}")
    state_path = project_dir / ".workflow-state" / f"{article}.json"
    if require_workflow_state:
        state = read_json(state_path)
        if state.get("status") != "completed" or state.get("pending_candidate") is not None:
            raise Blocked(f"Article is not completed or has a pending candidate: {article}")
        if str(state.get("run_id")) != latest_run:
            raise Blocked(f"Workflow state and latest.json disagree for article {article}")
    elif state_path.exists():
        raise Blocked(f"Cleanup state says B/C but workflow state still exists: {state_path}")
    return {"article": article, "latest": latest, "state_path": state_path, "runs": runs}


def load_cleanup_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": 1, "project_level": None, "articles": {}}
    state = read_json(path)
    if state.get("schema_version") != 1 or not isinstance(state.get("articles", {}), dict):
        raise Blocked(f"Cleanup state is invalid: {path}")
    return state


def effective_level(state: dict[str, Any], article: str | None) -> str | None:
    levels = [state.get("project_level")]
    if article:
        levels.append(state.get("articles", {}).get(article))
    valid = [value for value in levels if value in LEVELS]
    return max(valid, key=lambda value: LEVELS[value]) if valid else None


def log_targets(project_dir: Path, article: str | None) -> list[Path]:
    logs = project_dir / "logs"
    if article:
        target = logs / article
        return [target] if target.exists() else []
    return list(logs.iterdir()) if logs.exists() else []


def intermediate_targets(info: dict[str, Any]) -> list[Path]:
    targets: list[Path] = []
    for run in info["runs"]:
        targets.extend(path for path in run["run_dir"].iterdir() if path.name != "fin")
    targets.append(info["state_path"])
    targets.append(info["state_path"].parent / "audit" / f"{info['article']}.jsonl")
    return [path for path in targets if path.exists()]


def remove_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def copy_verified(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        if destination.is_file() and source.stat().st_size == destination.stat().st_size and sha256(source) == sha256(destination):
            return
        raise Blocked(f"Archive conflict: {source} -> {destination}")
    temporary = destination.with_name(destination.name + f".tmp-{uuid.uuid4().hex}")
    shutil.copy2(source, temporary)
    if source.stat().st_size != temporary.stat().st_size or sha256(source) != sha256(temporary):
        temporary.unlink(missing_ok=True)
        raise Blocked(f"Archive verification failed: {source}")
    temporary.replace(destination)


def archive_project(root: Path, project: str, infos: list[dict[str, Any]]) -> Path:
    archive_parent = root / "fin-archive"
    archive_root = archive_parent / project
    staging = archive_parent / f".{project}.tmp-{uuid.uuid4().hex}"
    backup = archive_parent / f".{project}.backup-{uuid.uuid4().hex}"
    archive_parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(archive_root, staging) if archive_root.exists() else staging.mkdir()
    manifest: dict[str, Any] = {"schema_version": 1, "project": project, "created_at": now(), "files": {}}
    try:
        for info in infos:
            for run in info["runs"]:
                target = staging / info["article"] / run["run_id"]
                for source in run["files"]:
                    destination = target / source.name
                    copy_verified(source, destination)
                    manifest["files"][destination.relative_to(staging).as_posix()] = {
                        "size": destination.stat().st_size,
                        "sha256": sha256(destination),
                    }
                final_files(target)
            latest = dict(info["latest"])
            latest_dir = staging / info["article"] / str(latest["run_id"])
            official_dir = archive_root / info["article"] / str(latest["run_id"])
            latest["output_dir"] = official_dir.relative_to(root).as_posix()
            latest["outputs"] = [
                (official_dir / path.name).relative_to(root).as_posix()
                for path in final_files(latest_dir)
            ]
            write_json_atomic(staging / info["article"] / "latest.json", latest)
        write_json_atomic(staging / "archive-manifest.json", manifest)
        validate_archive_at(root, project, staging, [info["article"] for info in infos])
        if archive_root.exists():
            archive_root.replace(backup)
        staging.replace(archive_root)
        shutil.rmtree(backup, ignore_errors=True)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        if backup.exists() and not archive_root.exists():
            backup.replace(archive_root)
        raise
    return archive_root


def validate_archive_at(root: Path, project: str, archive_root: Path, articles: list[str]) -> None:
    manifest = read_json(archive_root / "archive-manifest.json")
    files = manifest.get("files")
    if manifest.get("project") != project or not isinstance(files, dict) or not files:
        raise Blocked(f"Archive manifest is invalid: {archive_root / 'archive-manifest.json'}")
    for relative, metadata in files.items():
        path = archive_root / relative
        if not isinstance(metadata, dict) or not path.is_file():
            raise Blocked(f"Archived file is missing: {path}")
        if path.stat().st_size != metadata.get("size") or sha256(path) != metadata.get("sha256"):
            raise Blocked(f"Archived file failed size/SHA-256 validation: {path}")
    for article in articles:
        latest = read_json(archive_root / article / "latest.json")
        latest_dir = archive_root / article / str(latest.get("run_id", ""))
        expected_names = {Path(value).name for value in latest.get("outputs", [])}
        if {path.name for path in final_files(latest_dir)} != expected_names:
            raise Blocked(f"Archived latest.json does not match final files for {project}/{article}")


def validate_archive(root: Path, project: str, articles: list[str]) -> None:
    validate_archive_at(root, project, root / "fin-archive" / project, articles)


def validate_recorded_state(root: Path, project: str, article: str | None, level: str, state: dict[str, Any]) -> None:
    project_dir = root / "word" / project
    if level == "C" and state.get("project_level") == "C":
        if project_dir.exists():
            raise Blocked(f"Cleanup state says project C, but the project directory still exists: {project_dir}")
        articles = sorted(state.get("articles", {}))
        if not articles:
            raise Blocked("Project C state has no recorded articles")
        validate_archive(root, project, articles)
        return
    if not project_dir.is_dir():
        raise Blocked(f"Cleanup state says {level}, but the project directory is missing: {project_dir}")
    if level == "A":
        remaining = log_targets(project_dir, article)
        if remaining:
            raise Blocked("Cleanup state says A, but matching runtime logs exist: " + ", ".join(map(str, remaining)))
        return
    selected = [article] if article else registered_articles(project_dir)
    for name in selected:
        info = validate_article(project_dir, name, require_workflow_state=False)
        leftovers = intermediate_targets(info)
        if leftovers:
            raise Blocked("Cleanup state says B/C, but intermediate files remain: " + ", ".join(map(str, leftovers)))


def cache_release_plan(root: Path, project: str, project_dir: Path) -> tuple[Path, dict[str, Any], list[str], list[str]]:
    registry_path = root / ".runtime" / "document-cache" / "registry.json"
    registry = read_json(registry_path)
    refs, objects = registry.get("refs"), registry.get("objects")
    if not isinstance(refs, dict) or not isinstance(objects, dict):
        raise Blocked(f"Shared cache registry has invalid refs/objects: {registry_path}")
    prefix = f"word/{project}/"
    project_refs = sorted(ref for ref in refs if ref.startswith(prefix))
    source_files: list[Path] = []
    for scope in ("zhishi", "geng"):
        directory = project_dir / scope
        if directory.exists():
            source_files.extend(path for path in directory.rglob("*") if path.is_file())
    expected = {path.relative_to(root).as_posix() for path in source_files}
    if expected != set(project_refs):
        missing = sorted(expected - set(project_refs))
        stale = sorted(set(project_refs) - expected)
        raise Blocked(f"Shared cache references do not match project sources; missing={missing}, stale={stale}")
    remaining = {entry.get("key") for ref, entry in refs.items() if ref not in project_refs and isinstance(entry, dict)}
    remove_keys = sorted({refs[ref].get("key") for ref in project_refs if isinstance(refs[ref], dict)} - remaining)
    if any(not key or key not in objects for key in remove_keys):
        raise Blocked("Shared cache registry references an unknown object")
    return registry_path, registry, project_refs, remove_keys


def execute_project_c(root: Path, project: str, project_dir: Path, infos: list[dict[str, Any]]) -> tuple[Path, int]:
    archive_root = archive_project(root, project, infos)
    registry_path, registry, refs, keys = cache_release_plan(root, project, project_dir)
    removed_bytes = file_bytes(project_dir)
    quarantine = project_dir.with_name(f".logsclean-delete-{project}-{uuid.uuid4().hex}")
    project_dir.replace(quarantine)
    original = json.loads(json.dumps(registry))
    try:
        for ref in refs:
            registry["refs"].pop(ref, None)
        for key in keys:
            registry["objects"].pop(key, None)
        registry["updated_at"] = now()
        write_json_atomic(registry_path, registry)
        shutil.rmtree(quarantine)
    except Exception:
        write_json_atomic(registry_path, original)
        if quarantine.exists() and not project_dir.exists():
            quarantine.replace(project_dir)
        raise
    for key in keys:
        shutil.rmtree(root / ".runtime" / "document-cache" / "objects" / str(key), ignore_errors=True)
    return archive_root, removed_bytes


def update_state(state: dict[str, Any], article: str | None, level: str, articles: list[str], summary: dict[str, Any]) -> None:
    if article:
        state.setdefault("articles", {})[article] = level
    else:
        state["project_level"] = level
        for name in articles:
            previous = state.setdefault("articles", {}).get(name)
            if previous not in LEVELS or LEVELS[previous] < LEVELS[level]:
                state["articles"][name] = level
    state["updated_at"] = now()
    state["last_operation"] = summary


def run(root: Path, target: str, dry_run: bool) -> dict[str, Any]:
    project, article, level = parse_target(target)
    project_dir = root / "word" / project
    state_path = root / "logsclean" / "state" / f"{project}.json"
    state_missing = not state_path.exists()
    state = load_cleanup_state(state_path)
    archive_root = root / "fin-archive" / project
    if state_missing and not project_dir.exists() and (archive_root / "archive-manifest.json").exists():
        archived_articles = sorted(
            path.name
            for path in archive_root.iterdir()
            if path.is_dir() and (path / "latest.json").is_file()
        )
        if article and article not in archived_articles:
            raise Blocked(f"Article is not present in the completed project archive: {project}/{article}")
        validate_archive(root, project, archived_articles)
        rebuilt = {
            "schema_version": 1,
            "project_level": "C",
            "articles": {name: "C" for name in archived_articles},
            "updated_at": now(),
            "last_operation": {"target": f"{project}/C", "level": "C", "reconstructed": True},
        }
        if not dry_run:
            write_json_atomic(state_path, rebuilt)
        return {
            "status": "noop",
            "target": target,
            "message": (
                "Cleanup level C is already complete; state was reconstructed."
                if not dry_run
                else "Cleanup level C is complete; state can be reconstructed."
            ),
        }
    current = effective_level(state, article)
    if current:
        validate_recorded_state(root, project, article, current, state)
    if current and LEVELS[current] >= LEVELS[level]:
        return {"status": "noop", "target": target, "message": f"Cleanup level {current} is already complete; no repeat is needed."}
    if not project_dir.is_dir():
        raise Blocked(f"Project directory does not exist: {project_dir}")
    ensure_unlocked(project_dir)
    articles = registered_articles(project_dir)
    if article and article not in articles:
        raise Blocked(f"Article is not registered in project {project}: {article}")
    selected = [article] if article else articles
    if article is None and level in {"B", "C"}:
        output_root = project_dir / "output"
        unknown_outputs = [
            path for path in output_root.iterdir()
            if path.name not in selected
        ] if output_root.exists() else []
        if unknown_outputs:
            raise Blocked(
                "Unregistered output entries must be resolved before project cleanup: "
                + ", ".join(map(str, unknown_outputs))
            )
    infos = [
        validate_article(project_dir, name, require_workflow_state=(effective_level(state, name) not in {"B", "C"}))
        for name in selected
    ] if level in {"B", "C"} else []
    targets = log_targets(project_dir, article)
    if level in {"B", "C"}:
        for info in infos:
            targets.extend(intermediate_targets(info))
    unique_targets = sorted({path.resolve() for path in targets if path.exists()}, key=str)
    estimate = sum(file_bytes(path) for path in unique_targets)
    result: dict[str, Any] = {
        "status": "preview" if dry_run else "completed", "target": target,
        "scope": "article" if article else "project", "level": level,
        "articles": selected, "estimated_bytes": estimate,
        "targets": [str(path) for path in unique_targets],
    }
    if level == "C" and article is None:
        cache_release_plan(root, project, project_dir)
        result["archive_root"] = str(root / "fin-archive" / project)
    if dry_run:
        return result
    log_dir = root / "logsclean" / "logs" / project / (article or "_project") / datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    log_dir.mkdir(parents=True, exist_ok=False)
    write_json_atomic(log_dir / "operation.json", {**result, "started_at": now()})
    if level == "C" and article is None:
        archive_root, removed_bytes = execute_project_c(root, project, project_dir, infos)
        result["archive_root"], result["removed_bytes"] = str(archive_root), removed_bytes
    else:
        for path in sorted(unique_targets, key=lambda item: len(item.parts), reverse=True):
            remove_path(path)
        result["removed_bytes"] = estimate
    update_state(state, article, level, selected, {
        "target": target, "level": level, "completed_at": now(),
        "removed_bytes": result["removed_bytes"], "archive_root": result.get("archive_root"),
    })
    write_json_atomic(state_path, state)
    if level == "C":
        cleanup_logs = root / "logsclean" / "logs" / project
        shutil.rmtree(cleanup_logs / article, ignore_errors=True) if article else shutil.rmtree(cleanup_logs, ignore_errors=True)
    else:
        write_json_atomic(log_dir / "operation.json", {**result, "completed_at": now()})
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Monotonic A/B/C cleanup for Videoword")
    parser.add_argument("target", help="<project>/<level> or <project>/<article>/<level>")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        result = run(args.root.resolve(), args.target, args.dry_run)
    except Blocked as exc:
        print(json.dumps({"status": "blocked", "target": args.target, "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    except Exception as exc:
        print(json.dumps({"status": "error", "target": args.target, "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

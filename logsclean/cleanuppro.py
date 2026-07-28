from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


LEVELS = {"A", "B", "C"}


class CleanupError(RuntimeError):
    pass


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def valid_name(value: str, label: str) -> str:
    name = value.strip()
    if not name or name in {".", ".."} or Path(name).name != name or any(char in name for char in "\\/"):
        raise CleanupError(f"Invalid {label}: {value!r}")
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
        raise CleanupError("Target must be <project>/<level> or <project>/<article>/<level>")
    project = valid_name(project, "project")
    level = level.upper()
    if level not in LEVELS:
        raise CleanupError("Cleanup level must be A, B, or C")
    return project, article, level


def file_bytes(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    if not path.exists():
        return 0
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def remove_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def log_targets(project_dir: Path, article: str | None) -> list[Path]:
    logs = project_dir / "logs"
    if article:
        target = logs / article
        return [target] if target.exists() else []
    return list(logs.iterdir()) if logs.is_dir() else []


def article_b_targets(project_dir: Path, article: str) -> list[Path]:
    targets = log_targets(project_dir, article)
    output_root = project_dir / "output" / article
    if output_root.is_dir():
        for entry in output_root.iterdir():
            if entry.is_dir():
                targets.extend(child for child in entry.iterdir() if child.name != "fin")
            elif entry.name != "latest.json":
                targets.append(entry)
    state_root = project_dir / ".workflow-state"
    targets.extend((state_root / f"{article}.json", state_root / "audit" / f"{article}.jsonl"))
    return [path for path in targets if path.exists()]


def project_b_targets(project_dir: Path) -> list[Path]:
    targets = log_targets(project_dir, None)
    output_root = project_dir / "output"
    if output_root.is_dir():
        for entry in output_root.iterdir():
            if entry.is_dir():
                targets.extend(article_b_targets(project_dir, entry.name))
            else:
                targets.append(entry)
    state_root = project_dir / ".workflow-state"
    if state_root.is_dir():
        targets.extend(state_root.iterdir())
    return [path for path in targets if path.exists()]


def minimize_targets(paths: list[Path], project_dir: Path) -> list[Path]:
    project_root = project_dir.resolve()
    resolved: list[Path] = []
    for path in sorted({item.resolve() for item in paths if item.exists()}, key=lambda item: (len(item.parts), str(item))):
        if not path.is_relative_to(project_root):
            raise CleanupError(f"Refusing to delete outside project directory: {path}")
        if not any(path == parent or path.is_relative_to(parent) for parent in resolved):
            resolved.append(path)
    return resolved


def collect_targets(project_dir: Path, article: str | None, level: str) -> list[Path]:
    if level == "C" and article is None:
        return [project_dir]
    if level == "A":
        return log_targets(project_dir, article)
    if article:
        return article_b_targets(project_dir, article)
    return project_b_targets(project_dir)


def run(root: Path, target: str, dry_run: bool) -> dict[str, Any]:
    root = root.resolve()
    if not (root / ".videoword-root").is_file() or not (root / "word").is_dir():
        raise CleanupError(f"Invalid Videoword workspace root: {root}")

    project, article, level = parse_target(target)
    project_dir = (root / "word" / project).resolve()
    word_root = (root / "word").resolve()
    if project_dir.parent != word_root:
        raise CleanupError(f"Project directory escapes workspace: {project_dir}")
    if not project_dir.is_dir():
        return {"status": "noop", "target": target, "message": f"Project directory does not exist: {project_dir}"}

    targets = minimize_targets(collect_targets(project_dir, article, level), project_dir)
    estimated_bytes = sum(file_bytes(path) for path in targets)
    result: dict[str, Any] = {
        "status": "preview" if dry_run else "completed",
        "mode": "pro",
        "target": target,
        "scope": "article" if article else "project",
        "level": level,
        "estimated_bytes": estimated_bytes,
        "targets": [str(path) for path in targets],
    }
    if dry_run:
        return result

    log_dir = root / "logsclean" / "logs-pro" / project / (article or "_project")
    log_path = log_dir / (datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3] + ".json")
    write_json_atomic(log_path, {**result, "started_at": now()})
    for path in sorted(targets, key=lambda item: len(item.parts), reverse=True):
        remove_path(path)
    result["removed_bytes"] = estimated_bytes
    write_json_atomic(log_path, {**result, "completed_at": now()})
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Unprotected A/B/C cleanup for Videoword")
    parser.add_argument("target", help="<project>/<level> or <project>/<article>/<level>")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        result = run(args.root, args.target, args.dry_run)
    except CleanupError as exc:
        print(json.dumps({"status": "blocked", "target": args.target, "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    except Exception as exc:
        print(json.dumps({"status": "error", "target": args.target, "reason": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

FINAL_SUFFIXES = (
    "_clean.md", "_clean.txt", "_cited.md", "_citations.json",
    "_validation.md", "_clean.docx", "_cited.docx",
)


def read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"JSON root must be an object: {path}")
    return value


def write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def expected_files(run_dir: Path) -> list[Path]:
    root_files = [path for path in run_dir.iterdir() if path.is_file()]
    selected: list[Path] = []
    for suffix in FINAL_SUFFIXES:
        matches = [path for path in root_files if path.name.endswith(suffix)]
        if len(matches) != 1:
            raise ValueError(f"Expected exactly one {suffix} in {run_dir}; found {len(matches)}")
        selected.append(matches[0])
    bases = {path.name[:-len(suffix)] for path, suffix in zip(selected, FINAL_SUFFIXES)}
    if len(bases) != 1:
        raise ValueError(f"Final files do not share one title basename: {run_dir}")
    return selected


def move_sources(run_dir: Path, sources: list[Path], dry_run: bool) -> list[Path]:
    final_dir = run_dir / "fin"
    for source in sources:
        destination = final_dir / source.name
        if destination.exists() and (
            destination.stat().st_size != source.stat().st_size
            or digest(destination) != digest(source)
        ):
            raise ValueError(f"Final-file conflict: {source} -> {destination}")
    if dry_run:
        return [final_dir / source.name for source in sources]
    final_dir.mkdir(parents=True, exist_ok=True)
    for source in sources:
        destination = final_dir / source.name
        source.unlink() if destination.exists() else source.replace(destination)
    migrated = [final_dir / source.name for source in sources]
    if any(not path.is_file() for path in migrated):
        raise RuntimeError(f"Final migration is incomplete: {final_dir}")
    return migrated


def migrate_latest(root: Path, latest_path: Path, dry_run: bool) -> dict[str, Any]:
    latest = read_json(latest_path)
    run_id = str(latest.get("run_id", ""))
    output_dir_value = latest.get("output_dir")
    if not run_id or not isinstance(output_dir_value, str):
        raise ValueError(f"latest.json lacks run_id/output_dir: {latest_path}")
    run_dir = (root / output_dir_value).resolve()
    if run_dir.name != run_id or run_dir.parent != latest_path.parent.resolve():
        raise ValueError(f"latest.json output_dir is inconsistent: {latest_path}")
    state_path = run_dir.parents[2] / ".workflow-state" / f"{run_dir.parent.name}.json"
    state = read_json(state_path)
    if state.get("status") != "completed" or state.get("pending_candidate") is not None or str(state.get("run_id")) != run_id:
        raise ValueError(f"Workflow state does not prove a completed run: {state_path}")
    sources = expected_files(run_dir)
    final_dir = run_dir / "fin"
    result = {
        "latest": str(latest_path),
        "run_dir": str(run_dir),
        "final_dir": str(final_dir),
        "files": [source.name for source in sources],
        "status": "preview" if dry_run else "migrated",
    }
    if dry_run:
        return result
    migrated = move_sources(run_dir, sources, False)
    latest["output_dir"] = run_dir.relative_to(root).as_posix()
    latest["outputs"] = [path.relative_to(root).as_posix() for path in migrated]
    write_json_atomic(latest_path, latest)
    return result


def migrate_historical_run(run_dir: Path, dry_run: bool) -> dict[str, Any]:
    if (run_dir / "fin").is_dir():
        return {"run_dir": str(run_dir), "status": "already_migrated"}
    if not (run_dir / "run-manifest.json").is_file() or not (run_dir / "render-spec.json").is_file():
        return {"run_dir": str(run_dir), "status": "skipped_unverified"}
    try:
        sources = expected_files(run_dir)
    except ValueError:
        return {"run_dir": str(run_dir), "status": "skipped_incomplete"}
    move_sources(run_dir, sources, dry_run)
    return {
        "run_dir": str(run_dir),
        "final_dir": str(run_dir / "fin"),
        "files": [path.name for path in sources],
        "status": "preview" if dry_run else "migrated",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Move verified successful final outputs into run/fin")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    root = args.root.resolve()
    results: list[dict[str, Any]] = []
    try:
        article_outputs = sorted((root / "word").glob("*/output/*"))
        for output_root in article_outputs:
            if not output_root.is_dir():
                continue
            latest_path = output_root / "latest.json"
            if not latest_path.is_file():
                results.append({"output": str(output_root), "status": "skipped_unverified_output"})
                continue
            latest = read_json(latest_path)
            run_dir = root / str(latest.get("output_dir", ""))
            outputs = [root / value for value in latest.get("outputs", [])]
            if outputs and all(path.parent.name == "fin" for path in outputs):
                results.append({"latest": str(latest_path), "status": "already_migrated"})
            else:
                results.append(migrate_latest(root, latest_path, args.dry_run))
            for historical in sorted(path for path in output_root.iterdir() if path.is_dir() and path.resolve() != run_dir.resolve()):
                results.append(migrate_historical_run(historical, args.dry_run))
    except Exception as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc), "processed": results}, ensure_ascii=False, indent=2))
        return 2
    print(json.dumps({"status": "ok", "results": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

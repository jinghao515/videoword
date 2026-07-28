from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .citations import render_outputs
from .config import RUNTIME_VERSION, relative_to_root
from .documents import convert_docx, read_text_file, sha256_file
from .index import search_index
from .input_projects import (
    inspect_input_projects,
    input_project_paths,
    resolve_input_source,
    sync_input_projects,
    validate_input_project_name,
)


FIELDS = ("title", "idea", "must", "num", "type", "problem")
FIELD_MARKER = re.compile(r"(?i)(title|idea|must|num|type|problem)\s*[:：]")
NONE_VALUES = {"", "无", "none", "null", "n/a", "无要求"}
NARRATIVE_TYPES = {"叙事", "叙事型", "narrative"}
KEHAN_TYPES = {"可汗", "可汗型", "kehan"}
DECISIONS = {
    "A": "keep-next",
    "B": "keep-repeat",
    "C": "discard-repeat",
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def read_input(path: Path) -> str:
    if path.suffix.lower() == ".docx":
        document = convert_docx(path, sha256_file(path))
        return "\n\n".join(block.text for block in document.blocks)
    return read_text_file(path)


def _resolve_input_project(
    project_dir: Path,
    config: dict[str, Any],
    input_project: str | None,
    *,
    synchronize: bool = True,
) -> tuple[str, Path]:
    if synchronize:
        synchronization = sync_input_projects(project_dir, config)
        if synchronization.get("status") == "conflict":
            raise ValueError(synchronization["reason"])
    ready = [item for item in inspect_input_projects(project_dir, config) if item["status"] == "ready"]
    if input_project:
        name = validate_input_project_name(input_project)
        return name, resolve_input_source(project_dir, config, name)
    if len(ready) != 1:
        names = [item["name"] for item in ready]
        raise ValueError(
            "Exactly one input project must be selected; "
            f"ready input projects: {names or 'none'}. Pass --input-project."
        )
    return ready[0]["name"], Path(ready[0]["source"])


def select_input(project_dir: Path, input_name: str, input_project: str | None = None) -> Path:
    config = {"paths": {"input": input_name, "output": "output", "logs": "logs"}}
    _, source = _resolve_input_project(project_dir, config, input_project)
    return source


def _field_markers(text: str) -> list[re.Match[str]]:
    return list(FIELD_MARKER.finditer(text.replace("\r\n", "\n").replace("\r", "\n")))


def parse_sections_detailed(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
    markers = _field_markers(normalized_text)
    if not markers:
        return [], [], []
    warnings: list[dict[str, Any]] = []
    errors: list[str] = []
    preamble = normalized_text[: markers[0].start()].strip()
    if preamble:
        warnings.append(
            {
                "code": "ignored_preamble",
                "message": "Text before the first title field was ignored",
                "excerpt": preamble[:200],
            }
        )
    records: list[tuple[str, str, int]] = []
    for index, marker in enumerate(markers):
        field = marker.group(1).lower()
        value_end = markers[index + 1].start() if index + 1 < len(markers) else len(normalized_text)
        value = normalized_text[marker.end() : value_end].strip()
        line_start = normalized_text.rfind("\n", 0, marker.start()) + 1
        if normalized_text[line_start : marker.start()].strip():
            warnings.append(
                {
                    "code": "inline_field_repaired",
                    "field": field,
                    "message": f"Moved inline {field} field to a deterministic field boundary",
                }
            )
        records.append((field, value, marker.start()))

    raw_sections: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for field, value, _ in records:
        if field == "title":
            if current is not None:
                raw_sections.append(current)
            current = {"title": value}
            continue
        if current is None:
            errors.append(f"Field {field} appears before the first title")
            continue
        if field in current:
            errors.append(f"Duplicate {field} field in section {len(raw_sections) + 1}")
            continue
        current[field] = value
    if current is not None:
        raw_sections.append(current)

    sections: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_sections):
        section_number = index + 1
        missing = [field for field in ("title", "idea", "num", "type") if not str(raw.get(field, "")).strip()]
        if missing:
            errors.append(f"Section {section_number} is missing required fields: {', '.join(missing)}")
            continue
        raw_num = str(raw["num"]).strip()
        try:
            parsed_num = int(float(raw_num))
            if parsed_num <= 0:
                raise ValueError
        except ValueError:
            errors.append(f"Section {section_number} has an invalid positive num value: {raw_num!r}")
            continue
        raw_type = str(raw["type"]).strip()
        lowered_type = raw_type.lower()
        narrative = any(token.lower() in lowered_type for token in NARRATIVE_TYPES)
        kehan = any(token.lower() in lowered_type for token in KEHAN_TYPES)
        if narrative == kehan:
            errors.append(
                f"Section {section_number} type is ambiguous or unsupported: {raw_type!r}; "
                "it must select exactly one of narrative or Kehan"
            )
            continue
        problem_original = str(raw.get("problem", "")).strip()
        must = str(raw.get("must", "")).strip()
        if problem_original.lower() in NONE_VALUES:
            problem_original = ""
        if must.lower() in NONE_VALUES:
            must = ""
        sections.append(
            {
                "index": index,
                "title": str(raw["title"]).strip(),
                "idea": str(raw["idea"]).strip(),
                "must": must,
                "num": parsed_num,
                "type": "叙事" if narrative else "可汗",
                "problem": problem_original,
                "problem_original": problem_original,
                "problem_updates": [],
                "effective_problem": problem_original,
                "input_mode": "structured",
            }
        )
    return sections, warnings, errors


def parse_sections(text: str) -> list[dict[str, Any]]:
    sections, _, _ = parse_sections_detailed(text)
    return sections


def normalize_input(
    root: Path,
    source: Path,
    input_project: str,
    output_path: Path,
) -> dict[str, Any]:
    input_text = read_input(source)
    sections, warnings, errors = parse_sections_detailed(input_text)
    if not sections and not errors:
        first_line = next((line.strip() for line in input_text.splitlines() if line.strip()), source.stem)
        sections = [
            {
                "index": 0,
                "title": first_line,
                "idea": input_text.strip(),
                "must": "",
                "num": None,
                "type": "叙事",
                "problem": "",
                "problem_original": "",
                "problem_updates": [],
                "effective_problem": "",
                "input_mode": "freeform",
            }
        ]
        warnings.append(
            {
                "code": "freeform_input",
                "message": "No structured fields were found; the document was normalized as one narrative section",
            }
        )
    if errors:
        raise ValueError("Input normalization failed: " + "; ".join(errors))
    payload = {
        "schema_version": 2,
        "normalized_at": _now(),
        "input_project": input_project,
        "source": {
            "path": relative_to_root(source, root),
            "name": source.name,
            "sha256": sha256_file(source),
            "size": source.stat().st_size,
        },
        "normalization_warnings": warnings,
        "sections": sections,
    }
    _write_json(output_path, payload)
    return payload


def _file_snapshot(root: Path, path: Path) -> dict[str, Any]:
    return {
        "path": relative_to_root(path, root),
        "sha256": sha256_file(path),
        "size": path.stat().st_size,
        "mtime_ns": path.stat().st_mtime_ns,
    }


def _directory_snapshot(root: Path, directory: Path) -> list[dict[str, Any]]:
    if not directory.exists():
        return []
    return [_file_snapshot(root, path) for path in sorted(directory.rglob("*")) if path.is_file()]


def _state_path(project_dir: Path, config: dict[str, Any], input_project: str) -> Path:
    return input_project_paths(project_dir, config, input_project)["state"]


def _output_dir(
    project_dir: Path,
    config: dict[str, Any],
    input_project: str,
    run_id: str,
) -> Path:
    return input_project_paths(project_dir, config, input_project)["output"] / run_id


def _resolve_state(
    project_dir: Path,
    config: dict[str, Any],
    input_project: str | None,
) -> tuple[str, Path, dict[str, Any]]:
    if input_project:
        name = validate_input_project_name(input_project)
        path = _state_path(project_dir, config, name)
    else:
        candidates = sorted((project_dir / ".workflow-state").glob("*.json"))
        if len(candidates) != 1:
            raise ValueError(
                "Exactly one active input project must be selected; "
                f"active states: {[path.stem for path in candidates]}. Pass --input-project."
            )
        path = candidates[0]
        name = path.stem
    if not path.exists():
        raise FileNotFoundError(f"No active workflow state for input project {name}")
    return name, path, _read_json(path)


def begin_run(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    run_id: str,
    unsupported_policy: str,
    input_project: str | None = None,
    review_mode: str = "stepwise",
) -> dict[str, Any]:
    if unsupported_policy not in {"mark", "delete"}:
        raise ValueError("unsupported_policy must be 'mark' or 'delete'")
    if review_mode not in {"stepwise", "automatic"}:
        raise ValueError("review_mode must be stepwise or automatic")
    name, input_path = _resolve_input_project(project_dir, config, input_project)
    state_path = _state_path(project_dir, config, name)
    if state_path.exists():
        active = _read_json(state_path)
        if active.get("status") not in {"completed", "abandoned"}:
            raise ValueError(
                f"Input project {name} already has active run {active.get('run_id')}; "
                "resume or abandon it before starting another run"
            )
    output_dir = _output_dir(project_dir, config, name, run_id)
    output_dir.mkdir(parents=True, exist_ok=False)
    normalized_path = output_dir / "input.normalized.json"
    normalized = normalize_input(root, input_path, name, normalized_path)
    rag_manifest = project_dir / config["paths"]["rag"] / "manifest.json"
    manifest = {
        "schema_version": 2,
        "runtime_version": RUNTIME_VERSION,
        "run_id": run_id,
        "created_at": _now(),
        "project": relative_to_root(project_dir, root),
        "input_project": name,
        "unsupported_policy": unsupported_policy,
        "review_mode": review_mode,
        "input": _file_snapshot(root, input_path),
        "normalized_input": {
            "path": relative_to_root(normalized_path, root),
            "initial_sha256": sha256_file(normalized_path),
        },
        "sections": normalized["sections"],
        "prompts": _directory_snapshot(root, project_dir / config["paths"]["prompts"]),
        "config": _file_snapshot(root, project_dir / "config.yaml"),
        "corrections": _directory_snapshot(root, project_dir / config["paths"]["corrections"]),
        "source_metadata": [
            _file_snapshot(root, path)
            for scope in ("zhishi", "geng")
            for path in sorted((project_dir / config["paths"][scope]).rglob("*.meta.yaml"))
        ],
        "indexes": _directory_snapshot(root, project_dir / config["paths"]["rag"] / "index"),
        "knowledge_manifest": _file_snapshot(root, rag_manifest) if rag_manifest.exists() else None,
    }
    manifest_path = output_dir / "run-manifest.json"
    _write_json(manifest_path, manifest)
    state = {
        "schema_version": 2,
        "run_id": run_id,
        "input_project": name,
        "manifest_sha256": sha256_file(manifest_path),
        "unsupported_policy": unsupported_policy,
        "review_mode": review_mode,
        "current_section": 0,
        "completed_sections": [],
        "context": "",
        "used_sources": [],
        "pending_candidate": None,
        "batch_attempts": {},
        "decision_audit": [],
        "problem_updates": [],
        "status": "initialized",
        "updated_at": _now(),
    }
    _write_json(state_path, state)
    if input_project is None:
        _write_json(project_dir / ".workflow-state.json", state)
    return {
        "run_id": run_id,
        "input_project": name,
        "review_mode": review_mode,
        "output_dir": relative_to_root(output_dir, root),
        "manifest_path": relative_to_root(manifest_path, root),
        "normalized_input_path": relative_to_root(normalized_path, root),
        "state_path": relative_to_root(state_path, root),
        "input": manifest["input"],
        "section_count": len(normalized["sections"]),
        "prompt_count": len(manifest["prompts"]),
        "normalization_warnings": normalized["normalization_warnings"],
    }


def _snapshot_signature(items: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return sorted((item["path"], item["sha256"]) for item in items)


def check_run(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    input_project: str | None = None,
) -> dict[str, Any]:
    synchronization = sync_input_projects(project_dir, config)
    if synchronization.get("status") == "conflict":
        return {
            "valid": False,
            "input_project": input_project,
            "changes": [synchronization["reason"], "selected input changed"],
        }
    try:
        name, state_path, state = _resolve_state(project_dir, config, input_project)
    except (FileNotFoundError, ValueError) as exc:
        return {"valid": False, "changes": [str(exc)]}
    manifest_path = _output_dir(project_dir, config, name, state["run_id"]) / "run-manifest.json"
    if not manifest_path.exists():
        return {"valid": False, "run_id": state["run_id"], "changes": ["run manifest is missing"]}
    manifest_bytes = manifest_path.read_bytes()
    changes: list[str] = []
    if hashlib.sha256(manifest_bytes).hexdigest() != state.get("manifest_sha256"):
        changes.append("run manifest changed")
    manifest = json.loads(manifest_bytes)
    try:
        current_input = _file_snapshot(root, resolve_input_source(project_dir, config, name))
        if (current_input["path"], current_input["sha256"]) != (
            manifest["input"]["path"],
            manifest["input"]["sha256"],
        ):
            changes.append("selected input changed")
    except (FileNotFoundError, ValueError):
        changes.append("selected input is missing or invalid")
    current_config = _file_snapshot(root, project_dir / "config.yaml")
    if current_config["sha256"] != manifest["config"]["sha256"]:
        changes.append("config changed")
    current_prompts = _directory_snapshot(root, project_dir / config["paths"]["prompts"])
    if _snapshot_signature(current_prompts) != _snapshot_signature(manifest.get("prompts", [])):
        changes.append("prompt set changed; affected model-node outputs are invalid")
    current_corrections = _directory_snapshot(root, project_dir / config["paths"]["corrections"])
    if _snapshot_signature(current_corrections) != _snapshot_signature(manifest.get("corrections", [])):
        changes.append("corrections changed; affected references are invalid")
    current_metadata = [
        _file_snapshot(root, path)
        for scope in ("zhishi", "geng")
        for path in sorted((project_dir / config["paths"][scope]).rglob("*.meta.yaml"))
    ]
    if _snapshot_signature(current_metadata) != _snapshot_signature(manifest.get("source_metadata", [])):
        changes.append("source trust metadata changed; affected references are invalid")
    current_indexes = _directory_snapshot(root, project_dir / config["paths"]["rag"] / "index")
    if _snapshot_signature(current_indexes) != _snapshot_signature(manifest.get("indexes", [])):
        changes.append("RAG indexes changed; retrieved evidence is invalid")
    rag_manifest = project_dir / config["paths"]["rag"] / "manifest.json"
    saved_knowledge = manifest.get("knowledge_manifest")
    if rag_manifest.exists() and saved_knowledge:
        if sha256_file(rag_manifest) != saved_knowledge["sha256"]:
            changes.append("knowledge manifest changed; affected references are invalid")
    elif rag_manifest.exists() != bool(saved_knowledge):
        changes.append("knowledge manifest availability changed")
    return {
        "valid": not changes,
        "run_id": state["run_id"],
        "input_project": name,
        "status": state.get("status"),
        "review_mode": state.get("review_mode"),
        "current_section": state.get("current_section", 0),
        "pending_candidate": state.get("pending_candidate"),
        "changes": changes,
        "manifest_path": relative_to_root(manifest_path, root),
        "state_path": relative_to_root(state_path, root),
    }


def _candidate_hashes(candidate_dir: Path) -> dict[str, str]:
    return {
        path.name: sha256_file(path)
        for path in sorted(candidate_dir.iterdir())
        if path.is_file()
    }


def _ensure_status_markers(
    content: str,
    section_spec: dict[str, Any],
    unsupported_policy: str,
) -> str:
    result = content
    for sentence in section_spec.get("sentences", []):
        text = str(sentence.get("text", "")).strip()
        status = str(sentence.get("status", "")).lower()
        if not text:
            continue
        marker = "【待确定】" if status == "unsupported" else "【冲突】" if status == "conflict" else ""
        if not marker or marker in result:
            continue
        if status == "unsupported" and unsupported_policy == "delete":
            continue
        if text in result:
            result = result.replace(text, text + marker, 1)
    return result


def _load_normalized(output_dir: Path) -> tuple[Path, dict[str, Any]]:
    path = output_dir / "input.normalized.json"
    return path, _read_json(path)


def _ordered_problem_updates(state: dict[str, Any], section_index: int) -> list[dict[str, Any]]:
    updates = state.get("problem_updates", [])
    section_updates = list(
        reversed(
            [item for item in updates if item["scope"] == "section" and item["section_index"] == section_index]
        )
    )
    global_updates = list(
        reversed(
            [item for item in updates if item["scope"] == "global" and item["section_index"] <= section_index]
        )
    )
    ordered: list[dict[str, Any]] = []
    if section_updates:
        ordered.append(section_updates.pop(0))
    if global_updates:
        ordered.append(global_updates.pop(0))
    return ordered + section_updates + global_updates


def _update_problem(
    output_dir: Path,
    state: dict[str, Any],
    section_index: int,
    feedback: str,
) -> dict[str, Any] | None:
    value = feedback.strip()
    if not value:
        return None
    scope = "section"
    if value.startswith("全局：") or value.startswith("全局:"):
        scope = "global"
        value = value.split("：", 1)[-1] if "：" in value else value.split(":", 1)[-1]
        value = value.strip()
    update = {
        "id": len(state.get("problem_updates", [])) + 1,
        "section_index": section_index,
        "scope": scope,
        "text": value,
        "created_at": _now(),
    }
    state.setdefault("problem_updates", []).append(update)
    normalized_path, normalized = _load_normalized(output_dir)
    for section in normalized["sections"]:
        relevant = _ordered_problem_updates(state, section["index"])
        section["problem_updates"] = relevant
        ordered = [item["text"] for item in relevant]
        if section.get("problem_original"):
            ordered.append(section["problem_original"])
        section["effective_problem"] = "\n".join(
            f"{position + 1}. {text}" for position, text in enumerate(ordered)
        )
        section["problem"] = section["effective_problem"]
    _write_json(normalized_path, normalized)
    return update


def stage_batch(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    input_project: str,
    section_index: int,
    clean_content: str,
    cited_content: str,
    used_sources: list[str],
    *,
    validation_summary: dict[str, Any] | None = None,
    section_spec: dict[str, Any] | None = None,
    retrieval: dict[str, Any] | None = None,
) -> dict[str, Any]:
    run_check = check_run(root, project_dir, config, input_project)
    if not run_check["valid"]:
        raise ValueError("Run snapshot is invalid: " + "; ".join(run_check["changes"]))
    name, state_path, state = _resolve_state(project_dir, config, input_project)
    if state.get("pending_candidate"):
        raise ValueError("A candidate is already awaiting an A/B/C decision")
    if int(state.get("current_section", 0)) != section_index:
        raise ValueError(
            f"Section index mismatch: state expects {state.get('current_section', 0)}, received {section_index}"
        )
    output_dir = _output_dir(project_dir, config, name, state["run_id"])
    normalized = _read_json(output_dir / "input.normalized.json")
    if section_index >= len(normalized["sections"]):
        raise ValueError(f"Section index {section_index} is outside the normalized input")
    attempts = state.setdefault("batch_attempts", {})
    attempt = int(attempts.get(str(section_index), 0)) + 1
    attempts[str(section_index)] = attempt
    candidate_dir = output_dir / "batches" / f"section-{section_index + 1:04d}" / f"candidate-{attempt:04d}"
    candidate_dir.mkdir(parents=True, exist_ok=False)
    clean_path = candidate_dir / "clean.md"
    cited_path = candidate_dir / "cited.md"
    clean_path.write_text(clean_content.strip() + "\n", encoding="utf-8")
    cited_path.write_text(cited_content.strip() + "\n", encoding="utf-8")
    if section_spec is None:
        section_spec = {
            "heading": normalized["sections"][section_index]["title"],
            "sentences": [{"text": clean_content.strip(), "factual": False}],
        }
    clean_content = _ensure_status_markers(clean_content, section_spec, state["unsupported_policy"])
    cited_content = _ensure_status_markers(cited_content, section_spec, state["unsupported_policy"])
    metadata = {
        "schema_version": 2,
        "section_index": section_index,
        "attempt": attempt,
        "created_at": _now(),
        "used_sources": sorted(set(used_sources)),
        "validation_summary": validation_summary or {},
        "retrieval": retrieval or {},
        "section_spec": section_spec,
    }
    _write_json(candidate_dir / "metadata.json", metadata)
    state["pending_candidate"] = {
        "section_index": section_index,
        "attempt": attempt,
        "directory": relative_to_root(candidate_dir, root),
        "clean_path": relative_to_root(clean_path, root),
        "cited_path": relative_to_root(cited_path, root),
        "metadata_path": relative_to_root(candidate_dir / "metadata.json", root),
        "validation_summary": validation_summary or {},
        "clean_content": clean_content.strip(),
    }
    state["status"] = "awaiting_batch_decision"
    state["updated_at"] = _now()
    _write_json(state_path, state)
    staged = {
        "run_id": state["run_id"],
        "input_project": name,
        "section_index": section_index,
        "attempt": attempt,
        "review_mode": state["review_mode"],
        "decision_required": state["review_mode"] == "stepwise",
        "candidate": state["pending_candidate"],
        "warning": "This section has reached 10 batch attempts" if attempt == 10 else None,
    }
    if state["review_mode"] == "automatic":
        staged["automatic_decision"] = review_batch(
            root,
            project_dir,
            config,
            name,
            "A",
        )
    return staged


def _parse_decision(decision: str, feedback: str | None) -> tuple[str, str]:
    value = decision.strip()
    match = re.match(r"^([ABCabc])(?:\s*[:：]\s*(.*))?$", value, re.DOTALL)
    if not match:
        raise ValueError("Decision must be A, B, or C, optionally followed by feedback")
    parsed_feedback = (feedback or match.group(2) or "").strip()
    return match.group(1).upper(), parsed_feedback


def _assemble_section(
    root: Path,
    output_dir: Path,
    section_index: int,
    accepted_dirs: list[Path],
) -> dict[str, Any]:
    sections_dir = output_dir / "sections"
    sections_dir.mkdir(parents=True, exist_ok=True)
    clean_parts = [(path / "clean.md").read_text(encoding="utf-8-sig").strip() for path in accepted_dirs]
    cited_parts = [(path / "cited.md").read_text(encoding="utf-8-sig").strip() for path in accepted_dirs]
    metadata = [_read_json(path / "metadata.json") for path in accepted_dirs]
    clean_path = sections_dir / f"{section_index + 1:04d}_clean.md"
    cited_path = sections_dir / f"{section_index + 1:04d}_cited.md"
    spec_path = sections_dir / f"{section_index + 1:04d}_spec.json"
    clean_path.write_text("\n\n".join(clean_parts).strip() + "\n", encoding="utf-8")
    cited_path.write_text("\n\n".join(cited_parts).strip() + "\n", encoding="utf-8")
    combined_spec = {
        "heading": metadata[0]["section_spec"].get("heading", f"Section {section_index + 1}"),
        "sentences": [
            sentence
            for item in metadata
            for sentence in item["section_spec"].get("sentences", [])
        ],
    }
    _write_json(spec_path, combined_spec)
    used_sources = sorted({source for item in metadata for source in item.get("used_sources", [])})
    return {
        "index": section_index,
        "clean_path": relative_to_root(clean_path, root),
        "cited_path": relative_to_root(cited_path, root),
        "spec_path": relative_to_root(spec_path, root),
        "sha256": sha256_file(clean_path),
        "used_sources": used_sources,
        "batch_count": len(accepted_dirs),
    }


def _render_completed_run(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    state: dict[str, Any],
) -> dict[str, Any]:
    output_dir = _output_dir(project_dir, config, state["input_project"], state["run_id"])
    normalized = _read_json(output_dir / "input.normalized.json")
    specs = [_read_json(root / entry["spec_path"]) for entry in state["completed_sections"]]
    evidence: dict[str, dict[str, Any]] = {}
    for entry in state["completed_sections"]:
        section_dir = root / entry["spec_path"]
        for batch_metadata in section_dir.parent.parent.glob(
            f"batches/section-{entry['index'] + 1:04d}/accepted-*/metadata.json"
        ):
            payload = _read_json(batch_metadata)
            for item in payload.get("section_spec", {}).get("evidence", []):
                evidence[str(item["id"])] = item
    render_spec = {
        "title": normalized["sections"][0]["title"] if normalized["sections"] else state["input_project"],
        "unsupported_policy": state["unsupported_policy"],
        "sections": specs,
        "evidence": list(evidence.values()),
    }
    render_spec_path = output_dir / "render-spec.json"
    _write_json(render_spec_path, render_spec)
    result = render_outputs(render_spec, output_dir)
    latest_path = output_dir.parent / "latest.json"
    _write_json(
        latest_path,
        {
            "run_id": state["run_id"],
            "completed_at": _now(),
            "output_dir": relative_to_root(output_dir, root),
            "outputs": [relative_to_root(Path(path), root) for path in result["outputs"]],
        },
    )
    return {
        **result,
        "outputs": [relative_to_root(Path(path), root) for path in result["outputs"]],
        "render_spec": relative_to_root(render_spec_path, root),
        "latest": relative_to_root(latest_path, root),
    }


def review_batch(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    input_project: str,
    decision: str,
    feedback: str | None = None,
) -> dict[str, Any]:
    name, state_path, state = _resolve_state(project_dir, config, input_project)
    pending = state.get("pending_candidate")
    if not pending:
        raise ValueError("No candidate is awaiting an A/B/C decision")
    code, feedback_text = _parse_decision(decision, feedback)
    section_index = int(pending["section_index"])
    output_dir = _output_dir(project_dir, config, name, state["run_id"])
    candidate_dir = root / pending["directory"]
    metadata = _read_json(candidate_dir / "metadata.json")
    update = _update_problem(output_dir, state, section_index, feedback_text) if code in {"B", "C"} else None
    audit = {
        "decision": code,
        "action": DECISIONS[code],
        "section_index": section_index,
        "attempt": pending["attempt"],
        "candidate_hashes": _candidate_hashes(candidate_dir),
        "feedback_update": update,
        "decided_at": _now(),
    }
    render_result: dict[str, Any] | None = None
    if code == "C":
        shutil.rmtree(candidate_dir)
        state["status"] = "retrieval_refresh_required"
    else:
        accepted_dir = candidate_dir.with_name(f"accepted-{pending['attempt']:04d}")
        candidate_dir.replace(accepted_dir)
        audit["accepted_directory"] = relative_to_root(accepted_dir, root)
        if code == "B":
            state["status"] = "retrieval_refresh_required"
        else:
            section_root = accepted_dir.parent
            accepted_dirs = sorted(
                path for path in section_root.glob("accepted-*") if path.is_dir()
            )
            completed = _assemble_section(root, output_dir, section_index, accepted_dirs)
            state.setdefault("completed_sections", []).append(completed)
            state["context"] = "\n\n".join(
                (root / item["clean_path"]).read_text(encoding="utf-8-sig").strip()
                for item in state["completed_sections"]
            )
            state["used_sources"] = sorted(
                {source for item in state["completed_sections"] for source in item["used_sources"]}
            )
            state["current_section"] = section_index + 1
            normalized = _read_json(output_dir / "input.normalized.json")
            if state["current_section"] >= len(normalized["sections"]):
                state["status"] = "completed"
                render_result = _render_completed_run(root, project_dir, config, state)
            else:
                state["status"] = "section_saved"
    state["pending_candidate"] = None
    state.setdefault("decision_audit", []).append(audit)
    state["updated_at"] = _now()
    _write_json(state_path, state)
    return {
        "run_id": state["run_id"],
        "input_project": name,
        "decision": code,
        "action": DECISIONS[code],
        "feedback_update": update,
        "current_section": state["current_section"],
        "completed_count": len(state.get("completed_sections", [])),
        "status": state["status"],
        "retrieval_refresh_required": code in {"B", "C"},
        "render": render_result,
        "state_path": relative_to_root(state_path, root),
    }


def set_review_mode(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    input_project: str,
    review_mode: str,
) -> dict[str, Any]:
    if review_mode not in {"stepwise", "automatic"}:
        raise ValueError("review_mode must be stepwise or automatic")
    name, state_path, state = _resolve_state(project_dir, config, input_project)
    previous = state["review_mode"]
    state["review_mode"] = review_mode
    state["updated_at"] = _now()
    _write_json(state_path, state)
    result: dict[str, Any] = {
        "input_project": name,
        "previous_mode": previous,
        "review_mode": review_mode,
        "state_path": relative_to_root(state_path, root),
    }
    if review_mode == "automatic" and state.get("pending_candidate"):
        result["automatic_decision"] = review_batch(root, project_dir, config, name, "A")
    return result


def rollback_run(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    input_project: str,
    section_index: int,
) -> dict[str, Any]:
    name, state_path, state = _resolve_state(project_dir, config, input_project)
    if section_index < 0 or section_index > int(state.get("current_section", 0)):
        raise ValueError("Rollback section index is outside the completed/current range")
    output_dir = _output_dir(project_dir, config, name, state["run_id"])
    invalidated = [item for item in state.get("completed_sections", []) if item["index"] >= section_index]
    hashes: list[dict[str, Any]] = []
    for item in invalidated:
        for field in ("clean_path", "cited_path", "spec_path"):
            path = root / item[field]
            if path.exists():
                hashes.append({"path": item[field], "sha256": sha256_file(path)})
                path.unlink()
    batches_dir = output_dir / "batches"
    if batches_dir.exists():
        for path in sorted(batches_dir.glob("section-*")):
            try:
                number = int(path.name.split("-", 1)[1]) - 1
            except (IndexError, ValueError):
                continue
            if number >= section_index:
                for file in path.rglob("*"):
                    if file.is_file():
                        hashes.append({"path": relative_to_root(file, root), "sha256": sha256_file(file)})
                shutil.rmtree(path)
    for path in sorted(output_dir.iterdir()) if output_dir.exists() else []:
        if path.name in {"run-manifest.json", "input.normalized.json", "batches", "sections"}:
            continue
        if path.name == "fin" and path.is_dir():
            for file in path.rglob("*"):
                if file.is_file():
                    hashes.append({"path": relative_to_root(file, root), "sha256": sha256_file(file)})
            shutil.rmtree(path)
            continue
        if path.is_file():
            hashes.append({"path": relative_to_root(path, root), "sha256": sha256_file(path)})
            path.unlink()
    latest_path = output_dir.parent / "latest.json"
    if latest_path.exists():
        hashes.append({"path": relative_to_root(latest_path, root), "sha256": sha256_file(latest_path)})
        latest_path.unlink()
    state["completed_sections"] = [
        item for item in state.get("completed_sections", []) if item["index"] < section_index
    ]
    state["current_section"] = section_index
    state["pending_candidate"] = None
    state["context"] = "\n\n".join(
        (root / item["clean_path"]).read_text(encoding="utf-8-sig").strip()
        for item in state["completed_sections"]
    )
    state["used_sources"] = sorted(
        {source for item in state["completed_sections"] for source in item["used_sources"]}
    )
    state["status"] = "rolled_back"
    state.setdefault("decision_audit", []).append(
        {
            "action": "rollback",
            "section_index": section_index,
            "invalidated_hashes": hashes,
            "decided_at": _now(),
        }
    )
    state["updated_at"] = _now()
    _write_json(state_path, state)
    return {
        "run_id": state["run_id"],
        "input_project": name,
        "current_section": section_index,
        "deleted_file_count": len(hashes),
        "status": state["status"],
    }


def abandon_run(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    input_project: str,
) -> dict[str, Any]:
    name, state_path, state = _resolve_state(project_dir, config, input_project)
    output_dir = _output_dir(project_dir, config, name, state["run_id"])
    hashes = [
        {"path": relative_to_root(path, root), "sha256": sha256_file(path)}
        for path in sorted(output_dir.rglob("*"))
        if path.is_file()
    ] if output_dir.exists() else []
    audit_path = project_dir / ".workflow-state" / "audit" / f"{name}.jsonl"
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit = {
        "action": "abandon",
        "input_project": name,
        "run_id": state["run_id"],
        "file_hashes": hashes,
        "abandoned_at": _now(),
    }
    with audit_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(audit, ensure_ascii=False) + "\n")
    if output_dir.exists():
        shutil.rmtree(output_dir)
    original_log = input_project_paths(project_dir, config, name)["logs"] / state["run_id"]
    if original_log.exists():
        shutil.rmtree(original_log)
    state_path.unlink(missing_ok=True)
    return {
        "run_id": state["run_id"],
        "input_project": name,
        "status": "abandoned",
        "deleted_file_count": len(hashes),
        "audit_path": relative_to_root(audit_path, root),
    }


def save_section(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    section_index: int,
    content: str,
    used_sources: list[str],
    action: str,
    input_project: str | None = None,
) -> dict[str, Any]:
    if action not in {"keep", "rewrite"}:
        raise ValueError("action must be keep or rewrite")
    name, _, _ = _resolve_state(project_dir, config, input_project)
    staged = stage_batch(
        root,
        project_dir,
        config,
        name,
        section_index,
        content,
        content,
        used_sources,
    )
    decision = "A" if action == "keep" else "C"
    reviewed = review_batch(root, project_dir, config, name, decision)
    if input_project is None:
        compatibility_path = project_dir / ".workflow-state.json"
        if state_path := _state_path(project_dir, config, name):
            if state_path.exists():
                _write_json(compatibility_path, _read_json(state_path))
    return {
        **reviewed,
        "legacy_action": action,
        "staged_attempt": staged["attempt"],
    }


def load_prompt(project_dir: Path, prompts_name: str, sequence: int) -> tuple[Path, str]:
    candidates = sorted((project_dir / prompts_name).glob(f"{sequence}_*.md"))
    if len(candidates) != 1:
        raise FileNotFoundError(f"Expected one prompt matching {sequence}_*.md, found {len(candidates)}")
    return candidates[0], candidates[0].read_text(encoding="utf-8-sig")


def fill_prompt(template: str, variables: dict[str, Any]) -> tuple[str, list[str]]:
    unresolved: list[str] = []

    def replace(match: re.Match[str]) -> str:
        key = match.group(1).strip()
        if key not in variables:
            unresolved.append(key)
            return match.group(0)
        value = variables[key]
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False)
        return "" if value is None else str(value)

    return re.sub(r"\{\{\s*([^{}]+?)\s*\}\}", replace, template), sorted(set(unresolved))


def _retrieval_query(query: str | None, variables: dict[str, Any]) -> str:
    if query and query.strip():
        return query.strip()

    parts: list[str] = []
    for key in ("title", "idea", "must", "problem", "add", "front"):
        value = variables.get(key)
        if value is None:
            continue
        if isinstance(value, (dict, list)):
            text = json.dumps(value, ensure_ascii=False)
        else:
            text = str(value)
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            parts.append(f"{key}: {text}")
    return "\n".join(parts)[:1200].strip()


def node_context(
    root: Path,
    project_dir: Path,
    config: dict[str, Any],
    sequence: int,
    variables: dict[str, Any],
    query: str | None,
    scopes: list[str],
    top_k: int,
    allow_bm25_only: bool,
) -> dict[str, Any]:
    prompt_path, template = load_prompt(project_dir, config["paths"]["prompts"], sequence)
    retrieval: dict[str, Any] = {}
    retrieval_query = _retrieval_query(query, variables)
    if scopes and not retrieval_query:
        raise ValueError("RAG retrieval requires --query or non-empty section variables")
    for scope in scopes:
        retrieval[scope] = search_index(
            root,
            project_dir,
            config,
            scope,
            retrieval_query,
            top_k,
            allow_bm25_only=allow_bm25_only,
        )
    enriched = dict(variables)
    if "zhishi" in retrieval and retrieval["zhishi"].get("status") == "ok":
        enriched.setdefault("zhishi", retrieval["zhishi"]["model_context"])
    if "geng" in retrieval and retrieval["geng"].get("status") == "ok":
        enriched.setdefault("geng", retrieval["geng"]["model_context"])
        if sequence == 10:
            enriched.setdefault("zhishi", retrieval["geng"]["model_context"])
    rendered, unresolved = fill_prompt(template, enriched)
    return {
        "sequence": sequence,
        "prompt_path": relative_to_root(prompt_path, root),
        "prompt": rendered,
        "unresolved_variables": unresolved,
        "retrieval": retrieval,
        "model": "current_codex_conversation_model",
    }

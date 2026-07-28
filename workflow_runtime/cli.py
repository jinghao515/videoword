from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .citations import render_outputs
from .config import (
    RUNTIME_VERSION,
    WorkspaceError,
    discover_root,
    initialize_project,
    load_config,
    relative_to_root,
    resolve_project,
)
from .index import IndexBuildError, build_index, search_index
from .index_state import index_status as rag_index_status
from .index_state import lock_is_live, read_json, scope_paths, write_json_atomic
from .input_projects import inspect_input_projects, sync_input_projects
from .locking import ProjectLock, ProjectLockedError
from .logging_utils import RunLogger, prune_logs
from .mineru_api import load_mineru_settings
from .prepare import manifest_status, prepare_scope
from .progress import ProgressReporter
from .rag_models import rag_runtime_status, verify_rag_models
from .workflow import (
    abandon_run,
    begin_run,
    check_run,
    node_context,
    review_batch,
    rollback_run,
    save_section,
    set_review_mode,
    stage_batch,
)
from .watch import watch_project


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _json(value: Any, *, file: Any = None) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2), file=file or sys.stdout)


def _context(args: argparse.Namespace) -> tuple[Path, Path, dict[str, Any]]:
    root = discover_root(explicit=args.root)
    project = resolve_project(root, args.project)
    config = load_config(project)
    return root, project, config


def _logger(
    project: Path,
    config: dict[str, Any],
    operation: str,
    debug: bool,
    *,
    input_project: str | None = None,
    run_id: str | None = None,
) -> RunLogger:
    logger = RunLogger(
        project,
        config["paths"]["logs"],
        operation,
        debug=debug,
        input_project=input_project,
        run_id=run_id,
    )
    logs_dir = project / config["paths"]["logs"]
    if input_project:
        logs_dir /= input_project
    removed = prune_logs(logs_dir, int(config["retention"]["logs"]))
    if removed:
        logger.event("old_logs_pruned", run_ids=removed)
    return logger


def command_init(args: argparse.Namespace) -> int:
    root = discover_root(explicit=args.root)
    project = resolve_project(root, args.project)
    initialize_project(project)
    config = load_config(project)
    _json(
        {
            "status": "ok",
            "runtime_version": RUNTIME_VERSION,
            "workspace": str(root),
            "project": relative_to_root(project, root),
            "config": relative_to_root(project / "config.yaml", root),
            "paths": config["paths"],
        }
    )
    return 0


def command_prepare(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    initialize_project(project)
    scopes = ["zhishi", "geng"] if args.scope == "all" else [args.scope]
    logger = _logger(project, config, "prepare", args.debug)
    progress = ProgressReporter(logger, console=args.progress)
    payload: dict[str, Any] = {
        "status": "ok",
        "run_id": logger.run_id,
        "project": relative_to_root(project, root),
        "scopes": {},
        "indexes": {},
    }
    with ProjectLock(project, "prepare"):
        for scope in scopes:
            result = prepare_scope(
                root,
                project,
                config,
                scope,
                approve_native_pdf=args.approve_native_pdf,
                approve_quality=args.approve_quality,
                approve_mineru_low_memory=args.approve_mineru_low_memory,
                max_files=args.max_files,
                progress=progress,
            )
            payload["scopes"][scope] = result
            logger.event("scope_prepared", **result)
    pending = sum(len(result["approval_required"]) + len(result["quality_warning"]) for result in payload["scopes"].values())
    failures = sum(len(result["failed"]) for result in payload["scopes"].values())
    if not args.no_index:
        for scope in scopes:
            result = payload["scopes"][scope]
            if result["failed"] or result["approval_required"] or result["quality_warning"]:
                payload["indexes"][scope] = {
                    **rag_index_status(root, project, config, scope),
                    "build_skipped": "source preparation is incomplete",
                }
                continue
            try:
                index = build_index(root, project, config, scope, progress=progress)
            except IndexBuildError as exc:
                index = {**rag_index_status(root, project, config, scope), "status": exc.status, "reason": str(exc)}
                failures += 1
            except RuntimeError as exc:
                if "already building" not in str(exc):
                    raise
                index = rag_index_status(root, project, config, scope)
                index["status"] = "index_building"
            payload["indexes"][scope] = index
            logger.event("index_built", **index)
    if pending:
        payload["status"] = "needs_confirmation"
    if failures:
        payload["status"] = "partial_failure"
    payload["log_dir"] = relative_to_root(logger.directory, root)
    logger.event("run_completed", status=payload["status"], pending=pending, failures=failures)
    progress("prepare_completed", status=payload["status"], pending=pending, failures=failures)
    _json(payload)
    return 2 if failures else (3 if pending else 0)


def command_build_index(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    scopes = ["zhishi", "geng"] if args.scope == "all" else [args.scope]
    if args.restart and not args.confirm_restart:
        _json(
            {
                "status": "confirmation_required",
                "reason": "--restart quarantines the current checkpoint and starts over",
                "required_flag": "--confirm-restart",
            }
        )
        return 3
    if args.background:
        if len(scopes) != 1:
            _json({"status": "invalid_request", "reason": "--background requires one explicit scope"})
            return 4
        command = [
            sys.executable,
            str(root / "videoword_cli.py"),
            "--root",
            str(root),
            "build-index",
            str(args.project),
            "--scope",
            scopes[0],
            "--background-worker",
        ]
        if args.rebuild:
            command.append("--rebuild")
        if args.restart:
            command.extend(("--restart", "--confirm-restart"))
        if args.debug:
            command.append("--debug")
        creationflags = 0
        if os.name == "nt":
            creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
        process = subprocess.Popen(
            command,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
        _json({"status": "index_build_started", "scope": scopes[0], "pid": process.pid})
        return 0
    logger = _logger(project, config, "build-index", args.debug)
    progress = ProgressReporter(logger, console=args.progress)
    indexes: list[dict[str, Any]] = []
    failed = False
    for scope in scopes:
        try:
            indexes.append(
                build_index(
                    root,
                    project,
                    config,
                    scope,
                    progress=progress,
                    force_rebuild=args.rebuild,
                    restart=args.restart,
                )
            )
        except IndexBuildError as exc:
            failed = True
            indexes.append(
                {**rag_index_status(root, project, config, scope), "status": exc.status, "reason": str(exc)}
            )
        except RuntimeError as exc:
            if "already building" not in str(exc):
                raise
            indexes.append({**rag_index_status(root, project, config, scope), "status": "index_building"})
    for index in indexes:
        logger.event("index_built", **index)
    status = "index_build_failed_retryable" if failed else "ok"
    logger.event("run_completed", status=status)
    _json({"status": status, "run_id": logger.run_id, "indexes": indexes, "log_dir": relative_to_root(logger.directory, root)})
    return 5 if failed else 0


def command_index_status(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    scopes = ["zhishi", "geng"] if args.scope == "all" else [args.scope]
    results = []
    for scope in scopes:
        value = rag_index_status(root, project, config, scope)
        paths = scope_paths(project, config, scope)
        lock = read_json(paths["lock"], None)
        live = isinstance(lock, dict) and lock_is_live(lock)
        value["worker"] = {"live": live, "pid": lock.get("pid") if isinstance(lock, dict) else None}
        building = value.get("building")
        if isinstance(building, dict) and building.get("status") == "index_building" and not live:
            value["status"] = "stopped_after_restart"
        eta = building.get("eta_seconds") if isinstance(building, dict) else None
        if isinstance(eta, int):
            value["estimated_completion"] = (datetime.now(timezone.utc) + timedelta(seconds=eta)).isoformat()
        results.append(value)
    _json({"status": "ok", "indexes": results})
    return 0


def command_stop_index(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    paths = scope_paths(project, config, args.scope)
    checkpoint_path = paths["build"] / "checkpoint.json"
    checkpoint = read_json(checkpoint_path, None)
    if not isinstance(checkpoint, dict):
        _json({"status": "not_building", "scope": args.scope})
        return 0
    checkpoint["stop_requested"] = True
    checkpoint["stop_requested_at"] = datetime.now(timezone.utc).isoformat()
    write_json_atomic(checkpoint_path, checkpoint)
    _json({"status": "stop_requested", "scope": args.scope, "behavior": "stop after the current batch"})
    return 0


def command_search(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    top_k = args.top_k or int(config["rag"]["top_k"])
    result = search_index(
        root,
        project,
        config,
        args.scope,
        args.query,
        top_k,
        allow_bm25_only=args.allow_bm25_only,
        include_leads=args.include_leads,
    )
    logger = _logger(project, config, "search", args.debug)
    logger.event(
        "search_completed",
        scope=args.scope,
        query=args.query,
        status=result["status"],
        mode=result.get("mode"),
        reranker=result.get("reranker"),
        result_count=len(result.get("results", [])),
    )
    if args.debug:
        logger.debug_artifact("search.json", json.dumps(result, ensure_ascii=False, indent=2))
    result["log_dir"] = relative_to_root(logger.directory, root)
    _json(result)
    return 0 if result["status"] == "ok" else 3


def command_status(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    prompt_dir = project / config["paths"]["prompts"]
    input_projects = inspect_input_projects(project, config)
    for item in input_projects:
        if item.get("source"):
            item["source"] = relative_to_root(Path(item["source"]), root)
        if item.get("files"):
            item["files"] = [relative_to_root(Path(path), root) for path in item["files"]]
    mineru_settings = load_mineru_settings(root, config["conversion"])
    payload = {
        "status": "ok",
        "runtime_version": RUNTIME_VERSION,
        "workspace": str(root),
        "project": relative_to_root(project, root),
        "project_exists": project.exists(),
        "prompts": len(list(prompt_dir.glob("[0-9]*_*.md"))) if prompt_dir.exists() else 0,
        "conversion": manifest_status(project, config),
        "mineru_api": {
            "enabled": bool(mineru_settings.get("enabled", True)),
            "strategy": mineru_settings.get("strategy", "hybrid"),
            "token_configured": bool(mineru_settings.get("_token")),
            "settings": relative_to_root(Path(mineru_settings["_settings_path"]), root),
            "env_file": relative_to_root(Path(mineru_settings["_env_path"]), root),
        },
        "rag_runtime": rag_runtime_status(root, config),
        "lock": relative_to_root(project / ".locks" / "workflow.lock", root) if (project / ".locks" / "workflow.lock").exists() else None,
        "input_projects": input_projects,
    }
    _json(payload)
    return 0


def command_watch(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    initialize_project(project)
    logger = _logger(project, config, "watch", args.debug)
    progress = ProgressReporter(logger, console=True)
    try:
        result = watch_project(
            root,
            project,
            config,
            poll_seconds=args.poll_seconds,
            stable_seconds=args.stable_seconds,
            approve_native_pdf=args.approve_native_pdf,
            approve_quality=args.approve_quality,
            approve_mineru_low_memory=args.approve_mineru_low_memory,
            progress=progress,
        )
    except KeyboardInterrupt:
        result = {"status": "stopped", "reason": "keyboard_interrupt"}
    logger.event("run_completed", **result)
    _json({**result, "run_id": logger.run_id, "log_dir": relative_to_root(logger.directory, root)})
    return 0


def command_verify_rag(args: argparse.Namespace) -> int:
    root = discover_root(explicit=args.root)
    if args.project:
        project = resolve_project(root, args.project)
        config = load_config(project)
        project_name = relative_to_root(project, root)
    else:
        project = None
        config = load_config(root / "word" / "__shared_runtime_defaults__")
        project_name = None
    result = verify_rag_models(root, config)
    result["project"] = project_name
    _json(result)
    return 0 if result["status"] == "ok" else 3


def command_begin_run(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    initialize_project(project)
    logger = _logger(project, config, "begin-run", args.debug, input_project=args.input_project)
    with ProjectLock(project, "begin-run", args.input_project):
        result = begin_run(
            root,
            project,
            config,
            logger.run_id,
            args.unsupported_policy,
            args.input_project,
            args.review_mode,
        )
    logger.event("workflow_run_initialized", **result)
    result.update({"status": "ok", "log_dir": relative_to_root(logger.directory, root)})
    _json(result)
    return 0


def command_node_context(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    if args.variables_file:
        variables = json.loads(args.variables_file.read_text(encoding="utf-8-sig"))
    else:
        variables = json.loads(args.variables or "{}")
    scopes = [] if args.scope == "none" else (["zhishi", "geng"] if args.scope == "all" else [args.scope])
    result = node_context(
        root,
        project,
        config,
        args.sequence,
        variables,
        args.query,
        scopes,
        args.top_k or int(config["rag"]["top_k"]),
        args.allow_bm25_only,
    )
    _json(result)
    statuses = [item.get("status") for item in result["retrieval"].values()]
    return 3 if "approval_required" in statuses else 0


def command_check_run(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    result = check_run(root, project, config, args.input_project)
    result["status"] = "ok" if result["valid"] else "invalidated"
    _json(result)
    return 0 if result["valid"] else 4


def command_save_section(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    content = args.content_file.read_text(encoding="utf-8-sig")
    used_sources: list[str] = []
    if args.sources_file:
        value = json.loads(args.sources_file.read_text(encoding="utf-8-sig"))
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError("sources file must contain a JSON array of workspace-relative source paths")
        used_sources = value
    logger = _logger(project, config, "save-section", args.debug, input_project=args.input_project)
    with ProjectLock(project, "save-section", args.input_project):
        result = save_section(
            root,
            project,
            config,
            args.section_index,
            content,
            used_sources,
            args.action,
            args.input_project,
        )
    logger.event("section_state_updated", **result)
    result.update({"status": "ok", "log_dir": relative_to_root(logger.directory, root)})
    _json(result)
    return 0


def command_render(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    spec = json.loads(args.spec.read_text(encoding="utf-8-sig"))
    if args.run_id:
        if not args.input_project:
            raise ValueError("--input-project is required with --run-id")
        output_dir = project / config["paths"]["output"] / args.input_project / args.run_id
    else:
        if not args.input_project:
            raise ValueError("--input-project is required when rendering the active run")
        state_path = project / ".workflow-state" / f"{args.input_project}.json"
        if not state_path.exists():
            raise FileNotFoundError(f"No active state for input project {args.input_project}")
        state = json.loads(state_path.read_text(encoding="utf-8-sig"))
        output_dir = project / config["paths"]["output"] / args.input_project / state["run_id"]
    logger = _logger(project, config, "render", args.debug, input_project=args.input_project)
    with ProjectLock(project, "render", args.input_project):
        result = render_outputs(spec, output_dir)
    result["outputs"] = [relative_to_root(Path(path), root) for path in result["outputs"]]
    logger.event("outputs_rendered", **result)
    result.update({"status": "ok", "log_dir": relative_to_root(logger.directory, root)})
    _json(result)
    return 0


def command_sync_inputs(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    initialize_project(project)
    with ProjectLock(project, "sync-inputs"):
        result = sync_input_projects(project, config)
    result["project"] = relative_to_root(project, root)
    result["registry"] = relative_to_root(Path(result["registry"]), root)
    for item in result.get("projects", []):
        if item.get("source"):
            item["source"] = relative_to_root(Path(item["source"]), root)
        if item.get("files"):
            item["files"] = [relative_to_root(Path(path), root) for path in item["files"]]
    _json(result)
    return 0 if result.get("status") == "ok" else 4


def command_list_inputs(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    result = inspect_input_projects(project, config)
    for item in result:
        if item.get("source"):
            item["source"] = relative_to_root(Path(item["source"]), root)
        if item.get("files"):
            item["files"] = [relative_to_root(Path(path), root) for path in item["files"]]
    _json({"status": "ok", "project": relative_to_root(project, root), "input_projects": result})
    return 0


def command_stage_batch(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    sources: list[str] = []
    if args.sources_file:
        sources = json.loads(args.sources_file.read_text(encoding="utf-8-sig"))
        if not isinstance(sources, list) or not all(isinstance(value, str) for value in sources):
            raise ValueError("sources file must contain a JSON array of workspace-relative paths")
    validation = (
        json.loads(args.validation_file.read_text(encoding="utf-8-sig"))
        if args.validation_file
        else {}
    )
    section_spec = (
        json.loads(args.section_spec.read_text(encoding="utf-8-sig"))
        if args.section_spec
        else None
    )
    retrieval = (
        json.loads(args.retrieval_file.read_text(encoding="utf-8-sig"))
        if args.retrieval_file
        else {}
    )
    logger = _logger(project, config, "stage-batch", args.debug, input_project=args.input_project)
    with ProjectLock(project, "stage-batch", args.input_project):
        result = stage_batch(
            root,
            project,
            config,
            args.input_project,
            args.section_index,
            args.clean_file.read_text(encoding="utf-8-sig"),
            args.cited_file.read_text(encoding="utf-8-sig"),
            sources,
            validation_summary=validation,
            section_spec=section_spec,
            retrieval=retrieval,
        )
    logger.event("batch_staged", **result)
    result["log_dir"] = relative_to_root(logger.directory, root)
    _json({"status": "ok", **result})
    return 0


def command_review_batch(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    logger = _logger(project, config, "review-batch", args.debug, input_project=args.input_project)
    with ProjectLock(project, "review-batch", args.input_project):
        result = review_batch(
            root,
            project,
            config,
            args.input_project,
            args.decision,
            args.feedback,
        )
    logger.event("batch_reviewed", **result)
    result["log_dir"] = relative_to_root(logger.directory, root)
    _json({"status": "ok", **result})
    return 0


def command_set_review_mode(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    with ProjectLock(project, "set-review-mode", args.input_project):
        result = set_review_mode(root, project, config, args.input_project, args.mode)
    _json({"status": "ok", **result})
    return 0


def command_rollback(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    with ProjectLock(project, "rollback", args.input_project):
        result = rollback_run(root, project, config, args.input_project, args.section_index)
    _json(result)
    return 0


def command_abandon(args: argparse.Namespace) -> int:
    root, project, config = _context(args)
    with ProjectLock(project, "abandon-run", args.input_project):
        result = abandon_run(root, project, config, args.input_project)
    _json(result)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local runtime for the reconstructed videoword workflow")
    parser.add_argument("--root", type=Path, help="Workspace root containing .videoword-root")
    parser.add_argument("--version", action="version", version=RUNTIME_VERSION)
    subparsers = parser.add_subparsers(dest="command", required=True)

    init = subparsers.add_parser("init", help="Initialize generated project directories and config")
    init.add_argument("project")
    init.set_defaults(handler=command_init)

    prepare = subparsers.add_parser("prepare", help="Incrementally convert documents and build indexes")
    prepare.add_argument("project")
    prepare.add_argument("--scope", choices=("zhishi", "geng", "all"), default="all")
    prepare.add_argument("--approve-native-pdf", action="store_true", help="Persist approval for native PDF fallback")
    prepare.add_argument("--approve-quality", action="store_true", help="Persist approval for current quality warnings")
    prepare.add_argument(
        "--approve-mineru-low-memory",
        action="store_true",
        help="Confirm MinerU mode with formula/table recognition disabled",
    )
    prepare.add_argument("--max-files", type=int, help="Test-only cap; deletion sync is disabled when set")
    prepare.add_argument("--no-index", action="store_true")
    prepare.add_argument("--debug", action="store_true")
    prepare.add_argument("--progress", action="store_true", help="Show live file and RAG progress on stderr")
    prepare.set_defaults(handler=command_prepare)

    build = subparsers.add_parser("build-index", help="Rebuild project RAG indexes from ready documents")
    build.add_argument("project")
    build.add_argument("--scope", choices=("zhishi", "geng", "all"), default="all")
    build.add_argument("--rebuild", action="store_true", help="Create a new generation even when the active index is current")
    build.add_argument("--restart", action="store_true", help="Quarantine the current checkpoint and rebuild from the start")
    build.add_argument("--confirm-restart", action="store_true", help=argparse.SUPPRESS)
    build.add_argument("--background", action="store_true", help="Continue building in a hidden background process")
    build.add_argument("--background-worker", action="store_true", help=argparse.SUPPRESS)
    build.add_argument("--debug", action="store_true")
    build.add_argument("--progress", action="store_true")
    build.set_defaults(handler=command_build_index)

    index_status_parser = subparsers.add_parser("index-status", help="Show active and building RAG index generations")
    index_status_parser.add_argument("project")
    index_status_parser.add_argument("--scope", choices=("zhishi", "geng", "all"), default="all")
    index_status_parser.set_defaults(handler=command_index_status)

    stop_index = subparsers.add_parser("stop-index", help="Safely stop an index build after its current batch")
    stop_index.add_argument("project")
    stop_index.add_argument("--scope", choices=("zhishi", "geng"), required=True)
    stop_index.set_defaults(handler=command_stop_index)

    watch = subparsers.add_parser("watch", help="Continuously prepare changed zhishi/geng files")
    watch.add_argument("project")
    watch.add_argument("--poll-seconds", type=int, default=3)
    watch.add_argument("--stable-seconds", type=int, default=5)
    watch.add_argument("--approve-native-pdf", action="store_true")
    watch.add_argument("--approve-quality", action="store_true")
    watch.add_argument("--approve-mineru-low-memory", action="store_true")
    watch.add_argument("--debug", action="store_true")
    watch.set_defaults(handler=command_watch)

    search = subparsers.add_parser("search", help="Search one project knowledge scope")
    search.add_argument("project")
    search.add_argument("--scope", choices=("zhishi", "geng"), required=True)
    search.add_argument("--query", required=True)
    search.add_argument("--top-k", type=int)
    search.add_argument("--allow-bm25-only", action="store_true")
    search.add_argument("--include-leads", action="store_true")
    search.add_argument("--debug", action="store_true")
    search.set_defaults(handler=command_search)

    status = subparsers.add_parser("status", help="Show project runtime status")
    status.add_argument("project")
    status.set_defaults(handler=command_status)

    verify_rag = subparsers.add_parser("verify-rag", help="Load and smoke-test the shared local RAG models")
    verify_rag.add_argument("project", nargs="?", help="Optional project whose RAG overrides should be checked")
    verify_rag.set_defaults(handler=command_verify_rag)

    begin = subparsers.add_parser("begin-run", help="Freeze a run snapshot before the first model node")
    begin.add_argument("project")
    begin.add_argument("--unsupported-policy", choices=("mark", "delete"), required=True)
    begin.add_argument("--input-project", required=True)
    begin.add_argument("--review-mode", choices=("stepwise", "automatic"), required=True)
    begin.add_argument("--debug", action="store_true")
    begin.set_defaults(handler=command_begin_run)

    context = subparsers.add_parser("node-context", help="Render one numbered model prompt with local RAG context")
    context.add_argument("project")
    context.add_argument("--sequence", type=int, choices=range(1, 11), required=True)
    context.add_argument("--variables", help="JSON object")
    context.add_argument("--variables-file", type=Path)
    context.add_argument("--query")
    context.add_argument("--scope", choices=("none", "zhishi", "geng", "all"), default="none")
    context.add_argument("--top-k", type=int)
    context.add_argument("--allow-bm25-only", action="store_true")
    context.set_defaults(handler=command_node_context)

    check = subparsers.add_parser("check-run", help="Verify frozen run inputs before resume")
    check.add_argument("project")
    check.add_argument("--input-project")
    check.set_defaults(handler=command_check_run)

    section = subparsers.add_parser("save-section", help="Persist a kept section or record a rewrite request")
    section.add_argument("project")
    section.add_argument("--input-project")
    section.add_argument("--section-index", type=int, required=True)
    section.add_argument("--content-file", type=Path, required=True)
    section.add_argument("--sources-file", type=Path)
    section.add_argument("--action", choices=("keep", "rewrite"), required=True)
    section.add_argument("--debug", action="store_true")
    section.set_defaults(handler=command_save_section)

    render = subparsers.add_parser("render", help="Render clean, cited, citation, and validation files")
    render.add_argument("project")
    render.add_argument("--spec", type=Path, required=True)
    render.add_argument("--input-project")
    render.add_argument("--run-id")
    render.add_argument("--debug", action="store_true")
    render.set_defaults(handler=command_render)

    sync = subparsers.add_parser("sync-inputs", help="Organize and synchronize input-project folders")
    sync.add_argument("project")
    sync.set_defaults(handler=command_sync_inputs)

    inputs = subparsers.add_parser("list-inputs", help="List valid and invalid input projects")
    inputs.add_argument("project")
    inputs.set_defaults(handler=command_list_inputs)

    stage = subparsers.add_parser("stage-batch", help="Stage a generated batch for A/B/C review")
    stage.add_argument("project")
    stage.add_argument("--input-project", required=True)
    stage.add_argument("--section-index", type=int, required=True)
    stage.add_argument("--clean-file", type=Path, required=True)
    stage.add_argument("--cited-file", type=Path, required=True)
    stage.add_argument("--sources-file", type=Path)
    stage.add_argument("--validation-file", type=Path)
    stage.add_argument("--section-spec", type=Path)
    stage.add_argument("--retrieval-file", type=Path)
    stage.add_argument("--debug", action="store_true")
    stage.set_defaults(handler=command_stage_batch)

    review = subparsers.add_parser("review-batch", help="Apply A/B/C to the pending generated batch")
    review.add_argument("project")
    review.add_argument("--input-project", required=True)
    review.add_argument("--decision", required=True, help="A, B, or C; feedback may follow a colon")
    review.add_argument("--feedback")
    review.add_argument("--debug", action="store_true")
    review.set_defaults(handler=command_review_batch)

    mode = subparsers.add_parser("set-review-mode", help="Switch the active run between stepwise and automatic review")
    mode.add_argument("project")
    mode.add_argument("--input-project", required=True)
    mode.add_argument("--mode", choices=("stepwise", "automatic"), required=True)
    mode.set_defaults(handler=command_set_review_mode)

    rollback = subparsers.add_parser("rollback", help="Delete invalidated current and later sections")
    rollback.add_argument("project")
    rollback.add_argument("--input-project", required=True)
    rollback.add_argument("--section-index", type=int, required=True)
    rollback.set_defaults(handler=command_rollback)

    abandon = subparsers.add_parser("abandon-run", help="Delete an incomplete run and retain only minimal audit")
    abandon.add_argument("project")
    abandon.add_argument("--input-project", required=True)
    abandon.set_defaults(handler=command_abandon)
    return parser


def main() -> None:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args()
    try:
        code = args.handler(args)
    except (WorkspaceError, ProjectLockedError, FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        _json({"status": "error", "error": str(exc)}, file=sys.stderr)
        code = 1
    raise SystemExit(code)

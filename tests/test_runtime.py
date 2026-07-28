from __future__ import annotations

import json
import io
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

from workflow_runtime.citations import render_outputs
from workflow_runtime.cli import command_build_index, command_prepare, command_stop_index
from workflow_runtime.config import discover_root, initialize_project, load_config, resolve_project
from workflow_runtime.documents import (
    Block,
    MinerUAdapter,
    _add_mineru_page_locators,
    convert_csv,
    pdf_has_text_layer,
    sha256_file,
)
from workflow_runtime.index import build_index, search_index
from workflow_runtime.index_state import index_status
from workflow_runtime.mineru_api import MinerUApiAdapter, load_mineru_settings
from workflow_runtime.prepare import prepare_scope
from workflow_runtime.progress import ProgressReporter
from workflow_runtime.rag_models import verify_rag_models
from workflow_runtime.workflow import begin_run, check_run, node_context, save_section
from scripts.setup_rag_models import download_model


class RuntimeTest(unittest.TestCase):
    def make_project(self) -> tuple[Path, Path, dict]:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / ".videoword-root").write_text("test\n", encoding="utf-8")
        project = root / "word" / "demo"
        initialize_project(project)
        return root, project, load_config(project)

    def test_workspace_discovery_and_project_resolution(self) -> None:
        root, project, _ = self.make_project()
        nested = project / "input"
        self.assertEqual(discover_root(start=nested), root.resolve())
        self.assertEqual(resolve_project(root, "demo"), project.resolve())

    def test_model_setup_reuses_destination_created_during_download(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        destination = root / ".runtime" / "models" / "BAAI" / "bge-m3"

        def fake_snapshot_download(*, local_dir: str, **_: object) -> str:
            staging = Path(local_dir)
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "config.json").write_text("{}", encoding="utf-8")
            destination.mkdir(parents=True, exist_ok=True)
            (destination / "config.json").write_text("{}", encoding="utf-8")
            return str(staging)

        fake_modelscope = SimpleNamespace(snapshot_download=fake_snapshot_download)
        with patch.dict(sys.modules, {"modelscope": fake_modelscope}):
            result = download_model(root, "embedding", None, False)
        self.assertFalse(result["downloaded"])
        self.assertTrue(result["reused_concurrent_download"])
        self.assertTrue((destination / "config.json").exists())

    def test_rag_health_probe_checks_models_sequentially(self) -> None:
        root, _, config = self.make_project()
        runtime = {
            "dependencies": {"available": True},
            "embedding": {"available": True},
            "reranker": {"available": True},
        }
        with patch("workflow_runtime.rag_models.rag_runtime_status", return_value=runtime), patch(
            "workflow_runtime.rag_models._verify_embedding", return_value=1024
        ) as embedding_probe, patch("workflow_runtime.rag_models._verify_reranker", return_value=0.25) as reranker_probe:
            result = verify_rag_models(root, config)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["embedding_dimensions"], 1024)
        self.assertEqual(result["reranker_score"], 0.25)
        embedding_probe.assert_called_once()
        reranker_probe.assert_called_once()

    def test_csv_keeps_multiline_cells_in_one_row(self) -> None:
        root, _, _ = self.make_project()
        source = root / "multiline.csv"
        source.write_text('title,body\nexample,"first line\nsecond line"\n', encoding="utf-8")
        converted = convert_csv(source, sha256_file(source))
        self.assertEqual(len(converted.blocks), 1)
        self.assertIn("first line second line", converted.blocks[0].text)
        self.assertEqual(converted.blocks[0].locator["row_start"], 2)

    def test_incremental_prepare_search_and_delete_sync(self) -> None:
        root, project, config = self.make_project()
        source = project / "geng" / "examples.csv"
        source.write_text("title,body\n土埋眉毛,形容年纪很大仍然倒霉\n", encoding="utf-8")
        first = prepare_scope(root, project, config, "geng")
        self.assertEqual(first["converted"], ["geng/examples.csv"])
        second = prepare_scope(root, project, config, "geng")
        self.assertEqual(second["unchanged"], ["geng/examples.csv"])
        manifest_path = project / ".rag" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"]["geng/examples.csv"]["converter_version"] = "older-version"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        upgraded = prepare_scope(root, project, config, "geng")
        self.assertEqual(upgraded["converted"], ["geng/examples.csv"])
        self.assertEqual(upgraded["failed"], [])
        index = build_index(root, project, config, "geng")
        self.assertEqual(index["source_count"], 1)
        blocked = search_index(root, project, config, "geng", "年纪很大倒霉", 3)
        self.assertEqual(blocked["status"], "approval_required")
        self.assertEqual(blocked["requested_fallback"], "bm25-only")
        self.assertEqual(blocked["results"], [])
        result = search_index(root, project, config, "geng", "年纪很大倒霉", 3, allow_bm25_only=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["results"][0]["locators"][0]["row_start"], 2)
        markdown_path = project / ".rag" / "markdown" / "geng" / "examples.csv.md"
        self.assertTrue(markdown_path.exists())
        source.unlink()
        deleted = prepare_scope(root, project, config, "geng")
        self.assertEqual(deleted["deleted"], ["geng/examples.csv"])
        self.assertFalse(markdown_path.exists())

    def test_index_deduplicates_vectors_but_keeps_every_occurrence(self) -> None:
        import numpy as np

        root, project, config = self.make_project()
        (project / "zhishi" / "first.txt").write_text("identical evidence", encoding="utf-8")
        (project / "zhishi" / "second.txt").write_text("identical evidence", encoding="utf-8")
        prepare_scope(root, project, config, "zhishi")

        class FakeEmbedder:
            def __init__(self, *_args, **_kwargs):
                pass

            def encode(self, texts, **_kwargs):
                return np.asarray([[float(len(text)), 1.0, 0.0, 0.0] for text in texts], dtype=np.float32)

        fake_module = SimpleNamespace(SentenceTransformer=FakeEmbedder)
        with (
            patch("workflow_runtime.index.embedding_status", return_value=(root / "model", None, "model-v1")),
            patch(
                "workflow_runtime.index.rag_runtime_status",
                return_value={
                    "embedding": {"available": True, "fingerprint": "model-v1"},
                    "reranker": {"available": False, "reason": "not installed"},
                },
            ),
            patch.dict(sys.modules, {"sentence_transformers": fake_module}),
        ):
            result = build_index(root, project, config, "zhishi", force_rebuild=True)
            search = search_index(root, project, config, "zhishi", "identical evidence", 3)
        self.assertEqual(result["chunk_count"], 1)
        self.assertEqual(result["occurrence_count"], 2)
        payload = json.loads((root / result["index_path"]).read_text(encoding="utf-8"))
        self.assertEqual(payload["chunks"][0]["occurrence_count"], 2)
        self.assertEqual(len(payload["chunks"][0]["occurrences"]), 2)
        self.assertEqual(search["results"][0]["occurrence_count"], 2)
        self.assertIn("同时见于", search["results"][0]["source_note"])

    def test_interrupted_embedding_resumes_after_last_completed_batch(self) -> None:
        import numpy as np

        root, project, config = self.make_project()
        config["rag"]["embedding_batch_size"] = 1
        for index in range(3):
            (project / "zhishi" / f"source-{index}.txt").write_text(f"unique evidence {index}", encoding="utf-8")
        prepare_scope(root, project, config, "zhishi")
        first_calls = 0

        class InterruptedEmbedder:
            def __init__(self, *_args, **_kwargs):
                pass

            def encode(self, texts, **_kwargs):
                nonlocal first_calls
                first_calls += 1
                if first_calls == 2:
                    raise KeyboardInterrupt()
                return np.ones((len(texts), 4), dtype=np.float32)

        with (
            patch("workflow_runtime.index.embedding_status", return_value=(root / "model", None, "model-v1")),
            patch.dict(sys.modules, {"sentence_transformers": SimpleNamespace(SentenceTransformer=InterruptedEmbedder)}),
        ):
            with self.assertRaises(KeyboardInterrupt):
                build_index(root, project, config, "zhishi", force_rebuild=True)
        self.assertEqual(first_calls, 2)

        resumed_calls = 0

        class ResumedEmbedder:
            def __init__(self, *_args, **_kwargs):
                pass

            def encode(self, texts, **_kwargs):
                nonlocal resumed_calls
                resumed_calls += 1
                return np.ones((len(texts), 4), dtype=np.float32)

        with (
            patch("workflow_runtime.index.embedding_status", return_value=(root / "model", None, "model-v1")),
            patch.dict(sys.modules, {"sentence_transformers": SimpleNamespace(SentenceTransformer=ResumedEmbedder)}),
        ):
            result = build_index(root, project, config, "zhishi", force_rebuild=True)
        self.assertEqual(resumed_calls, 2)
        self.assertEqual(result["embedding"]["resumed_count"], 1)

    def test_deleted_source_is_quarantined_from_active_index(self) -> None:
        root, project, config = self.make_project()
        source = project / "zhishi" / "temporary.txt"
        source.write_text("evidence that will be removed", encoding="utf-8")
        prepare_scope(root, project, config, "zhishi")
        build_index(root, project, config, "zhishi")
        source.unlink()
        prepare_scope(root, project, config, "zhishi")
        state = index_status(root, project, config, "zhishi")
        self.assertEqual(state["status"], "stale")
        self.assertEqual(len(state["quarantined_sources"]), 1)
        result = search_index(root, project, config, "zhishi", "removed", 3, allow_bm25_only=True)
        self.assertEqual(result["results"], [])

    def test_progress_jsonl_is_throttled_to_ten_percent_milestones(self) -> None:
        class FakeLogger:
            debug = False

            def __init__(self):
                self.events = []

            def event(self, event, **details):
                self.events.append((event, details))

        logger = FakeLogger()
        reporter = ProgressReporter(logger, console=False)
        for current in range(1, 101):
            reporter("embedding_progress", scope="zhishi", current=current, total=100, reused=0)
        self.assertEqual(len(logger.events), 11)
        self.assertEqual(logger.events[-1][1]["current"], 100)

    def test_prepare_rebuilds_stale_index_even_when_every_source_is_unchanged(self) -> None:
        root, project, config = self.make_project()
        (project / "zhishi" / "first.txt").write_text("first source", encoding="utf-8")
        prepare_scope(root, project, config, "zhishi")
        first = build_index(root, project, config, "zhishi")
        self.assertEqual(first["source_count"], 1)
        (project / "zhishi" / "second.txt").write_text("second source", encoding="utf-8")
        prepare_scope(root, project, config, "zhishi")
        self.assertEqual(index_status(root, project, config, "zhishi")["status"], "stale")
        args = SimpleNamespace(
            root=root,
            project="demo",
            scope="zhishi",
            approve_native_pdf=False,
            approve_quality=False,
            approve_mineru_low_memory=False,
            max_files=None,
            no_index=False,
            debug=False,
            progress=False,
        )
        with redirect_stdout(io.StringIO()):
            exit_code = command_prepare(args)
        self.assertEqual(exit_code, 0)
        state = index_status(root, project, config, "zhishi")
        self.assertEqual(state["status"], "current")
        self.assertEqual(state["active_source_count"], 2)

    def test_background_build_is_explicit_and_stop_sets_checkpoint_flag(self) -> None:
        root, project, _ = self.make_project()
        args = SimpleNamespace(
            root=root,
            project="demo",
            scope="zhishi",
            rebuild=True,
            restart=False,
            confirm_restart=False,
            background=True,
            background_worker=False,
            debug=False,
            progress=False,
        )
        process = SimpleNamespace(pid=4321)
        with patch("workflow_runtime.cli.subprocess.Popen", return_value=process) as popen:
            with redirect_stdout(io.StringIO()):
                exit_code = command_build_index(args)
        self.assertEqual(exit_code, 0)
        command = popen.call_args.args[0]
        self.assertIn("--background-worker", command)
        self.assertIn("--rebuild", command)

        checkpoint_path = project / ".rag" / "build" / "zhishi" / "checkpoint.json"
        checkpoint_path.parent.mkdir(parents=True)
        checkpoint_path.write_text(json.dumps({"stop_requested": False}), encoding="utf-8")
        stop_args = SimpleNamespace(root=root, project="demo", scope="zhishi")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(command_stop_index(stop_args), 0)
        checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        self.assertTrue(checkpoint["stop_requested"])

    def test_native_conversion_survives_mineru_operational_config_change(self) -> None:
        root, project, config = self.make_project()
        source = project / "zhishi" / "stable.txt"
        source.write_text("stable native content", encoding="utf-8")
        first = prepare_scope(root, project, config, "zhishi")
        self.assertEqual(first["converted"], ["zhishi/stable.txt"])
        mineru_dir = root / "mineru"
        mineru_dir.mkdir()
        (mineru_dir / "config.json").write_text(
            json.dumps({"upload_retries": 7, "split_pages": 100}),
            encoding="utf-8",
        )
        second = prepare_scope(root, project, config, "zhishi")
        self.assertEqual(second["unchanged"], ["zhishi/stable.txt"])
        self.assertEqual(second["converted"], [])

    def test_mineru_low_memory_mode_requires_explicit_confirmation(self) -> None:
        root, project, config = self.make_project()
        config["conversion"]["mineru_formula_enable"] = False
        source = project / "zhishi" / "scan.png"
        source.write_bytes(b"not parsed before approval")
        with patch.object(MinerUAdapter, "ready", new_callable=PropertyMock, return_value=True):
            result = prepare_scope(root, project, config, "zhishi")
        self.assertEqual(result["converted"], [])
        self.assertEqual(result["approval_required"][0]["path"], "zhishi/scan.png")
        self.assertIn("--approve-mineru-low-memory", result["approval_required"][0]["reason"])

    def test_mineru_content_list_adds_pdf_page_and_bbox(self) -> None:
        root, _, _ = self.make_project()
        content_list = root / "sample_content_list.json"
        content_list.write_text(
            json.dumps(
                [
                    {
                        "type": "text",
                        "text": "1843 年 6 月 19 日结婚。",
                        "page_idx": 1,
                        "bbox": [10, 20, 300, 80],
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        blocks = [
            Block(
                block_id="mineru-1",
                text="1843 年 6 月 19 日结婚。",
                heading="正文",
                locator={"line_start": 7, "line_end": 7},
            )
        ]
        _add_mineru_page_locators(blocks, content_list)
        self.assertEqual(
            blocks[0].locator,
            {
                "line_start": 7,
                "line_end": 7,
                "page_start": 2,
                "page_end": 2,
                "bbox": [10, 20, 300, 80],
            },
        )

    def test_mineru_api_configuration_and_result_conversion(self) -> None:
        root, _, config = self.make_project()
        mineru_dir = root / "mineru"
        mineru_dir.mkdir()
        (mineru_dir / "config.json").write_text(
            json.dumps(
                {
                    "enabled": True,
                    "strategy": "hybrid",
                    "env_file": "mineru/.env",
                    "token_env": "MINERU_API_TOKEN",
                }
            ),
            encoding="utf-8",
        )
        (mineru_dir / ".env").write_text("MINERU_API_TOKEN=test-token\n", encoding="utf-8")
        settings = load_mineru_settings(root, config["conversion"])
        self.assertEqual(settings["_token"], "test-token")

        source = root / "scan.png"
        source.write_bytes(b"fake-pdf")

        class FakeAdapter(MinerUApiAdapter):
            def _request_batch(self, path: Path, source_hash: str) -> tuple[str, str]:
                return "batch-1", "https://upload.invalid/file"

            def _upload(self, url: str, path: Path, source_ref: str) -> None:
                return None

            def _poll(self, batch_id: str, source_hash: str, source_ref: str) -> str:
                return "https://download.invalid/result.zip"

            def _download(self, url: str, destination: Path, source_ref: str) -> None:
                with zipfile.ZipFile(destination, "w") as archive:
                    archive.writestr("result/document.md", "# Heading\n\nParsed sentence.")
                    archive.writestr(
                        "result/document_content_list.json",
                        json.dumps([{"type": "text", "text": "Parsed sentence.", "page_idx": 2}]),
                    )

        adapter = FakeAdapter(root, config["conversion"])
        document = adapter.convert(source, sha256_file(source), source_ref="zhishi/scan.pdf")
        self.assertEqual(document.parser, "mineru-api")
        self.assertIn("Parsed sentence.", document.markdown)
        sentence = next(block for block in document.blocks if "Parsed sentence" in block.text)
        self.assertEqual(sentence.locator["page_start"], 3)
        self.assertFalse((root / ".runtime" / "mineru-api-tasks" / f"{sha256_file(source)}.json").exists())

    def test_mineru_api_batch_submission_is_resumable(self) -> None:
        root, _, config = self.make_project()
        mineru_dir = root / "mineru"
        mineru_dir.mkdir()
        (mineru_dir / "config.json").write_text(
            json.dumps({"env_file": "mineru/.env", "batch_size": 10}),
            encoding="utf-8",
        )
        (mineru_dir / ".env").write_text("MINERU_API_TOKEN=test-token\n", encoding="utf-8")
        sources = []
        for index in range(2):
            path = root / f"scan-{index}.png"
            path.write_bytes(f"file-{index}".encode())
            sources.append((path, sha256_file(path), f"zhishi/{path.name}"))

        class BatchAdapter(MinerUApiAdapter):
            calls = 0

            def _api(self, method: str, path: str, payload: dict | None = None) -> dict:
                self.calls += 1
                return {
                    "batch_id": "batch-shared",
                    "file_urls": [
                        {"data_id": source_hash, "url": f"https://upload.invalid/{source_hash}"}
                        for _, source_hash, _ in sources
                    ],
                }

            def _upload(self, url: str, path: Path, source_ref: str) -> None:
                return None

        adapter = BatchAdapter(root, config["conversion"])
        first = adapter.submit_many(sources)
        self.assertEqual(first, {"submitted": 2, "resumed": 0, "total": 2})
        second = adapter.submit_many(sources)
        self.assertEqual(second, {"submitted": 0, "resumed": 2, "total": 2})
        self.assertEqual(adapter.calls, 2)

    def test_mineru_upload_uses_only_content_length_for_presigned_url(self) -> None:
        root, _, config = self.make_project()
        mineru_dir = root / "mineru"
        mineru_dir.mkdir()
        (mineru_dir / "config.json").write_text("{}", encoding="utf-8")
        source = root / "scan.png"
        source.write_bytes(b"upload-body")
        response = MagicMock(ok=True)

        def fake_put(url: str, *, data: object, headers: dict, timeout: tuple[int, int]) -> MagicMock:
            self.assertEqual(url, "https://upload.invalid/file")
            self.assertEqual(headers, {"Content-Length": str(source.stat().st_size)})
            self.assertNotIn("Authorization", headers)
            self.assertNotIn("Content-Type", headers)
            self.assertEqual(data.read(), b"upload-body")
            self.assertEqual(timeout[0], 30)
            return response

        adapter = MinerUApiAdapter(root, config["conversion"])
        with patch("workflow_runtime.mineru_api.requests.put", side_effect=fake_put):
            adapter._upload("https://upload.invalid/file", source, "zhishi/scan.png")
        response.close.assert_called_once()

    def test_mineru_upload_retry_renews_url_and_isolates_failed_sources(self) -> None:
        root, _, config = self.make_project()
        mineru_dir = root / "mineru"
        mineru_dir.mkdir()
        (mineru_dir / "config.json").write_text(
            json.dumps({"upload_retries": 3, "retry_base_seconds": 1}),
            encoding="utf-8",
        )
        (mineru_dir / ".env").write_text("MINERU_API_TOKEN=test-token\n", encoding="utf-8")
        bad = root / "bad.png"
        good = root / "good.png"
        bad.write_bytes(b"bad")
        good.write_bytes(b"good")
        issued: list[str] = []

        class RetryAdapter(MinerUApiAdapter):
            def _request_batch(self, path: Path, source_hash: str) -> tuple[str, str]:
                issued.append(path.name)
                return f"batch-{len(issued)}", f"https://upload.invalid/{len(issued)}"

            def _upload(self, url: str, path: Path, source_ref: str) -> None:
                if path.name == "bad.png":
                    raise RuntimeError("connection reset")

        adapter = RetryAdapter(root, config["conversion"])
        sources = [
            (bad, sha256_file(bad), "zhishi/bad.png"),
            (good, sha256_file(good), "zhishi/good.png"),
        ]
        with patch("workflow_runtime.mineru_api.time.sleep"):
            result = adapter.submit_many(sources)
        self.assertEqual(issued, ["bad.png", "bad.png", "bad.png", "good.png"])
        self.assertEqual(result["submitted"], 1)
        self.assertEqual(result["failed"][0]["path"], "zhishi/bad.png")
        self.assertEqual(result["status"], "partial_failure")
        self.assertFalse(adapter._task_path(sha256_file(bad)).exists())
        self.assertTrue(adapter._task_path(sha256_file(good)).exists())

    def test_mineru_batch_preflight_defers_oversized_pdf_without_uploading(self) -> None:
        root, _, config = self.make_project()
        mineru_dir = root / "mineru"
        mineru_dir.mkdir()
        (mineru_dir / "config.json").write_text("{}", encoding="utf-8")
        source = root / "large.pdf"
        source.write_bytes(b"fake-large-pdf")

        class DeferredAdapter(MinerUApiAdapter):
            def _pdf_tool(self, arguments: list[str], timeout: int = 1800) -> dict:
                return {"page_count": 311, "size_bytes": source.stat().st_size}

            def _request_batch(self, path: Path, source_hash: str) -> tuple[str, str]:
                raise AssertionError("oversized PDF must not be uploaded before physical splitting")

        adapter = DeferredAdapter(root, config["conversion"])
        result = adapter.submit_many([(source, sha256_file(source), "zhishi/large.pdf")])
        self.assertEqual(result, {"submitted": 0, "resumed": 0, "total": 1, "deferred_split": 1})

    def test_mineru_split_merge_restores_original_page_numbers(self) -> None:
        root, _, config = self.make_project()
        mineru_dir = root / "mineru"
        mineru_dir.mkdir()
        (mineru_dir / "config.json").write_text("{}", encoding="utf-8")
        adapter = MinerUApiAdapter(root, config["conversion"])
        parts = [
            {"page_start": 1, "page_end": 150},
            {"page_start": 151, "page_end": 230},
        ]
        documents = [
            SimpleNamespace(
                markdown="first",
                blocks=[Block("a", "first sentence", None, {"page_start": 2, "page_end": 2})],
                warnings=[],
                quality="ok",
                parser_artifacts={},
            ),
            SimpleNamespace(
                markdown="second",
                blocks=[Block("b", "second sentence", None, {"page_start": 3, "page_end": 3})],
                warnings=[],
                quality="ok",
                parser_artifacts={},
            ),
        ]
        merged = adapter._merge_parts("source-hash", parts, documents)
        self.assertEqual(merged.parser, "mineru-api-split")
        self.assertEqual(merged.blocks[0].locator["page_start"], 2)
        self.assertEqual(merged.blocks[1].locator["page_start"], 153)
        self.assertIn("videoword pages 151-230", merged.markdown)

    def test_pdf_text_layer_sampling_routes_text_and_blank_pdf(self) -> None:
        try:
            import fitz
        except ImportError:
            self.skipTest("PyMuPDF is unavailable")
        root, _, _ = self.make_project()
        text_pdf = root / "text.pdf"
        document = fitz.open()
        page = document.new_page()
        page.insert_text((72, 72), "Extractable text " * 20)
        document.save(text_pdf)
        document.close()
        has_text, detail = pdf_has_text_layer(text_pdf)
        self.assertTrue(has_text)
        self.assertEqual(detail["usable_pages"], 1)

        blank_pdf = root / "blank.pdf"
        document = fitz.open()
        document.new_page()
        document.save(blank_pdf)
        document.close()
        has_text, _ = pdf_has_text_layer(blank_pdf)
        self.assertFalse(has_text)

    def test_freeform_input_becomes_one_narrative_section(self) -> None:
        root, project, config = self.make_project()
        (project / "input" / "brief.txt").write_text("文章题目\n\n按时间讲述这段历史。", encoding="utf-8")
        result = begin_run(root, project, config, "run-1", "mark")
        manifest = json.loads((project / result["manifest_path"].split("/", 2)[-1]).read_text(encoding="utf-8"))
        self.assertEqual(result["section_count"], 1)
        self.assertEqual(manifest["sections"][0]["type"], "叙事")
        self.assertEqual(manifest["sections"][0]["input_mode"], "freeform")
        self.assertTrue(check_run(root, project, config)["valid"])
        saved = save_section(root, project, config, 0, "生成的第一节。", ["word/demo/zhishi/source.pdf"], "keep")
        self.assertEqual(saved["current_section"], 1)
        state = json.loads((project / ".workflow-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["context"], "生成的第一节。")
        (project / "input" / "brief.txt").write_text("文章题目\n\n输入已变化。", encoding="utf-8")
        invalid = check_run(root, project, config)
        self.assertFalse(invalid["valid"])
        self.assertIn("selected input changed", invalid["changes"])

    def test_node_ten_maps_geng_context_to_exported_zhishi_variable(self) -> None:
        root, project, config = self.make_project()
        (project / "propmt" / "10_改写大模型.md").write_text("资料={{zhishi}}；正文={{text}}", encoding="utf-8")
        (project / "geng" / "examples.csv").write_text("title,body\n土埋眉毛,形容年纪很大\n", encoding="utf-8")
        prepare_scope(root, project, config, "geng")
        build_index(root, project, config, "geng")
        result = node_context(
            root,
            project,
            config,
            10,
            {"text": "他年纪很大。"},
            "年纪很大",
            ["geng"],
            3,
            True,
        )
        self.assertEqual(result["unresolved_variables"], [])
        self.assertIn("土埋眉毛", result["prompt"])

    def test_clean_and_cited_outputs_keep_required_markers(self) -> None:
        _, project, _ = self.make_project()
        spec = {
            "title": "测试稿",
            "unsupported_policy": "mark",
            "sections": [
                {
                    "heading": "正文",
                    "sentences": [
                        {"text": "有资料支持。", "status": "supported", "evidence_ids": ["e1"]},
                        {"text": "暂无资料。", "status": "unsupported", "evidence_ids": []},
                        {"text": "资料相互冲突。", "status": "conflict", "unique_winner": True, "evidence_ids": ["e1", "e2"]},
                    ],
                }
            ],
            "evidence": [
                {
                    "id": "e1",
                    "source_path": "word/demo/zhishi/source.pdf",
                    "locator": {"page_start": 3, "page_end": 3},
                    "trust_level": 4,
                    "parser_quality": "ok",
                    "excerpt": "这是用于测试的原文证据。",
                },
                {
                    "id": "e2",
                    "source_path": "word/demo/zhishi/source-2.pdf",
                    "locator": {"page_start": 4, "page_end": 4},
                    "trust_level": 3,
                    "parser_quality": "ok",
                    "excerpt": "这是另一条用于测试冲突状态的原文证据。",
                }
            ],
        }
        with patch("workflow_runtime.citations.shutil.which", return_value=None):
            result = render_outputs(spec, project / "output" / "run-1")
        final_dir = project / "output" / "run-1" / "fin"
        clean = (final_dir / "测试稿_clean.md").read_text(encoding="utf-8")
        cited = (final_dir / "测试稿_cited.md").read_text(encoding="utf-8")
        self.assertIn("暂无资料。【待确定】", clean)
        self.assertIn("资料相互冲突。【冲突】", clean)
        self.assertIn("有资料支持。[^e1]", cited)
        self.assertLess(cited.index("| e1 |"), cited.index("[^e1]:"))
        self.assertEqual(result["citation_count"], 2)
        self.assertTrue(all(Path(path).parent == final_dir for path in result["outputs"]))


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from workflow_runtime.config import initialize_project, load_config
from workflow_runtime.input_projects import sync_input_projects
from workflow_runtime.prepare import prepare_scope
from workflow_runtime.workflow import (
    begin_run,
    parse_sections_detailed,
    review_batch,
    rollback_run,
    stage_batch,
)


class WorkflowV2Test(unittest.TestCase):
    def make_root(self) -> Path:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / ".videoword-root").write_text("test\n", encoding="utf-8")
        return root

    def make_project(self, root: Path, name: str) -> tuple[Path, dict]:
        project = root / "word" / name
        initialize_project(project)
        return project, load_config(project)

    def test_inline_fields_are_repaired_deterministically(self) -> None:
        sections, warnings, errors = parse_sections_detailed(
            "title:\n第一节\nidea:\n正文直接拼接must:无\nnum:1000\ntype:叙事\nproblem:无"
        )
        self.assertEqual(errors, [])
        self.assertEqual(sections[0]["idea"], "正文直接拼接")
        self.assertEqual(sections[0]["must"], "")
        self.assertTrue(any(item["code"] == "inline_field_repaired" for item in warnings))

    def test_input_project_rename_and_delete_follow_associated_paths(self) -> None:
        root = self.make_root()
        project, config = self.make_project(root, "demo")
        source_dir = project / "input" / "old"
        source_dir.mkdir()
        (source_dir / "draft.txt").write_text("same content", encoding="utf-8")
        first = sync_input_projects(project, config)
        self.assertEqual(first["status"], "ok")
        for path in (
            project / "output" / "old",
            project / "logs" / "old",
            project / ".workflow-state",
            project / ".locks" / "runs",
        ):
            path.mkdir(parents=True, exist_ok=True)
        (project / ".workflow-state" / "old.json").write_text("{}", encoding="utf-8")
        (project / ".locks" / "runs" / "old.lock").write_text("{}", encoding="utf-8")
        source_dir.rename(project / "input" / "new")
        renamed = sync_input_projects(project, config)
        self.assertEqual(renamed["renamed"][0]["from"], "old")
        self.assertTrue((project / ".workflow-state" / "new.json").exists())
        self.assertFalse((project / ".workflow-state" / "old.json").exists())
        (project / "input" / "new" / "draft.txt").unlink()
        (project / "input" / "new").rmdir()
        deleted = sync_input_projects(project, config)
        self.assertEqual(deleted["deleted"][0]["input_project"], "new")
        self.assertFalse((project / ".workflow-state" / "new.json").exists())

    def test_shared_conversion_cache_reuses_and_removes_last_reference(self) -> None:
        root = self.make_root()
        first_project, first_config = self.make_project(root, "one")
        second_project, second_config = self.make_project(root, "two")
        first_source = first_project / "zhishi" / "same.txt"
        second_source = second_project / "zhishi" / "renamed.txt"
        first_source.write_text("identical knowledge", encoding="utf-8")
        second_source.write_text("identical knowledge", encoding="utf-8")
        prepare_scope(root, first_project, first_config, "zhishi")
        second = prepare_scope(root, second_project, second_config, "zhishi")
        self.assertEqual(second["reused_shared_cache"], ["zhishi/renamed.txt"])
        registry_path = root / ".runtime" / "document-cache" / "registry.json"
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        self.assertEqual(len(registry["objects"]), 1)
        first_source.unlink()
        prepare_scope(root, first_project, first_config, "zhishi")
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        self.assertEqual(len(registry["objects"]), 1)
        second_source.unlink()
        prepare_scope(root, second_project, second_config, "zhishi")
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        self.assertEqual(registry["objects"], {})

    def test_batch_b_feedback_c_discard_and_a_finish(self) -> None:
        root = self.make_root()
        project, config = self.make_project(root, "demo")
        input_dir = project / "input" / "article"
        input_dir.mkdir()
        (input_dir / "draft.txt").write_text(
            "title:第一节\nidea:写正文\nmust:无\nnum:1000\ntype:叙事\nproblem:旧要求",
            encoding="utf-8",
        )
        begin_run(root, project, config, "run-1", "mark", "article", "stepwise")
        stage_batch(root, project, config, "article", 0, "第一批", "第一批引用", [])
        repeat = review_batch(root, project, config, "article", "B：减少背景")
        self.assertTrue(repeat["retrieval_refresh_required"])
        normalized_path = project / "output" / "article" / "run-1" / "input.normalized.json"
        normalized = json.loads(normalized_path.read_text(encoding="utf-8"))
        self.assertIn("减少背景", normalized["sections"][0]["effective_problem"])
        self.assertLess(
            normalized["sections"][0]["effective_problem"].index("减少背景"),
            normalized["sections"][0]["effective_problem"].index("旧要求"),
        )
        second = stage_batch(root, project, config, "article", 0, "第二批", "第二批引用", [])
        candidate_dir = root / second["candidate"]["directory"]
        discarded = review_batch(root, project, config, "article", "C：改用原始材料")
        self.assertEqual(discarded["action"], "discard-repeat")
        self.assertFalse(candidate_dir.exists())
        stage_batch(root, project, config, "article", 0, "第三批", "第三批引用", [])
        with patch(
            "workflow_runtime.workflow.render_outputs",
            return_value={"outputs": [], "warnings": [], "citation_count": 0},
        ):
            finished = review_batch(root, project, config, "article", "A")
        self.assertEqual(finished["status"], "completed")
        combined = (
            project / "output" / "article" / "run-1" / "sections" / "0001_clean.md"
        ).read_text(encoding="utf-8")
        self.assertIn("第一批", combined)
        self.assertNotIn("第二批", combined)
        self.assertIn("第三批", combined)
        self.assertTrue((project / "output" / "article" / "latest.json").exists())
        final_dir = project / "output" / "article" / "run-1" / "fin"
        final_dir.mkdir()
        (final_dir / "final.md").write_text("final", encoding="utf-8")
        rollback_run(root, project, config, "article", 0)
        self.assertFalse((project / "output" / "article" / "latest.json").exists())
        self.assertFalse(final_dir.exists())


if __name__ == "__main__":
    unittest.main()

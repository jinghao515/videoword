from __future__ import annotations

import importlib.util
import tempfile
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).parents[1] / "logsclean" / "cleanuppro.py"
SPEC = importlib.util.spec_from_file_location("videoword_logscleanpro", MODULE_PATH)
assert SPEC and SPEC.loader
cleanup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cleanup)


class LogsCleanProTest(unittest.TestCase):
    def make_root(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / ".videoword-root").write_text("test\n", encoding="utf-8")
        project = root / "word" / "demo"
        for name in ("input", "output", "logs", ".workflow-state", ".locks", "zhishi", "geng"):
            (project / name).mkdir(parents=True, exist_ok=True)
        return root, project

    def test_article_a_ignores_lock_and_removes_only_selected_logs(self):
        root, project = self.make_root()
        selected = project / "logs" / "draft" / "run-1"
        other = project / "logs" / "other" / "run-2"
        selected.mkdir(parents=True)
        other.mkdir(parents=True)
        (project / ".locks" / "active.lock").write_text("locked", encoding="utf-8")

        result = cleanup.run(root, "demo/draft/A", False)

        self.assertEqual(result["status"], "completed")
        self.assertFalse(selected.parent.exists())
        self.assertTrue(other.exists())
        self.assertTrue((project / ".locks" / "active.lock").exists())

    def test_article_b_keeps_fin_and_latest_for_incomplete_unregistered_run(self):
        root, project = self.make_root()
        article_root = project / "output" / "draft"
        run_dir = article_root / "run-incomplete"
        fin_dir = run_dir / "fin"
        fin_dir.mkdir(parents=True)
        (fin_dir / "partial_clean.md").write_text("partial", encoding="utf-8")
        (run_dir / "batches").mkdir()
        (run_dir / "batches" / "candidate.txt").write_text("candidate", encoding="utf-8")
        (run_dir / "run-manifest.json").write_text("broken", encoding="utf-8")
        (article_root / "latest.json").write_text("not json", encoding="utf-8")
        state = project / ".workflow-state" / "draft.json"
        audit = project / ".workflow-state" / "audit" / "draft.jsonl"
        state.write_text("running", encoding="utf-8")
        audit.parent.mkdir()
        audit.write_text("audit", encoding="utf-8")
        (project / "logs" / "draft" / "run-incomplete").mkdir(parents=True)

        result = cleanup.run(root, "demo/draft/B", False)

        self.assertEqual(result["status"], "completed")
        self.assertEqual([path.name for path in run_dir.iterdir()], ["fin"])
        self.assertTrue((article_root / "latest.json").exists())
        self.assertTrue((fin_dir / "partial_clean.md").exists())
        self.assertFalse(state.exists())
        self.assertFalse(audit.exists())
        self.assertFalse((project / "logs" / "draft").exists())

    def test_project_b_cleans_all_outputs_without_registry(self):
        root, project = self.make_root()
        for article in ("one", "two"):
            run_dir = project / "output" / article / "run-1"
            (run_dir / "fin").mkdir(parents=True)
            (run_dir / "fin" / "result.txt").write_text(article, encoding="utf-8")
            (run_dir / "temporary.txt").write_text("temporary", encoding="utf-8")
        (project / ".workflow-state" / "one.json").write_text("running", encoding="utf-8")
        (project / "logs" / "one").mkdir()

        cleanup.run(root, "demo/B", False)

        for article in ("one", "two"):
            run_dir = project / "output" / article / "run-1"
            self.assertEqual([path.name for path in run_dir.iterdir()], ["fin"])
        self.assertEqual(list((project / ".workflow-state").iterdir()), [])
        self.assertEqual(list((project / "logs").iterdir()), [])

    def test_project_c_dry_run_then_deletes_without_archive_or_valid_registry(self):
        root, project = self.make_root()
        (project / ".input-projects.json").write_text("damaged", encoding="utf-8")
        (project / ".locks" / "active.lock").write_text("locked", encoding="utf-8")
        (project / "output" / "draft" / "partial.txt").mkdir(parents=True)

        preview = cleanup.run(root, "demo/C", True)

        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["targets"], [str(project.resolve())])
        self.assertTrue(project.exists())

        result = cleanup.run(root, "demo/C", False)

        self.assertEqual(result["status"], "completed")
        self.assertFalse(project.exists())
        self.assertFalse((root / "fin-archive" / "demo").exists())
        self.assertTrue(list((root / "logsclean" / "logs-pro" / "demo" / "_project").glob("*.json")))

    def test_target_cannot_escape_word_directory(self):
        root, _ = self.make_root()
        with self.assertRaises(cleanup.CleanupError):
            cleanup.run(root, "../C", True)


if __name__ == "__main__":
    unittest.main()

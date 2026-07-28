from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).parents[1] / "logsclean" / "cleanup.py"
SPEC = importlib.util.spec_from_file_location("videoword_logsclean", MODULE_PATH)
assert SPEC and SPEC.loader
cleanup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cleanup)


class LogsCleanTest(unittest.TestCase):
    def make_root(self, articles=("article",)):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / ".videoword-root").write_text("test\n", encoding="utf-8")
        project = root / "word" / "demo"
        for name in ("input", "output", "logs", ".workflow-state", ".locks", "zhishi", "geng"):
            (project / name).mkdir(parents=True, exist_ok=True)
        registry = {"schema_version": 1, "projects": {name: {"source_name": f"{name}.txt"} for name in articles}}
        self.write_json(project / ".input-projects.json", registry)
        cache = root / ".runtime" / "document-cache"
        (cache / "objects").mkdir(parents=True)
        self.write_json(cache / "registry.json", {"schema_version": 1, "objects": {}, "refs": {}})
        return root, project

    @staticmethod
    def write_json(path: Path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def make_completed(self, root: Path, project: Path, article="article", run_id="run-1"):
        run_dir = project / "output" / article / run_id
        final_dir = run_dir / "fin"
        final_dir.mkdir(parents=True)
        for suffix in cleanup.FINAL_SUFFIXES:
            (final_dir / f"final{suffix}").write_bytes((suffix + article).encode())
        (run_dir / "batches").mkdir()
        (run_dir / "batches" / "candidate.txt").write_text("candidate", encoding="utf-8")
        (run_dir / "run-manifest.json").write_text("{}", encoding="utf-8")
        outputs = [path.relative_to(root).as_posix() for path in cleanup.final_files(final_dir)]
        self.write_json(project / "output" / article / "latest.json", {
            "run_id": run_id, "output_dir": run_dir.relative_to(root).as_posix(), "outputs": outputs,
        })
        self.write_json(project / ".workflow-state" / f"{article}.json", {
            "status": "completed", "pending_candidate": None, "run_id": run_id,
        })
        return run_dir

    def test_article_a_removes_only_article_logs(self):
        root, project = self.make_root()
        article_logs = project / "logs" / "article" / "run-1"
        project_logs = project / "logs" / "project-run"
        article_logs.mkdir(parents=True)
        project_logs.mkdir()
        result = cleanup.run(root, "demo/article/A", False)
        self.assertEqual(result["status"], "completed")
        self.assertFalse((project / "logs" / "article").exists())
        self.assertTrue(project_logs.exists())

    def test_b_keeps_only_fin_and_latest_then_noops_on_a(self):
        root, project = self.make_root()
        run_dir = self.make_completed(root, project)
        cleanup.run(root, "demo/article/B", False)
        self.assertEqual([path.name for path in run_dir.iterdir()], ["fin"])
        self.assertTrue((project / "output" / "article" / "latest.json").exists())
        self.assertFalse((project / ".workflow-state" / "article.json").exists())
        self.assertEqual(cleanup.run(root, "demo/article/A", False)["status"], "noop")

    def test_upgrade_stops_when_recorded_a_conflicts_with_new_logs(self):
        root, project = self.make_root()
        self.make_completed(root, project)
        cleanup.run(root, "demo/article/A", False)
        (project / "logs" / "article" / "new-run").mkdir(parents=True)
        with self.assertRaises(cleanup.Blocked):
            cleanup.run(root, "demo/article/B", True)

    def test_project_b_stops_on_unregistered_output(self):
        root, project = self.make_root()
        self.make_completed(root, project)
        (project / "output" / "unknown-run").mkdir()
        with self.assertRaises(cleanup.Blocked):
            cleanup.run(root, "demo/B", True)

    def test_project_c_archives_and_releases_unshared_cache(self):
        root, project = self.make_root()
        self.make_completed(root, project)
        source = project / "zhishi" / "source.txt"
        source.write_text("source", encoding="utf-8")
        cache = root / ".runtime" / "document-cache"
        object_dir = cache / "objects" / "key-1"
        object_dir.mkdir()
        (object_dir / "markdown.md").write_text("cached", encoding="utf-8")
        self.write_json(cache / "registry.json", {
            "schema_version": 1,
            "objects": {"key-1": {"key": "key-1"}},
            "refs": {source.relative_to(root).as_posix(): {"key": "key-1"}},
        })
        result = cleanup.run(root, "demo/C", False)
        self.assertEqual(result["status"], "completed")
        self.assertFalse(project.exists())
        self.assertTrue((root / "fin-archive" / "demo" / "article" / "run-1" / "final_clean.docx").exists())
        registry = json.loads((cache / "registry.json").read_text(encoding="utf-8"))
        self.assertEqual(registry["refs"], {})
        self.assertEqual(registry["objects"], {})
        self.assertFalse(object_dir.exists())

        state_path = root / "logsclean" / "state" / "demo.json"
        state_path.unlink()
        preview = cleanup.run(root, "demo/C", True)
        self.assertEqual(preview["status"], "noop")
        self.assertFalse(state_path.exists())
        rebuilt = cleanup.run(root, "demo/article/A", False)
        self.assertEqual(rebuilt["status"], "noop")
        self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["project_level"], "C")


if __name__ == "__main__":
    unittest.main()

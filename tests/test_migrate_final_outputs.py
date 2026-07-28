from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).parents[1] / "scripts" / "migrate_final_outputs.py"
SPEC = importlib.util.spec_from_file_location("migrate_final_outputs", MODULE_PATH)
assert SPEC and SPEC.loader
migration = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(migration)


class MigrateFinalOutputsTest(unittest.TestCase):
    def test_migrates_verified_latest_outputs_to_fin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / "word" / "demo"
            run_dir = project / "output" / "article" / "run-1"
            run_dir.mkdir(parents=True)
            sources = []
            for suffix in migration.FINAL_SUFFIXES:
                source = run_dir / f"title{suffix}"
                source.write_bytes(suffix.encode())
                sources.append(source)
            latest_path = run_dir.parent / "latest.json"
            latest_path.write_text(json.dumps({
                "run_id": "run-1",
                "output_dir": run_dir.relative_to(root).as_posix(),
                "outputs": [path.relative_to(root).as_posix() for path in sources],
            }), encoding="utf-8")
            state_path = project / ".workflow-state" / "article.json"
            state_path.parent.mkdir()
            state_path.write_text(json.dumps({
                "status": "completed", "pending_candidate": None, "run_id": "run-1",
            }), encoding="utf-8")

            migration.migrate_latest(root, latest_path, False)

            latest = json.loads(latest_path.read_text(encoding="utf-8"))
            self.assertEqual(len(latest["outputs"]), 7)
            self.assertTrue(all("/fin/" in value for value in latest["outputs"]))
            self.assertTrue(all((root / value).is_file() for value in latest["outputs"]))
            self.assertFalse(any(source.exists() for source in sources))

    def test_migrates_historical_run_only_with_success_artifacts(self):
        with tempfile.TemporaryDirectory() as directory:
            run_dir = Path(directory) / "run-old"
            run_dir.mkdir()
            (run_dir / "run-manifest.json").write_text("{}", encoding="utf-8")
            (run_dir / "render-spec.json").write_text("{}", encoding="utf-8")
            for suffix in migration.FINAL_SUFFIXES:
                (run_dir / f"title{suffix}").write_bytes(suffix.encode())
            result = migration.migrate_historical_run(run_dir, False)
            self.assertEqual(result["status"], "migrated")
            self.assertEqual(len(list((run_dir / "fin").iterdir())), 7)


if __name__ == "__main__":
    unittest.main()

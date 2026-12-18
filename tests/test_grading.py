"""Offline grading and export must not require a model session or mutate a run."""
import copy
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from epistemic_mas.export import export_public_bundle
from epistemic_mas.grading import grade_record


class GradingTest(unittest.TestCase):
    def test_offline_modules_import_without_runtime_dependencies(self):
        check = """
import sys
from epistemic_mas.export import export_public_bundle
assert 'epistemic_mas.grading' not in sys.modules
from epistemic_mas.grading import grade_record
for name in ('epistemic_mas.three_role_runner', 'epistemic_mas.llm_client',
             'epistemic_mas.sandbox_exec', 'pandas', 'numpy'):
    assert name not in sys.modules, name
"""
        subprocess.run([sys.executable, "-B", "-S", "-c", check],
                       cwd=Path(__file__).resolve().parents[1], check=True)

    def test_grade_saved_spider_versions_without_writing_scores(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reference = root / "reference.json"
            reference.write_text(json.dumps({"gold_files": ["gold.csv"], "config": {}}))
            (root / "gold.csv").write_text("amount\n42\n")
            task = {"task_id": "fixture", "benchmark_domain": "spider2",
                    "expected_output_filename": "result.csv", "eval_ref": str(reference)}
            private = root / "private"
            versions = {}
            for version, amount in (("v1", 42), ("v2", 43)):
                path = private / "frozen_artifacts" / version / "result.csv"
                path.parent.mkdir(parents=True)
                path.write_text(f"amount\n{amount}\n")
                versions[version] = {
                    "exit_code": 0, "timed_out": False,
                    "outputs": {"result.csv": {"path": str(path.relative_to(private)),
                                               "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}},
                }
            record = {"task_id": "fixture", "benchmark_domain": "spider2", "submitted_version": "v1",
                      "deliverables_index": versions, "final_evaluation": {"strict_score": 0}}
            before = copy.deepcopy(record)
            saved = private / "private_run_record.json"
            saved.write_text(json.dumps(record))
            grades = grade_record(task, private, record)
            self.assertEqual(set(grades), {"version_evaluations", "final_evaluation"})
            self.assertEqual(grades["final_evaluation"]["strict_score"], 1)
            self.assertEqual(grades["version_evaluations"]["v2"]["strict_score"], 0)
            self.assertEqual(before, record)
            self.assertEqual(saved.read_bytes(), json.dumps(before).encode())
            with self.assertRaisesRegex(ValueError, "do not match"):
                grade_record({**task, "task_id": "other"}, private, record)
            path.write_text("amount\n999\n")
            with self.assertRaisesRegex(ValueError, "modified"):
                grade_record(task, private, record)

    @unittest.skipUnless(sys.platform == "darwin", "Requires the local macOS sandbox")
    def test_interaction_and_export_without_grading(self):
        from epistemic_mas.three_role_runner import ThreeRoleEpistemicRunner
        from tests.test_protocol import BUILD, PREFIX, READY, SUBMIT, WRITE, scripted

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            inputs = root / "inputs"
            inputs.mkdir()
            (inputs / "data.csv").write_text("amount\n42\n")
            task = {"task_id": "standalone", "input_dir": str(inputs), "question": "Copy the table.",
                    "benchmark_domain": "local", "expected_output_filename": "result.csv"}
            client = scripted(*PREFIX, WRITE, BUILD, READY, SUBMIT)
            private = root / "private"
            runner = ThreeRoleEpistemicRunner(task, private, client)
            with patch("epistemic_mas.grading.grade_record", side_effect=AssertionError("Early grading")):
                record = runner.run_to_completion(grade=False)
                self.assertEqual(record, json.loads((private / "private_run_record.json").read_text()))
                self.assertNotIn("final_evaluation", record)
                self.assertNotIn("version_evaluations", record)
                export_public_bundle(private, root / "audit", "example")
            self.assertEqual(json.loads((root / "audit/roles.json").read_text()), record["role_contracts"])
            count = client.complete.call_count
            expected = grade_record(task, private, record)
            self.assertEqual(runner.finalize_and_evaluate(), {**record, **expected})
            self.assertEqual(client.complete.call_count, count)

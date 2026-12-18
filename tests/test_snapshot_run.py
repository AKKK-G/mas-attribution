"""The execution entry point must not need a task pool, a grade or a label."""
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from epistemic_mas import snapshot_run as execution
from epistemic_mas.prompts import load_prompts
from epistemic_mas.tool_contracts import current_schemas, digest
from tests.test_protocol import BUILD, PREFIX, READY, SUBMIT, WRITE, scripted


class TestSnapshotRun(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.view = self.root / "audit"
        (self.view / "spec").mkdir(parents=True)
        (self.view / "spec/task_spec.txt").write_text("Copy data.csv into result.csv.")
        (self.view / "spec/README.md").write_text("Only the orchestrator sees this.")
        self.trace_id = "0123456789abcdef"
        files = ["spec/task_spec.txt", "spec/README.md"]
        trace = {"trace_id": self.trace_id, "steps": [{"visible_inputs": {"spec_files": files}}]}
        (self.view / "trajectory.json").write_text(json.dumps(trace))
        (self.view / "roles.json").write_text(json.dumps(load_prompts().contracts))
        (self.view / "tools.json").write_text(json.dumps(current_schemas()))
        (self.view / "workspace_versions").mkdir()
        self.versions = []
        for data in (b"amount\n42\n", b"amount\n999\n"):
            checksum = sha256(data).hexdigest()
            (self.view / "workspace_versions" / checksum).write_bytes(data)
            self.versions.append([{"name": "data.csv", "bytes": len(data), "sha256": checksum}])
        self.ledger()
        (self.root / "outputs.json").write_text(json.dumps({self.trace_id: "result.csv"}))
        self.enterContext(patch.object(execution, "EXPECTED_OUTPUTS", self.root / "outputs.json"))
        self.enterContext(patch.object(execution, "OUTPUTS", self.root / "outputs"))
        self.provider = self.enterContext(patch.object(execution, "deepseek"))
        self.enterContext(redirect_stdout(StringIO()))

    def ledger(self):
        data = {"initial_workspace_ref": digest(self.versions[0]),
                "workspaces": {digest(entries): entries for entries in self.versions}}
        (self.view / "tool_events.json").write_text(json.dumps(data))

    def execute(self, *, dry=True):
        return execution.run(self.view, dry_run=dry, save=True, model="deepseek-flash", max_calls=10)

    def test_dry_run_is_offline_and_disposable(self):
        self.assertEqual(self.execute(), 0)
        self.provider.assert_not_called()
        self.assertFalse((self.root / "outputs").exists())

    def test_paths_are_not_taken_from_unchecked_asset_names(self):
        for name in ("../escape.csv", "/bad.csv", "sub/../../escape.csv", "dir\\escape"):
            with self.subTest(name=name):
                self.versions[0][0]["name"] = name
                self.ledger()
                with self.assertRaises(ValueError):
                    self.execute()
        self.provider.assert_not_called()

    def test_output_must_be_in_the_public_specification(self):
        (self.view / "spec/task_spec.txt").write_text("Copy data.csv.")
        with self.assertRaises(ValueError):
            self.execute()
        self.provider.assert_not_called()

    @unittest.skipUnless(sys.platform == "darwin", "Requires the verified macOS sandbox")
    def test_new_submission_uses_initial_material_and_no_grader(self):
        self.provider.return_value = scripted(*PREFIX, WRITE, BUILD, READY, SUBMIT)
        self.assertEqual(self.execute(dry=False), 0)
        run, = (self.root / "outputs/runs").iterdir()
        self.assertNotEqual(run.name, self.trace_id)
        record = json.loads((run / "private/private_run_record.json").read_text())
        self.assertNotIn("final_evaluation", record)
        result = record["deliverables_index"][record["submitted_version"]]["outputs"]["result.csv"]
        self.assertEqual((run / "audit" / result["path"]).read_bytes(), b"amount\n42\n")
        self.assertEqual((run / "audit/spec/README.md").read_text(), "Only the orchestrator sees this.")
        self.provider.assert_called_once_with("deepseek-flash", run / "private/requests", 10)

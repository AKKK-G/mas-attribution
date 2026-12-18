"""Offline checks for portable audit evidence and label separation."""
from contextlib import redirect_stdout
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from research.auditors import _packet
from research.cli import main
from research.critical import CRITERION
from research.datasets import SCHEMA, STEP_UNIT, compact, dataset_views, describe, sha256
from research.storage import load, save


class FrozenDatasetTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.public = self.root / "datasets/example/public"
        self.tid = "a" * 16
        self.view = self.public / "runs" / self.tid / "audit"
        self.view.mkdir(parents=True)
        self.trace = dict(trace_id=self.tid, step_unit=STEP_UNIT, steps=[
            dict(step_id=1, assignment_id=1, turn_id=1, agent="orchestrator",
                 visible_inputs={}, output={"action_type": "submit"})])
        save(self.view / "trajectory.json", self.trace)
        save(self.view / "roles.json", {"orchestrator": {"system_prompt": "frozen"}})
        self.manifest = self.public / "manifest.json"
        self.record()

    def record(self):
        packet = _packet(self.view, self.trace["steps"])
        data = compact(dict(trace_id=self.tid, trace=packet)) + b"\n"
        (self.public / "trajectories.jsonl").write_bytes(data)
        item = dict(input_sha256=hashlib.sha256(compact(packet)).hexdigest(), files=describe(self.view))
        save(self.manifest, dict(schema=SCHEMA, dataset="example", step_unit=STEP_UNIT, criterion=CRITERION,
             trace_ids=[self.tid], traces={self.tid: item}, trajectories_sha256=hashlib.sha256(data).hexdigest()))

    def test_cli_reads_only_public_data_and_records_fingerprint(self):
        with patch("research.cli.OUTPUTS", self.root), patch("scripts.score_snapshot.score", side_effect=AssertionError), \
                patch("research.providers.audit_deepseek", side_effect=AssertionError), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["audit", "--dataset", "example", "--save"]), 0)
        meta = load(next((self.root / "evaluations").glob("*/manifest.json")))
        self.assertEqual(meta["trace_ids"], [self.tid])
        self.assertEqual(meta["dataset"], dict(name="example", manifest_sha256=sha256(self.manifest)))
        self.assertFalse((self.root / "labels").exists())

    def test_invalid_selection_or_modified_evidence_fails_before_audit(self):
        for name, ids in [("../example", None), ("example", ["b" * 16]), ("example", ["../bad"])]:
            with self.assertRaises(ValueError), dataset_views(self.root, name, ids):
                self.fail()
        with dataset_views(self.root, "example", [self.tid, self.tid]) as (views, _):
            self.assertEqual(views, {self.tid: self.view})
        (self.view / "roles.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "Frozen files"), dataset_views(self.root, "example"):
            self.fail()

    def test_input_hash_and_external_links(self):
        meta = load(self.manifest)
        meta["traces"][self.tid]["input_sha256"] = "0" * 64
        save(self.manifest, meta)
        with self.assertRaisesRegex(ValueError, "input mismatch"), dataset_views(self.root, "example"):
            self.fail()
        (self.view / "alias").symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "Unsafe"), dataset_views(self.root, "example"):
            self.fail()

    def test_changed_jsonl_is_rejected_before_prediction(self):
        (self.public / "trajectories.jsonl").write_text("{}\n")
        with patch("research.cli.OUTPUTS", self.root), patch("research.evaluation.run_audits") as calls:
            with self.assertRaisesRegex(ValueError, "Frozen trajectories"):
                main(["audit", "--dataset", "example", "--methods", "two_stage"])
            calls.assert_not_called()

    def test_recorded_spec_alias_on_case_sensitive_or_insensitive_volumes(self):
        (self.view / "spec").mkdir()
        (self.view / "spec/README.txt").write_bytes(b"test\r\n")
        self.trace["steps"][0]["visible_inputs"]["spec_files"] = ["spec/README.txt", "spec/ReadME.txt"]
        save(self.view / "trajectory.json", self.trace)
        self.record()
        meta = load(self.manifest)
        item = meta["traces"][self.tid]
        item["spec_aliases"] = {"spec/ReadME.txt": "spec/README.txt"}
        packet = _packet(self.view, self.trace["steps"])
        packet["spec"]["spec/ReadME.txt"] = "test\r\n"
        item["input_sha256"] = hashlib.sha256(compact(packet)).hexdigest()
        save(self.manifest, meta)
        with dataset_views(self.root, "example") as (views, _):
            self.assertEqual(_packet(views[self.tid], self.trace["steps"]), packet)
        self.assertEqual(len(list((self.view / "spec").iterdir())), 1)

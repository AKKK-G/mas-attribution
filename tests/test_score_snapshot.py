"""Offline comparison against frozen references, kept separate from human annotations."""
import json
from pathlib import Path
import tempfile
import unittest

from research.critical import CRITERION
from research.datasets import SCHEMA, STEP_UNIT, sha256
from research.storage import save
from scripts.score_snapshot import score


class ScoreSnapshotTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dataset = root / "example"
        self.run = root / "evaluation"
        for directory in (self.dataset / "public", self.dataset / "private", self.run):
            directory.mkdir(parents=True)
        protocol = dict(criterion=CRITERION, step_unit=STEP_UNIT)
        ids = ["a", "b", "c"]
        origin = dict(layer="model", component="analyst", step=2, call_index=0)
        refs = [dict(protocol, trace_id=tid, review_label=origin, ground_truth_label=None,
                     injection_label=None if tid == "b" else dict(origin, step=1)) for tid in ids]
        self.labels = self.dataset / "private/labels.jsonl"
        self.write_rows(self.labels, refs)
        meta = dict(protocol, dataset="example", schema=SCHEMA)
        public = self.dataset / "public/manifest.json"
        save(public, dict(meta, trace_ids=ids))
        save(self.dataset / "private/manifest.json",
             dict(meta, public_manifest_sha256=sha256(public), labels_sha256=sha256(self.labels)))
        self.audit = dict(protocol, methods=["all_at_once"], trace_ids=ids,
                          dataset=dict(name="example", manifest_sha256=sha256(public)))
        save(self.run / "manifest.json", self.audit)
        base = dict(protocol, method="all_at_once")
        self.rows = [
            dict(base, trace_id="a", status="answered", origin=dict(origin, layer="agent", call_index=1),
                 evidence=["step 2"]),
            dict(base, trace_id="b", status="abstained", origin=None, evidence=[]),
            dict(base, trace_id="c", status="error", error="timeout"),
        ]
        self.predictions = self.run / "predictions.jsonl"
        self.write_rows(self.predictions, self.rows)

    @staticmethod
    def write_rows(path, rows):
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def test_independent_references_and_error_denominators(self):
        result = score(self.run, self.dataset)["methods"]["all_at_once"]
        self.assertEqual(set(result), {"review_label", "injection_label"})
        review, injection = result["review_label"], result["injection_label"]
        self.assertEqual((review["n"], review["abstained"], review["errors"]), (3, 1, 1))
        self.assertEqual(review["origin_accuracy"], 1 / 3)
        self.assertEqual(review["origin_accuracy_when_answered"], 1.0)
        self.assertEqual(review["exact_event_accuracy"], 0.0)
        self.assertEqual((injection["n"], injection["errors"], injection["origin_accuracy"]), (2, 1, 0.0))

    def test_natural_only_subset_has_no_injection_denominator(self):
        save(self.run / "manifest.json", dict(self.audit, trace_ids=["b"]))
        self.write_rows(self.predictions, [self.rows[1]])
        result = score(self.run, self.dataset)["methods"]["all_at_once"]
        self.assertEqual(result["injection_label"], {"n": 0})
        self.assertEqual(result["review_label"]["n"], 1)

    def test_missing_duplicate_and_mixed_protocol_are_rejected(self):
        for rows in (self.rows[:-1], self.rows + self.rows[:1], [dict(self.rows[0], step_unit="other")]):
            self.write_rows(self.predictions, rows)
            with self.assertRaises(ValueError):
                score(self.run, self.dataset)

    def test_wrong_snapshot_and_modified_labels_are_rejected(self):
        save(self.run / "manifest.json", dict(self.audit, dataset=None))
        with self.assertRaisesRegex(ValueError, "do not match"):
            score(self.run, self.dataset)
        save(self.run / "manifest.json", self.audit)
        self.labels.write_text("", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "do not match"):
            score(self.run, self.dataset)

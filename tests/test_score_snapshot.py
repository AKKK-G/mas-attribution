"""Offline comparison against frozen references, kept separate from human annotations."""
import json
from pathlib import Path
import tempfile
import unittest

from epistemic_mas.decision_steps import RAW_UNIT
from research.analysis import analyze, metrics
from research.critical import CRITERION
from research.datasets import SCHEMA, STEP_UNIT, sha256
from research.storage import save
from scripts.score_snapshot import score


SEARCH = {
    "binary_search": dict(prompt_version="v13", policy="window_v1"),
    "binary_search_full_context": dict(prompt_version="v13", policy="full_context_v1"),
}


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

    def test_mixed_versions_compare_each_method_to_its_own_reference_coordinate(self):
        for version in ("v12", "v13", "v14", "v15", "v16"):
            with self.subTest(version=version):
                self._check_mixed_versions(version)

    def _check_mixed_versions(self, version):
        labels = [json.loads(line) for line in self.labels.read_text().splitlines()]
        legacy = dict(layer="model", component="analyst", step=2, call_index=None)
        labels[0].update(review_label=legacy, review_event_id=4,
                         injection_label=dict(legacy, call_index=2), injection_position={"event_id": 5})
        self.write_rows(self.labels, labels)
        private = self.labels.parent / "manifest.json"
        save(private, dict(json.loads(private.read_text()), labels_sha256=sha256(self.labels)))
        methods = ["all_at_once", "two_stage", "step_by_step"]
        save(self.run / "manifest.json",
             dict(self.audit, trace_ids=["a"], methods=methods, prompt_version="v9",
                  all_at_once=dict(prompt_version=version), two_stage=dict(prompt_version=version, policy="flat_events_v6")))
        origin = dict(layer="agent", component="analyst", step=2, event_id=4)
        local = dict(candidates=[dict(origin, evidence=["step 2"], violation="Invalid request.")])
        base = self.rows[0]
        rows = [dict(base, origin=dict(origin, event_id=5)),
                dict(base, method="two_stage", origin=origin, stage_reports=[local]),
                dict(base, method="step_by_step", origin=legacy)]
        self.write_rows(self.predictions, rows)
        before = self.labels.read_bytes(), self.predictions.read_bytes()
        scored = score(self.run, self.dataset)["methods"]
        for method, review, injection in zip(methods, [0, 1, 1], [1, 0, 0]):
            self.assertEqual(scored[method]["review_label"]["origin_accuracy"], 1)
            self.assertEqual(scored[method]["review_label"]["exact_event_accuracy"], review)
            self.assertEqual(scored[method]["injection_label"]["exact_event_accuracy"], injection)
        self.assertEqual(before, (self.labels.read_bytes(), self.predictions.read_bytes()))

        for invalid in (legacy, dict(origin, call_index=None), dict(origin, event_id=True),
                        dict(origin, event_id=0), dict(origin, layer="environment"),
                        dict(origin, layer="harness", event_id=None)):
            self.write_rows(self.predictions, [dict(rows[0], origin=invalid), *rows[1:]])
            with self.subTest(origin=invalid), self.assertRaises(ValueError):
                score(self.run, self.dataset)
        self.write_rows(self.predictions, [rows[0], dict(rows[1], origin=rows[0]["origin"]), rows[2]])
        with self.assertRaisesRegex(ValueError, "outside the local error report"):
            score(self.run, self.dataset)

    def test_v13_rechecks_event_handoff_and_counts_empty_local_report_as_abstention(self):
        manifest = dict(self.audit, trace_ids=["a", "b"], methods=["two_stage"], prompt_version="v13")
        save(self.run / "manifest.json", manifest)
        origin = dict(layer="agent", component="analyst", step=2, event_id=4)
        local = dict(candidates=[dict(origin, evidence=["step 2"], violation="Invalid request.")])
        answered = dict(self.rows[0], method="two_stage", origin=origin, stage_reports=[local])
        empty = dict(self.rows[1], method="two_stage", stage_reports=[{"candidates": []}],
                     abstention_reason="no_local_candidates", explanation="No candidates.")
        self.write_rows(self.predictions, [answered, empty])
        stats = score(self.run, self.dataset)["methods"]["two_stage"]["review_label"]
        self.assertEqual((stats["answered"], stats["abstained"], stats["origin_accuracy"]), (1, 1, 0.5))
        self.write_rows(self.predictions, [dict(answered, origin=dict(origin, event_id=5)), empty])
        with self.assertRaisesRegex(ValueError, "outside the local error report"):
            score(self.run, self.dataset)
        save(self.run / "manifest.json", dict(manifest, two_stage={"policy": "flat_events_v5"}))
        with self.assertRaisesRegex(ValueError, "Incompatible prompt"):
            score(self.run, self.dataset)

    def _binary_row(self, method, event_id=2):
        origin = dict(layer="agent", component="analyst", step=2, event_id=event_id)
        rounds = [dict(left=[1, 2], right=[3, 3], half="left", read_calls=1),
                  dict(left=[1, 1], right=[2, 2], half="right", read_calls=0)]
        return dict(self.rows[0], method=method, origin=origin, explanation="Cause.",
                    search_step_ids=[1, 2, 3], selected_step=2, stage_reports=rounds,
                    read_calls=2, final_read_calls=1)

    def _confirmed_label(self, unit=STEP_UNIT):
        root = self.run.parent
        run = root / "runs/a"
        audit = run / "audit"
        audit.mkdir(parents=True)
        save(run / "summary.json", dict(step_unit=unit, domain="test", kind="natural"))
        log = audit / "tool_events.json"
        event = dict(agent="analyst", step_id=2, tool_name="sample_rows", artifacts=[])
        save(log, dict(schema_version=1, step_unit=unit, events=[
            dict(event, event_id=1, call_index=None, execution_status="rejected"),
            dict(event, event_id=2, call_index=0, execution_status="success"),
            dict(event, event_id=3, call_index=None, execution_status="rejected")]))
        save(audit / "task_public.json", dict(tool_events_sha256=sha256(log)))
        return dict(trace_id="a", criterion=CRITERION, step_unit=unit, status="confirmed",
                    origin=dict(layer="agent", component="analyst", step=2, call_index=0),
                    annotator="test", counterfactual="Repair.", explanation="Cause.",
                    earliest_reason="First.", evidence=["tool_events.json"])

    def test_binary_search_mixed_run_uses_event_ids_in_both_scorers(self):
        root = self.run.parent
        label = self._confirmed_label()
        refs = [json.loads(line) for line in self.labels.read_text().splitlines()]
        refs[0]["review_event_id"] = 2
        self.write_rows(self.labels, refs)
        private = self.labels.parent / "manifest.json"
        save(private, dict(json.loads(private.read_text()), labels_sha256=sha256(self.labels)))
        old = label["origin"]
        directory = root / "evaluations/mixed"
        directory.mkdir(parents=True)
        save(directory / "manifest.json", dict(self.audit, trace_ids=["a"], prompt_version="v9",
                                                methods=["step_by_step", *SEARCH], **SEARCH))
        predictions = [dict(self.rows[0], method="step_by_step", origin=old, explanation="Cause."),
                       self._binary_row("binary_search"), self._binary_row("binary_search_full_context", event_id=1)]
        self.write_rows(directory / "predictions.jsonl", predictions)
        frozen = score(directory, self.dataset)["methods"]
        human = analyze(root, "mixed", [label])[1]["methods"]
        for method, exact in (("step_by_step", 1), ("binary_search", 1), ("binary_search_full_context", 0)):
            for stats in (frozen[method]["review_label"], human[method]["all"]):
                self.assertEqual((stats["origin_accuracy"], stats["exact_event_accuracy"]), (1, exact))
        self.assertNotIn("event_id", old)
        predictions[1]["selected_step"] = 1
        self.write_rows(directory / "predictions.jsonl", predictions)
        with self.assertRaisesRegex(ValueError, "selected_step"):
            analyze(root, "mixed", [label])

    def test_binary_search_uses_recorded_legacy_step_ids(self):
        root = self.run.parent
        label = self._confirmed_label(RAW_UNIT)
        directory = root / "evaluations/legacy"
        directory.mkdir(parents=True)
        save(directory / "manifest.json", dict(self.audit, trace_ids=["a"], step_unit=RAW_UNIT,
                                                methods=list(SEARCH), **SEARCH))
        rows = []
        for method in SEARCH:
            row = dict(self._binary_row(method), step_unit=RAW_UNIT, search_step_ids=[1, 2, 7])
            row["stage_reports"][0]["right"] = [7, 7]
            rows.append(row)
        self.write_rows(directory / "predictions.jsonl", rows)
        human = analyze(root, "legacy", [label])[1]["methods"]
        for method in SEARCH:
            self.assertEqual(human[method]["all"]["origin_accuracy"], 1)

    def test_binary_search_accepts_all_prompt_revisions(self):
        for method, config in SEARCH.items():
            self.write_rows(self.predictions, [self._binary_row(method)])
            for version in ("v13", "v14", "v15", "v16"):
                with self.subTest(method=method, version=version):
                    manifest = dict(self.audit, methods=[method], trace_ids=["a"])
                    manifest[method] = dict(config, prompt_version=version)
                    save(self.run / "manifest.json", manifest)
                    self.assertEqual(score(self.run, self.dataset)["methods"][method]["review_label"]["n"], 1)

    def test_binary_search_replays_the_path_and_checks_the_final_step(self):
        for method in SEARCH:
            manifest = dict(self.audit, methods=[method], trace_ids=["a"], **SEARCH)
            save(self.run / "manifest.json", manifest)
            row = self._binary_row(method)
            first, last = row["stage_reports"]
            for bad in (
                    dict(row, search_step_ids=[True, 2, 3]), dict(row, search_step_ids=[1, 2, 4]),
                    dict(row, stage_reports=[dict(first, left=[True, 2]), last]),
                    dict(row, stage_reports=[first, dict(last, right=[2, 3])]),
                    dict(row, stage_reports=[first]), dict(row, stage_reports=[first, last, last]),
                    dict(row, stage_reports=[first, dict(last, half="left")]),
                    dict(row, selected_step=1), dict(row, selected_step=2.0),
                    dict(row, origin=dict(row["origin"], step=3)), dict(row, origin=self.rows[0]["origin"]),
                    dict(row, read_calls=1), dict(row, read_calls=121, final_read_calls=120),
                    dict(row, selected_step=3, status="abstained", origin=None, evidence=[])):
                with self.subTest(method=method, row=bad), self.assertRaises(ValueError):
                    self.write_rows(self.predictions, [bad])
                    score(self.run, self.dataset)
            other = next(name for name in SEARCH if name != method)
            save(self.run / "manifest.json", {**manifest, method: SEARCH[other]})
            self.write_rows(self.predictions, [row])
            with self.assertRaisesRegex(ValueError, "policy"):
                score(self.run, self.dataset)

    def test_binary_search_abstentions_and_failures_keep_their_denominator(self):
        for method in SEARCH:
            save(self.run / "manifest.json", dict(self.audit, methods=[method], **SEARCH))
            abstain = dict(self._binary_row(method), status="abstained", origin=None, evidence=[])
            for ids in ([], [1]):
                single = dict(abstain, trace_id="b", search_step_ids=ids, selected_step=1 if ids else None,
                              stage_reports=[], read_calls=0, final_read_calls=0)
                self.write_rows(self.predictions, [abstain, single, dict(self.rows[2], method=method)])
                stats = score(self.run, self.dataset)["methods"][method]["review_label"]
                self.assertEqual((stats["n"], stats["abstained"], stats["errors"]), (3, 2, 1))

    def test_missing_event_id_never_matches_an_explicit_null(self):
        origin = dict(layer="model", component="analyst", step=2, event_id=None)
        old = dict(layer="agent", component="analyst", step=2, call_index=None)
        rows = [dict(status="answered", origin=origin, gold=gold)
                for gold in (old, dict(old, event_id=4), dict(old, event_id=None))]
        self.assertEqual(metrics(rows)["origin_accuracy"], 1)
        self.assertEqual(metrics(rows)["exact_event_accuracy"], 1 / 3)

    def test_legacy_snapshot_can_still_score_a_final_verdict_without_stage_reports(self):
        save(self.run / "manifest.json", dict(self.audit, trace_ids=["a"], methods=["two_stage"],
                                               prompt_version="v11", two_stage=dict(policy="flat_events_v5")))
        self.write_rows(self.predictions, [dict(self.rows[0], method="two_stage")])
        stats = score(self.run, self.dataset)["methods"]["two_stage"]["review_label"]
        self.assertEqual((stats["origin_accuracy"], stats["exact_event_accuracy"]), (1, 0))

    def test_confirmed_labels_use_a_unique_public_event_for_exact_scoring(self):
        root = self.run.parent
        directory = root / "evaluations/run"
        directory.mkdir(parents=True)
        label = self._confirmed_label()
        old = label["origin"]
        for index, event_id, exact in [(0, 2, 1), (0, 1, 0), (None, 1, 0), (None, None, 0)]:
            label["origin"] = dict(old, call_index=index)
            origin = dict(layer="model", component="analyst", step=2, event_id=event_id)
            self.write_rows(directory / "predictions.jsonl", [dict(self.rows[0], origin=origin, explanation="Cause.")])
            for version in ("v12", "v13", "v14", "v15", "v16"):
                with self.subTest(version=version, index=index, event_id=event_id):
                    save(directory / "manifest.json", dict(self.audit, trace_ids=["a"], prompt_version=version))
                    _, result = analyze(root, "run", [label])
                    stats = result["methods"]["all_at_once"]["all"]
                    self.assertEqual((stats["origin_accuracy"], stats["exact_event_accuracy"]), (1, exact))
                    self.assertNotIn("event_id", label["origin"])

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

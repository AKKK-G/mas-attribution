"""Release-bound scoring, label selection and fixed evaluation denominators."""
from contextlib import nullcontext, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from research.cli import main, parser
from research.critical import CRITERION
from research.datasets import SCHEMA, STEP_UNIT, sha256
from research.storage import save
from scripts.score_benchmark import DATASET, evaluate
from scripts.score_snapshot import score


class ScoreBenchmarkTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dataset = self.root / "datasets" / DATASET
        self.run = self.root / "evaluation"
        for directory in (self.dataset / "public", self.dataset / "private", self.run):
            directory.mkdir(parents=True)
        self.protocol = dict(criterion=CRITERION, step_unit=STEP_UNIT)
        self.ids = ["revised", "uncertain", "new"]
        self.legacy = dict(layer="model", component="analyst", step=2, call_index=0)
        self.origin = dict(layer="agent", component="analyst", step=2, event_id=4)
        self.labels = self.dataset / "private/labels.jsonl"
        self.predictions = self.run / "predictions.jsonl"
        self.manifest = self.run / "manifest.json"
        self.public = self.dataset / "public/manifest.json"
        self.private = self.dataset / "private/manifest.json"
        refs = [
            dict(self.protocol, trace_id=tid, cohort="addition" if tid == "new" else "original",
                 review_label=self.legacy, review_event_id=5 if tid == "revised" else 4,
                 benchmark_label=self.legacy, benchmark_event_id=5 if tid == "revised" else 4,
                 candidate_label=dict(self.legacy, step=1) if tid == "revised" else self.legacy,
                 candidate_event_id={"revised": 3, "uncertain": 4, "new": 7}[tid],
                 injection_label=None, adjudicated_label=self.legacy if tid == "revised" else None,
                 adjudicated_event_id=4 if tid == "revised" else None)
            for tid in self.ids
        ]
        self.write_rows(self.labels, refs)
        self.rows = [dict(self.protocol, trace_id=tid, method="all_at_once", status="answered",
                          origin=self.origin, evidence=["step 2"]) for tid in self.ids]
        self.write_rows(self.predictions, self.rows)
        self.bind(DATASET)

    @staticmethod
    def write_rows(path, rows):
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")

    def bind(self, name):
        meta = dict(self.protocol, dataset=name, schema=SCHEMA)
        save(self.public, dict(meta, trace_ids=self.ids))
        private = dict(meta, public_manifest_sha256=sha256(self.public), labels_sha256=sha256(self.labels))
        if name in (DATASET, "mas-326-v2"):
            refs = [json.loads(line) for line in self.labels.read_text().splitlines()]
            added = sum(row["cohort"] == "addition" for row in refs)
            dual = sum(row["adjudicated_label"] is not None for row in refs)
            private["scopes"] = {"benchmark": len(refs), "all-candidates": len(refs), "dual": dual,
                                 "added": added, "legacy-316": added + dual}
        save(self.private, private)
        self.audit = dict(self.protocol, dataset=dict(name=name, manifest_sha256=sha256(self.public)),
                          trace_ids=self.ids, methods=["all_at_once"], prompt_version="v16" if name == DATASET else "v13")
        save(self.manifest, self.audit)

    def as_v2(self):
        self.bind("mas-326-v2")
        self.dataset = self.dataset.rename(self.dataset.with_name("mas-326-v2"))

    def cli_score(self, *args):
        with patch("research.cli.OUTPUTS", self.root), redirect_stdout(io.StringIO()) as stream:
            self.assertEqual(main(["score", str(self.run), *args]), 0)
        return json.loads(stream.getvalue())

    def test_scopes_distinguish_revised_uncertain_and_added_references(self):
        for scope, n, correct, reference in [
            ("benchmark", 3, 2, "benchmark_label"), ("dual", 1, 1, "adjudicated_label"),
            ("added", 1, 1, "benchmark_label"), ("all-candidates", 3, 1, "candidate_label"),
            ("legacy-316", 2, 1, "mixed"),
        ]:
            with self.subTest(scope=scope):
                report = self.cli_score("--scope", scope)
                self.assertEqual((report["scope"], report["reference"]), (scope, reference))
                if scope == "legacy-316":
                    self.assertEqual(report["reference_by_cohort"], {
                        "original": {"label": "adjudicated_label", "event_id": "adjudicated_event_id"},
                        "addition": {"label": "candidate_label", "event_id": "candidate_event_id"},
                    })
                self.assertEqual(report["primary_metric"], "exact_accuracy")
                result = report["methods"]["all_at_once"]
                self.assertEqual(result["outside_scope"], 3 - n)
                self.assertEqual(result["overall"]["n"], n)
                self.assertEqual(result["overall"]["exact_accuracy"], correct / n)
                self.assertEqual(result["overall"]["three_field_accuracy"], 2 / 3 if scope == "all-candidates" else 1)
                self.assertEqual(result["overall"]["by_layer"]["model"]["exact_correct"], correct)
                custom = evaluate(self.predictions, scope=scope, dataset=self.dataset)
                self.assertEqual(custom["overall"], result["overall"])
                self.assertEqual(custom["reference_by_cohort"], report["reference_by_cohort"])
        self.assertEqual(self.cli_score(), self.cli_score("--scope", "benchmark"))

    def test_v3_uses_the_frozen_benchmark_even_when_other_positions_exist(self):
        refs = [json.loads(line) for line in self.labels.read_text().splitlines()]
        refs[0]["review_event_id"] = 4
        self.write_rows(self.labels, refs)
        self.bind(DATASET)
        result = evaluate(self.predictions, dataset=self.dataset)
        self.assertEqual(result["reference"], "benchmark_label")
        self.assertEqual(result["reference_by_cohort"]["original"]["event_id"], "benchmark_event_id")
        self.assertEqual(result["overall"]["exact_correct"], 2)
        self.assertEqual(self.cli_score()["methods"]["all_at_once"]["overall"], result["overall"])

    def test_v3_missing_benchmark_never_falls_back_to_other_sources(self):
        refs = [json.loads(line) for line in self.labels.read_text().splitlines()]
        for field in ("benchmark_label", "benchmark_event_id"):
            bad = dict(refs[0])
            del bad[field]
            self.write_rows(self.labels, [bad, *refs[1:]])
            self.bind(DATASET)
            with self.subTest(field=field):
                with self.assertRaisesRegex(ValueError, f"Missing {field}"):
                    self.cli_score()
                with self.assertRaisesRegex(ValueError, f"Missing {field}"):
                    evaluate(self.predictions, dataset=self.dataset)
        refs[0]["benchmark_label"] = None
        self.write_rows(self.labels, refs)
        self.bind(DATASET)
        with self.assertRaisesRegex(ValueError, "Missing benchmark_label"):
            self.cli_score()

    def test_v3_scope_size_must_match_frozen_manifest(self):
        private = json.loads(self.private.read_text())
        private["scopes"]["dual"] += 1
        save(self.private, private)
        with self.assertRaisesRegex(ValueError, "Reference count"):
            self.cli_score("--scope", "dual")
        with self.assertRaisesRegex(ValueError, "Reference count"):
            evaluate(self.predictions, scope="dual", dataset=self.dataset)

    def test_v2_includes_ten_uncertain_reviews_and_restores_two_pre_revision_origins(self):
        labels, rows = [], []
        for i in range(326):
            tid = str(i)
            # 150 retained, 2 revised, 10 uncertain, and 164 additions.
            label = self.legacy if i < 150 else None
            event = 4 if i < 150 else None
            if i == 150:
                label, event = dict(self.legacy, step=3), 4
            elif i == 151:
                label, event = self.legacy, 5
            labels.append(dict(self.protocol, trace_id=tid, cohort="original" if i < 162 else "addition",
                               review_label=self.legacy, review_event_id=4,
                               adjudicated_label=label, adjudicated_event_id=event))
            rows.append(dict(self.rows[0], trace_id=tid))
        self.ids = [row["trace_id"] for row in rows]
        self.write_rows(self.labels, labels)
        self.write_rows(self.predictions, rows)
        self.as_v2()
        for scope, n, exact in [("benchmark", 326, 326), ("all-candidates", 326, 326),
                                ("dual", 152, 150), ("added", 164, 164), ("legacy-316", 316, 314)]:
            with self.subTest(scope=scope):
                report = self.cli_score(*([] if scope == "benchmark" else ["--scope", scope]))
                result = report["methods"]["all_at_once"]
                custom = evaluate(self.predictions, scope=scope, dataset=self.dataset)
                self.assertEqual(custom["overall"], result["overall"])
                self.assertEqual(result["outside_scope"], 326 - n)
                self.assertEqual((result["overall"]["n"], result["overall"]["exact_correct"]), (n, exact))
                self.assertEqual(result["overall"]["exact_accuracy"], exact / n)

    def test_missing_review_cannot_shrink_denominator_or_substitute_adjudication(self):
        labels = [json.loads(line) for line in self.labels.read_text().splitlines()]
        labels[0]["review_label"] = None
        self.write_rows(self.labels, labels)
        self.as_v2()
        with self.assertRaisesRegex(ValueError, "Missing review_label"):
            self.cli_score()

    def test_subset_preserves_scope_denominator_for_each_method(self):
        save(self.manifest, dict(self.audit, methods=["all_at_once", "last_agent"], trace_ids=["revised"]))
        self.write_rows(self.predictions, [dict(self.rows[0], origin=dict(self.origin, event_id=5)),
                                          dict(self.rows[0], method="last_agent", origin=self.legacy)])
        report = self.cli_score()
        self.assertEqual(report["selected"], 1)
        self.assertEqual(set(report["methods"]), {"all_at_once", "last_agent"})
        for result in report["methods"].values():
            self.assertEqual(result["overall"]["missing"], 2)
            self.assertEqual(result["overall"]["exact_accuracy"], 1 / 3)
            self.assertEqual(result["by_cohort"]["addition"]["answered"], 0)
        self.write_rows(self.predictions, self.rows[:1])
        with self.assertRaisesRegex(ValueError, "Missing predictions"):
            self.cli_score()

    def test_old_snapshot_retains_its_own_references_and_metric(self):
        name = "mas-162-v1"
        self.bind(name)
        self.dataset.rename(self.dataset.with_name(name))
        report = self.cli_score()
        self.assertEqual(report["primary_metric"], "origin_accuracy")
        self.assertEqual(set(report["methods"]["all_at_once"]), {"review_label", "injection_label"})
        with self.assertRaisesRegex(ValueError, "only available"):
            self.cli_score("--scope", "benchmark")

    def test_dataset_must_be_bound_and_hash_verified(self):
        for invalid in (None, {"name": "../other"}, {"name": "unknown"}, {"name": DATASET, "manifest_sha256": "x"}):
            save(self.manifest, dict(self.audit, dataset=invalid))
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.cli_score()
        save(self.manifest, self.audit)
        for file in (self.public, self.labels):
            before = file.read_bytes()
            file.write_bytes(before + b" ")
            with self.subTest(path=file), self.assertRaisesRegex(ValueError, "do not match"):
                self.cli_score()
            with self.assertRaisesRegex(ValueError, "do not match"):
                evaluate(self.predictions, dataset=self.dataset)
            file.write_bytes(before)

    def test_v16_validation_before_scoring_even_outside_scope(self):
        for bad in (dict(self.rows[1], origin=self.legacy), dict(self.rows[1], step_unit="other")):
            self.write_rows(self.predictions, [self.rows[0], bad, self.rows[2]])
            with self.assertRaises(ValueError):
                self.cli_score("--scope", "dual")
        policy = dict(prompt_version="v16", policy="window_v1")
        save(self.manifest, dict(self.audit, methods=["binary_search"], binary_search=policy, trace_ids=["revised"]))
        row = dict(self.rows[0], method="binary_search", search_step_ids=[1, 2], selected_step=2,
                   stage_reports=[dict(left=[1, 1], right=[2, 2], half="left", read_calls=0)],
                   read_calls=0, final_read_calls=0)
        self.write_rows(self.predictions, [row])
        with self.assertRaisesRegex(ValueError, "selected_step"):
            score(self.run, self.dataset)

    def test_custom_jsonl_handles_flat_and_nested_origins_and_statuses(self):
        self.write_rows(self.predictions, [dict(self.legacy, method="a", trace_id="revised"),
                                          dict(method="a", trace_id="new", origin=self.origin),
                                          dict(method="b", trace_id="revised", status="abstained"),
                                          dict(method="b", trace_id="new", status="error")])
        with self.assertRaisesRegex(ValueError, "--method"):
            evaluate(self.predictions, dataset=self.dataset)
        a = evaluate(self.predictions, method="a", dataset=self.dataset)["overall"]
        b = evaluate(self.predictions, method="b", dataset=self.dataset)["overall"]
        self.assertEqual(a["exact_accuracy"], 2 / 3)
        self.assertEqual((b["abstained"], b["errors"], b["exact_accuracy"]), (1, 1, 0))

    def test_custom_jsonl_rejects_invalid_coordinates_or_identifiers(self):
        row = dict(self.origin, trace_id="new")
        for rows in ([row, row], [dict(row, trace_id="unknown")], [dict(row, event_id=True)],
                     [dict(row, step_unit="other")], [dict(row, call_index=None)], [dict(row, event_id=0)],
                     [dict(row, layer="environment")]):
            self.write_rows(self.predictions, rows)
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                evaluate(self.predictions, dataset=self.dataset)
        self.write_rows(self.predictions, [dict(row, trace_id="uncertain")])
        with self.assertRaisesRegex(ValueError, "No in-scope predictions"):
            evaluate(self.predictions, scope="dual", dataset=self.dataset)

    def test_release_defaults_and_incompatible_manifest(self):
        for command in (["verify"], ["audit"], ["run", "--trace", "id"]):
            self.assertEqual(parser().parse_args(command).dataset, "mas-319-v3")
        for name in ("mas-326-v1", "mas-319-v2"):
            self.bind(name)
            with self.assertRaisesRegex(ValueError, "mas-319-v3"):
                self.cli_score()
            with self.assertRaisesRegex(ValueError, "mas-319-v3"):
                score(self.run, self.dataset)

    def test_run_accepts_each_release(self):
        for name in (DATASET, "mas-326-v2", "mas-162-v1"):
            args = [] if name == DATASET else ["--dataset", name]
            view = nullcontext(({"id": Path("view")}, {}))
            with patch("research.cli.dataset_views", return_value=view) as source, \
                    patch("epistemic_mas.snapshot_run.run", return_value=0):
                self.assertEqual(main(["run", "--trace", "id", "--dry-run", *args]), 0)
                self.assertEqual(source.call_args.args[1:], (name, ["id"]))

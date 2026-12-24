"""Offline checks for the saved two-pass protocol, budgets, and concise prompt selection."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from epistemic_mas.decision_steps import STEP_UNIT
from research.analysis import _check_three_field_verdict, analyze
from research.audit_protocol import (CONCISE_METHODS, TWO_STAGE, TWO_STAGE_STEP, TWO_STAGE_STEP_EARLY,
                                     TWO_STAGE_STEP_METHODS, TWO_STAGE_STEP_POLICY)
from research.critical import CRITERION
from research.evaluation import audit_request_budget, run_audits
from research.storage import load, save


class OfflineClient:
    provider = "offline"

    def __init__(self, model, path, budget):
        self.method = path.parent.name
        self.max_calls = budget
        self.call_count = 0
        self.usage = {}

    def complete(self, *, messages, **kwargs):
        if self.call_count >= self.max_calls:
            raise RuntimeError("Budget exhausted")
        self.call_count += 1
        packet = json.loads(messages[1]["content"])
        step = packet.get("current_step", 1)
        origin = dict(layer="model", component="analyst", step=step, event_id=None)
        if "current_step" in packet or self.method == TWO_STAGE and "local_error_report" not in packet:
            # Multiple independent deviations at one coordinate. The full scan
            # needs more requests than were reserved before collecting candidates.
            answer = dict(candidates=[dict(origin, violation=f"Mismatch {n}", evidence=[f"step {step}"])
                                      for n in range(5)])
        elif "candidate" in packet:
            answer = dict(critical=packet["candidate"]["step"] == 1, evidence=["step 1"], explanation="Repair.")
        else:
            answer = dict(origin=origin, evidence=["step 1"], explanation="Repair.")
        return {"content": json.dumps(answer)}


class StepwiseMetadataTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        steps = [dict(step_id=s, agent="analyst", assignment_id=1, turn_id=s) for s in (1, 2)]
        save(self.root / "trajectory.json", dict(step_unit=STEP_UNIT, steps=steps))
        run = self.root / "runs/case"
        run.mkdir(parents=True)
        save(run / "summary.json", dict(step_unit=STEP_UNIT, domain="test", kind="natural"))
        self.label = dict(trace_id="case", criterion=CRITERION, step_unit=STEP_UNIT, status="confirmed",
                          origin=dict(layer="agent", component="analyst", step=1, call_index=None),
                          annotator="test", counterfactual="Repair.", explanation="Cause.",
                          earliest_reason="First.", evidence=["trajectory.json"])

    def audit(self, methods, **options):
        with redirect_stdout(io.StringIO()):
            directory, errors = run_audits(self.root, ["case"], methods, model="offline", make_client=OfflineClient,
                                           profile="interaction", views={"case": self.root}, **options)
        if directory is None:
            self.assertEqual(errors, 0)
            return
        rows = [json.loads(line) for line in (directory / "predictions.jsonl").read_text().splitlines()]
        self.assertEqual(errors, 0, rows)
        return directory, load(directory / "manifest.json"), {r["method"]: r for r in rows}

    def test_concise_runs_share_the_original_scoring_protocol_and_preserve_explanations(self):
        directory, manifest, rows = self.audit(CONCISE_METHODS, persist=True, concise=True)
        self.assertEqual(manifest["prompt_style"], "concise")
        self.assertEqual(manifest["step_counts"], {"case": 2})
        scores = analyze(self.root, directory.name, [self.label])[1]["methods"]
        for method, row in rows.items():
            config = manifest[method]
            self.assertEqual(config["prompt_version"], "v16")
            self.assertEqual(config["prompt_style"], "concise")
            self.assertEqual(row["prompt_style"], "concise")
            self.assertEqual(row["explanation"], "Repair.")
            self.assertEqual(scores[method]["all"]["exact_event_accuracy"], 1)
            if method not in TWO_STAGE_STEP_METHODS:
                continue
            early = method == TWO_STAGE_STEP_EARLY
            self.assertEqual(config["policy"], TWO_STAGE_STEP_POLICY)
            self.assertIs(config["early_stop"], early)
            self.assertEqual((config["local_max_reads"], config["judge_max_reads"]), (0, 0))
            self.assertEqual(row["max_api_calls"], audit_request_budget(method, 2, 0, candidates=10))
            self.assertIs(row["stopped_early"], early)
            self.assertEqual(row["api_calls"], 7 if early else 12)
            logs = sorted((directory / "audit_calls" / method / "case").glob("*.json"))
            self.assertEqual(len(logs), row["api_calls"])
            self.assertTrue(all(load(log)["report_extracted"] for log in logs))
            self.assertEqual(json.loads(load(logs[2])["response"])["explanation"], "Repair.")
        self.assertGreater(rows[TWO_STAGE_STEP]["api_calls"], audit_request_budget(TWO_STAGE_STEP, 2, 0))

    def test_unchanged_default_and_offline_rejection_of_modified_archive(self):
        _, manifest, rows = self.audit([TWO_STAGE_STEP], persist=True)
        row, key = rows[TWO_STAGE_STEP], (TWO_STAGE_STEP, "case")
        for source in (manifest, manifest[TWO_STAGE_STEP], row):
            self.assertNotIn("prompt_style", source)
        _check_three_field_verdict(row, key, manifest=manifest)
        for changed in (dict(row, reviewed_steps=1, stage_reports=row["stage_reports"][:1]),
                        dict(row, critical_reports=row["critical_reports"][:-1]),
                        dict(row, origin=dict(row["origin"], step=2)), dict(row, prompt_style="concise")):
            with self.assertRaises(ValueError):
                _check_three_field_verdict(changed, key, manifest=manifest)
        manifest[TWO_STAGE_STEP]["early_stop"] = True
        with self.assertRaisesRegex(ValueError, "policy"):
            _check_three_field_verdict(row, key, manifest=manifest)

    def test_unsaved_runs_also_expand_the_budget_and_reject_unsupported_prompt_combinations(self):
        self.audit([TWO_STAGE_STEP], persist=False)
        with self.assertRaisesRegex(ValueError, "concise"):
            self.audit([TWO_STAGE_STEP, "step_by_step"], concise=True, persist=True)
        self.assertFalse((self.root / "evaluations").exists())

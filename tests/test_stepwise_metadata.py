"""Offline checks for the saved two-pass protocol, budgets, and concise prompt selection."""
import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from epistemic_mas.decision_steps import STEP_UNIT
from research.analysis import _check_three_field_verdict, analyze
from research.audit_protocol import (CONCISE_METHODS, MAX_READ_CALLS, STEP_JUDGE_READS, STEP_LOCAL_READS,
                                     STEP_MAX_READ_CALLS, TWO_STAGE, TWO_STAGE_STEP, TWO_STAGE_STEP_EARLY,
                                     TWO_STAGE_STEP_METHODS, TWO_STAGE_STEP_POLICY)
from research.critical import CRITERION
from research.evaluation import audit_request_budget, run_audits
from research.storage import load, save


class OfflineClient:
    provider = "offline"
    critical_step = 1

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
        elif self.method in TWO_STAGE_STEP_METHODS:
            target, = (c for c in packet["local_error_report"]["candidates"]
                       if c["candidate_id"] == packet["target_candidate_id"])
            answer = dict(critical=target["step"] == self.critical_step,
                          evidence=[f"step {target['step']}"], explanation="Repair.")
        else:
            answer = dict(origin=origin, evidence=["step 1"], explanation="Repair.")
        return {"content": json.dumps(answer)}


class StepwiseMetadataTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        steps = [dict(step_id=s, agent="analyst", assignment_id=1, turn_id=s) for s in (1, 2)]
        save(self.root / "trajectory.json", dict(step_unit=STEP_UNIT, steps=steps))
        save(self.root / "roles.json", {"analyst": {"system_prompt": "Report observed facts."}})
        run = self.root / "runs/case"
        run.mkdir(parents=True)
        save(run / "summary.json", dict(step_unit=STEP_UNIT, domain="test", kind="natural"))
        self.label = dict(trace_id="case", criterion=CRITERION, step_unit=STEP_UNIT, status="confirmed",
                          origin=dict(layer="agent", component="analyst", step=1, call_index=None),
                          annotator="test", counterfactual="Repair.", explanation="Cause.",
                          earliest_reason="First.", evidence=["trajectory.json"])

    def audit(self, methods, *, profile="interaction", make_client=OfflineClient, expected_errors=0, **options):
        with redirect_stdout(io.StringIO()):
            directory, errors = run_audits(self.root, ["case"], methods, model="offline", make_client=make_client,
                                           profile=profile, views={"case": self.root}, **options)
        if directory is None:
            self.assertEqual(errors, expected_errors)
            return
        rows = [json.loads(line) for line in (directory / "predictions.jsonl").read_text().splitlines()]
        self.assertEqual(errors, expected_errors, rows)
        self.assertEqual(len(rows), len({r["method"] for r in rows}))
        return directory, load(directory / "manifest.json"), {r["method"]: r for r in rows}

    def test_concise_runs_share_the_original_scoring_protocol_and_preserve_explanations(self):
        directory, manifest, rows = self.audit(CONCISE_METHODS, persist=True, concise=True)
        self.assertEqual(manifest["prompt_style"], "concise")
        self.assertEqual(manifest["step_counts"], {"case": 2})
        self.assertEqual(manifest["max_read_calls"], 0)
        self.assertEqual(manifest["max_read_calls_by_method"], dict.fromkeys(CONCISE_METHODS, 0))
        self.assertCountEqual(manifest["executed_methods"], set(CONCISE_METHODS) - {TWO_STAGE_STEP_EARLY})
        logs = sorted((directory / "audit_calls" / TWO_STAGE_STEP / "case").glob("*.json"))
        self.assertEqual(len(logs), 12)
        self.assertFalse((directory / "audit_calls" / TWO_STAGE_STEP_EARLY).exists())
        self.assertTrue(all(load(log)["report_extracted"] for log in logs))
        self.assertEqual(json.loads(load(logs[2])["response"])["explanation"], "Repair.")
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
            self.assertEqual(config["prompt_baseline"], "two_stage_step_by_step_v16_r3_120x2_concise")
            self.assertIs(config["early_stop"], early)
            self.assertEqual(config["max_read_calls"], 0)
            self.assertEqual((config["local_max_reads"], config["judge_max_reads"]), (0, 0))
            self.assertEqual(row["max_api_calls"], audit_request_budget(method, 2, 0, candidates=10))
            self.assertIs(row["stopped_early"], early)
            self.assertEqual(row["api_calls"], 7 if early else 12)
            self.assertEqual(row["request_records"], row["api_calls"])
            verdict_logs = logs[2:row["request_records"]]
            for i, (log, decision) in enumerate(zip(verdict_logs, row["critical_reports"], strict=True)):
                packet = json.loads(load(log)["request"]["messages"][1]["content"])
                self.assertEqual(decision["candidate_index"], i)
                self.assertEqual(packet["target_candidate_id"], i + 1)
                self.assertEqual(len(packet["local_error_report"]["candidates"]), 10)
                self.assertIs(decision["critical"], i < 5)
        self.assertGreater(rows[TWO_STAGE_STEP]["api_calls"], audit_request_budget(TWO_STAGE_STEP, 2, 0))

    def test_full_run_yields_both_results_with_exact_prefix_accounting(self):
        class MeteredClient(OfflineClient):
            def __init__(self, *args):
                super().__init__(*args)
                clients.append(self)
                self.requests = 0
                self.cache_hits = 0
                self.usage = {"network": {"total_tokens": 0}, "cache": {"total_tokens": 0}}

            def complete(self, **kwargs):
                answer = super().complete(**kwargs)
                self.requests += 1
                # Simulate two retries and a cache hit on each side of the cutoff.
                cached = self.requests in (4, 11)
                if cached:
                    self.call_count -= 1
                    self.cache_hits += 1
                elif self.requests in (3, 9):
                    self.call_count += 2
                self.usage["cache" if cached else "network"]["total_tokens"] += self.requests
                return answer

        for methods in ([TWO_STAGE_STEP], [TWO_STAGE_STEP_EARLY, TWO_STAGE_STEP]):
            with self.subTest(methods=methods):
                clients = []
                directory, manifest, rows = self.audit(methods, persist=True, make_client=MeteredClient)
                totals = load(directory / "usage_summary.json")
                actual = totals["actual"]
                self.assertEqual((actual["api_calls"], actual["total_tokens"], actual["local_cache_tokens"]),
                                 (14, 63, 15))
                self.assertEqual((actual["predictions"], actual["cache_hits"]), (1, 2))
                self.assertEqual(manifest[TWO_STAGE_STEP_EARLY]["derived_from"], TWO_STAGE_STEP)
                self.assertEqual(totals["methods"][TWO_STAGE_STEP_EARLY]["derived_from"], TWO_STAGE_STEP)
                self.assertCountEqual(manifest["methods"], TWO_STAGE_STEP_METHODS)
                self.assertEqual(manifest["executed_methods"], [TWO_STAGE_STEP])
                self.assertEqual([(c.method, c.requests) for c in clients], [(TWO_STAGE_STEP, 12)])
                full, early = rows[TWO_STAGE_STEP], rows[TWO_STAGE_STEP_EARLY]
                self.assertNotIn("derived_from", full)
                self.assertEqual(early["derived_from"], TWO_STAGE_STEP)
                for field in ("status", "origin", "explanation", "evidence", "stage_reports"):
                    self.assertEqual(early[field], full[field])
                self.assertEqual(early["critical_reports"], full["critical_reports"][:5])
                for row, records, attempts, network, cached in ((full, 12, 14, 63, 15), (early, 7, 8, 24, 4)):
                    cost = totals["methods"][row["method"]]
                    self.assertEqual((cost["request_records"], cost["api_calls"]), (records, attempts))
                    self.assertEqual((cost["total_tokens"], cost["local_cache_tokens"]), (network, cached))
                    self.assertEqual((row["request_records"], row["api_calls"]), (records, attempts))
                    self.assertEqual(row["usage"]["network"]["total_tokens"], network)
                    self.assertEqual(row["usage"]["cache"]["total_tokens"], cached)

    def test_unreached_cutoff_keeps_all_reviews_in_both_results(self):
        class NegativeClient(OfflineClient):
            critical_step = None

        for count, reason in ((12, "no_critical_candidates"), (0, "no_steps")):
            if not count:
                save(self.root / "trajectory.json", dict(step_unit=STEP_UNIT, steps=[]))
            _, _, rows = self.audit([TWO_STAGE_STEP], persist=True, make_client=NegativeClient)
            full, early = rows[TWO_STAGE_STEP], rows[TWO_STAGE_STEP_EARLY]
            self.assertEqual(early["critical_reports"], full["critical_reports"])
            for row in (full, early):
                self.assertEqual(row["abstention_reason"], reason)
                self.assertFalse(row["stopped_early"])
                self.assertEqual((row["request_records"], row["api_calls"]), (count, count))

    def test_early_only_runs_just_the_prefix(self):
        directory, manifest, rows = self.audit([TWO_STAGE_STEP_EARLY], persist=True)
        actual = load(directory / "usage_summary.json")["actual"]
        self.assertEqual((actual["api_calls"], actual["rows_without_network_tokens"]), (7, 1))
        self.assertEqual(manifest["methods"], [TWO_STAGE_STEP_EARLY])
        self.assertEqual(manifest["executed_methods"], [TWO_STAGE_STEP_EARLY])
        self.assertEqual(list(rows), [TWO_STAGE_STEP_EARLY])
        early = rows[TWO_STAGE_STEP_EARLY]
        self.assertNotIn("derived_from", early)
        self.assertEqual(early["api_calls"], 7)
        logs = directory / "audit_calls"
        self.assertEqual(len(list((logs / TWO_STAGE_STEP_EARLY / "case").glob("*.json"))), 7)
        self.assertFalse((logs / TWO_STAGE_STEP).exists())

    def test_failure_keeps_early_result_only_after_the_entire_positive_step(self):
        class FailingClient(OfflineClient):
            def complete(self, **kwargs):
                answer = super().complete(**kwargs)
                if self.call_count == failure:
                    raise RuntimeError("Simulated transport failure")
                return answer

        # Two local reviews, then five findings at the first positive step.
        for failure in (7, 8):
            with self.subTest(failure=failure):
                _, manifest, rows = self.audit([TWO_STAGE_STEP], persist=True, make_client=FailingClient,
                                               expected_errors=1)
                full, early = rows[TWO_STAGE_STEP], rows[TWO_STAGE_STEP_EARLY]
                self.assertEqual((full["status"], full["api_calls"]), ("error", failure))
                self.assertEqual(early["api_calls"], 7)
                self.assertEqual(early["status"], "error" if failure == 7 else "answered")
                if failure == 8:
                    self.assertEqual(early["request_records"], 7)
                    _check_three_field_verdict(early, (TWO_STAGE_STEP_EARLY, "case"), manifest=manifest)

    def test_mixed_run_uses_method_specific_budgets(self):
        self.assertEqual(MAX_READ_CALLS, 120)
        for profile in ("full", "trace"):
            _, manifest, rows = self.audit(CONCISE_METHODS, profile=profile, persist=True)
            self.assertEqual(manifest["max_read_calls"], STEP_MAX_READ_CALLS)
            self.assertEqual((manifest[TWO_STAGE]["local_max_reads"], manifest[TWO_STAGE]["judge_max_reads"]),
                             (60, 60))
            for method, row in rows.items():
                with self.subTest(profile=profile, method=method):
                    stepwise = method in TWO_STAGE_STEP_METHODS
                    limit = STEP_MAX_READ_CALLS if stepwise else MAX_READ_CALLS
                    self.assertEqual(manifest["max_read_calls_by_method"][method], limit)
                    expected_calls = audit_request_budget(method, 2, limit, candidates=10 if stepwise else 0)
                    self.assertEqual(row["max_api_calls"], expected_calls)
                    if stepwise:
                        config = manifest[method]
                        self.assertEqual(config["max_read_calls"], limit)
                        self.assertEqual((config["local_max_reads"], config["judge_max_reads"]),
                                         (STEP_LOCAL_READS, STEP_JUDGE_READS))
                        self.assertIs(config["transfer_unused_reads"], False)
                        self.assertIs(config["shared_reads_within_stage"], True)
                        self.assertEqual(config["prompt_baseline"], "two_stage_step_by_step_v16_r3_120x2")
                        self.assertIs(config["early_stop"], method == TWO_STAGE_STEP_EARLY)
                        _check_three_field_verdict(row, (method, "case"), manifest=manifest)

    def test_default_revision_and_offline_rejection_of_modified_archive(self):
        _, manifest, rows = self.audit([TWO_STAGE_STEP], persist=True)
        row, key = rows[TWO_STAGE_STEP], (TWO_STAGE_STEP, "case")
        self.assertEqual(manifest[TWO_STAGE_STEP]["policy"], "prefix_then_target_v2")
        self.assertEqual(manifest[TWO_STAGE_STEP]["prompt_baseline"], "two_stage_step_by_step_v16_r3_120x2")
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

    def test_replay_accepts_v1_archives_but_not_unknown_policies(self):
        # The request format changed in v2, but v1 stored the same zero-based
        # candidate indices and unnumbered first-stage reports.
        for concise in (False, True):
            _, manifest, rows = self.audit(TWO_STAGE_STEP_METHODS, persist=True, concise=concise)
            for method, row in rows.items():
                with self.subTest(method=method, concise=concise):
                    key = (method, "case")
                    config = manifest[method]
                    config["policy"] = "prefix_then_candidate_v1"
                    with self.assertRaisesRegex(ValueError, "baseline"):
                        _check_three_field_verdict(row, key, manifest=manifest)
                    config["prompt_baseline"] = "two_stage_step_by_step_v16" + ("_concise" if concise else "")
                    _check_three_field_verdict(row, key, manifest=manifest)
                    config["policy"] = "unknown"
                    with self.assertRaisesRegex(ValueError, "policy"):
                        _check_three_field_verdict(row, key, manifest=manifest)

    def test_replay_honors_each_archived_stage_limit(self):
        _, manifest, rows = self.audit(TWO_STAGE_STEP_METHODS, profile="full", persist=True)
        for policy, baseline, cap in (("prefix_then_candidate_v1", "two_stage_step_by_step_v16", 60),
                                      ("prefix_then_target_v2", "two_stage_step_by_step_v16_r2", 60),
                                      ("prefix_then_target_v2", "two_stage_step_by_step_v16_r2_120x2", 120),
                                      ("prefix_then_target_v2", "two_stage_step_by_step_v16_r3", 60),
                                      ("prefix_then_target_v2", "two_stage_step_by_step_v16_r3_120x2", 120)):
            archive = copy.deepcopy(manifest)
            for method in TWO_STAGE_STEP_METHODS:
                archive[method].update(policy=policy, prompt_baseline=baseline)
            if cap == 60:
                archive.pop("max_read_calls_by_method")
                archive["max_read_calls"] = 120
                for method in TWO_STAGE_STEP_METHODS:
                    config = archive[method]
                    config.pop("max_read_calls")
                    config.update(local_max_reads=60, judge_max_reads=60)
            for method, row in rows.items():
                key = (method, "case")
                with self.subTest(baseline=baseline, method=method):
                    tampered = copy.deepcopy(archive)
                    tampered[method]["local_max_reads"] = cap + 1
                    with self.assertRaisesRegex(ValueError, "budget"):
                        _check_three_field_verdict(row, key, manifest=tampered)
                    for local, judge in ((cap, cap), (cap + 1, 0), (0, cap + 1)):
                        saved = copy.deepcopy(row)
                        saved["stage_reports"][0]["read_calls"] = local
                        saved["critical_reports"][0]["read_calls"] = judge
                        saved.update(read_calls=local + judge, final_read_calls=judge)
                        if local == judge == cap:
                            _check_three_field_verdict(saved, key, manifest=archive)
                        else:
                            with self.assertRaises(ValueError):
                                _check_three_field_verdict(saved, key, manifest=archive)

    def test_unsaved_runs_also_expand_the_budget_and_reject_unsupported_prompt_combinations(self):
        self.audit([TWO_STAGE_STEP], persist=False)
        with self.assertRaisesRegex(ValueError, "concise"):
            self.audit([TWO_STAGE_STEP, "step_by_step"], concise=True, persist=True)
        self.assertFalse((self.root / "evaluations").exists())

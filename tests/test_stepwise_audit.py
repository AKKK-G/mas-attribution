"""Offline coverage of prefix evidence, independent critical reviews and safe stopping."""
import copy
import json
import unittest
from unittest.mock import Mock

from research.audit_protocol import (STEP_JUDGE_READS, STEP_LOCAL_READS, STEP_MAX_READ_CALLS, TWO_STAGE_STEP,
                                     TWO_STAGE_STEP_EARLY, TWO_STAGE_STEP_METHODS)
from research.auditors import predict
from research.stepwise import validate_stepwise
from research.storage import load, save
from tests import test_two_stage as fixture
from tests.test_audit_methods import note, reads
from tests.test_two_stage import CHANGE, MODEL, TOOL, finding, report


LATER = dict(TOOL, step=3, event_id=4)


def critical(value, evidence="S5 submitted.csv", explanation="judgment"):
    return note(critical=value, evidence=[evidence], explanation=explanation)


def payload(call):
    return json.loads(call["messages"][1]["content"])


class StepwiseTest(unittest.TestCase):
    def setUp(self):
        fixture.TwoStageTest.setUp(self)

    def audit(self, method, *replies, concise=False, profile="full", provider="offline"):
        client = Mock(provider=provider)
        client.complete.side_effect = replies
        result = predict(self.root, method, client, profile=profile, concise=concise)
        self.calls = [call.kwargs for call in client.complete.call_args_list]
        self.assertEqual(len(self.calls), len(replies))
        if result["stage_reports"]:
            client.reserve_candidates.assert_called_once_with(sum(len(r["candidates"]) for r in result["stage_reports"]))
        entry = dict(result, method=method, profile=profile)
        validate_stepwise(entry)
        return entry

    def test_same_inputs_and_independent_contexts_up_to_stopping_boundary(self):
        local = [report(MODEL), report(TOOL, CHANGE), report(LATER), report(), report()]
        verdicts = [critical(False, "S1"), critical(True, "S2 E2"), critical(False, "S2 data.csv"), critical(True, "S3")]
        full = self.audit(TWO_STAGE_STEP, *local, *verdicts)
        full_calls = self.calls
        early = self.audit(TWO_STAGE_STEP_EARLY, *local, *verdicts[:3])
        self.assertEqual(self.calls, full_calls[:-1])
        for entry in (full, early):
            self.assertEqual(entry["reviewed_steps"], 5)
            self.assertEqual(entry["origin"], TOOL)
            self.assertEqual(entry["explanation"], "judgment")
            self.assertEqual(entry["evidence"], ["S2 E2"])
            self.assertEqual([r["step"] for r in entry["stage_reports"]], [1, 2, 3, 4, 5])
            self.assertTrue(all(r["explanation"] == "judgment" for r in entry["critical_reports"]))
        self.assertEqual((full["stopped_early"], full["stop_step"]), (False, None))
        self.assertEqual((early["stopped_early"], early["stop_step"]), (True, 2))
        self.assertEqual(early["critical_reports"], full["critical_reports"][:3])
        for call in full_calls:
            self.assertEqual([m["role"] for m in call["messages"]], ["system", "user"])
            self.assertNotIn("NONPUBLIC", json.dumps(call))
        for sid, call in enumerate(full_calls[:5], 1):
            body = payload(call)
            self.assertEqual(set(body), {"current_step", "public_trace"})
            self.assertEqual(body["current_step"], sid)
            self.assertEqual([s["step_id"] for s in body["public_trace"]["steps"]], list(range(1, sid + 1)))
        complete = payload(full_calls[4])["public_trace"]
        findings = [dict(candidate_id=i, **finding(origin))
                    for i, origin in enumerate((MODEL, TOOL, CHANGE, LATER), 1)]
        # Both policies see even the later step-3 finding when judging step 1.
        # The target changes, but no prior verdict or stopping decision carries over.
        for i, call in enumerate(full_calls[5:], 1):
            self.assertEqual(payload(call), {"public_trace": complete,
                                             "local_error_report": {"candidates": findings},
                                             "target_candidate_id": i})
        self.assertEqual([r["candidate_index"] for r in full["critical_reports"]], [0, 1, 2, 3])
        self.assertEqual([r["candidate_index"] for r in early["critical_reports"]], [0, 1, 2])

    def test_concise_prompts_keep_evidence_handoffs_and_explanations(self):
        for method in TWO_STAGE_STEP_METHODS:
            replies = [report(MODEL), *[report()] * 4, critical(True, explanation="由初次决策引起。")]
            reference = self.audit(method, *replies)
            reference_calls = self.calls
            concise = self.audit(method, *replies, concise=True)
            self.assertEqual(concise, dict(reference, prompt_style="concise"))
            self.assertEqual(concise["explanation"], "由初次决策引起。")
            for original, short in zip(reference_calls, self.calls, strict=True):
                self.assertEqual(original["messages"][1:], short["messages"][1:])
                self.assertEqual(original["tools"], short["tools"])
                self.assertLess(len(short["messages"][0]["content"]), len(original["messages"][0]["content"]))

    def test_late_dispatch_and_read_versions_cannot_leak_to_prefix(self):
        ledger = load(self.root / "tool_events.json")
        ledger["events"][0].update(return_observed_at_step=5, tool_return=dict(step_id=4, report="LATE_REPLY"),
                                   delivery=dict(step_id=2, recipient="analyst", content={"probe_brief": "BRIEF"}))
        fixture.TwoStageTest.save_ledger(self, ledger)
        late = ledger["events"][-1]["environment_snapshot"]["workspace_ref"]
        result = self.audit(TWO_STAGE_STEP, reads(late, 1), report(), report(CHANGE), report(), report(),
                            report(), reads(late, 1), critical(True))
        self.assertEqual((result["read_calls"], result["final_read_calls"], result["changed_at_step"]), (2, 1, 2))
        first, denied, second, third, fourth, last, judge, observed = self.calls
        self.assertNotIn("BRIEF", json.dumps(first))
        self.assertIn("BRIEF", json.dumps(second))
        for call in (first, second, third, fourth):
            for marker in ("LATE_REPLY", late, self.artifact, "EXTRA_READ_PROSE"):
                self.assertNotIn(marker, json.dumps(call))
            self.assertEqual([t["function"]["name"] for t in call["tools"]], ["read_material"])
        self.assertFalse(json.loads(denied["messages"][-1]["content"])["ok"])
        self.assertIn("at most 119 tool", second["messages"][0]["content"])
        self.assertIn("at most 120 tool", judge["messages"][0]["content"])
        for call in (last, judge):
            self.assertIn("LATE_REPLY", json.dumps(call))
            self.assertIn(self.artifact, json.dumps(call))
        self.assertIn("SECOND_CHANGE", observed["messages"][-1]["content"])

    def test_separate_shared_read_caps_and_interaction_only(self):
        self.assertEqual((STEP_LOCAL_READS, STEP_JUDGE_READS, STEP_MAX_READ_CALLS), (120, 120, 240))
        row = self.audit(TWO_STAGE_STEP, reads(self.changed, STEP_LOCAL_READS), report(MODEL), report(TOOL),
                         report(), report(), report(), reads(self.changed, STEP_JUDGE_READS),
                         critical(False), critical(True))
        self.assertEqual((row["read_calls"], row["final_read_calls"]), (STEP_MAX_READ_CALLS, STEP_JUDGE_READS))
        self.assertEqual([i for i, call in enumerate(self.calls) if call["tools"]], [0, 6])
        for i in (0, 6):
            self.assertIn("at most 120 tool", self.calls[i]["messages"][0]["content"])

        # Unused first-pass reads cannot increase the second-pass cap, even in early stop mode.
        row = self.audit(TWO_STAGE_STEP_EARLY, report(MODEL), report(TOOL), report(LATER), report(), report(),
                         reads(self.changed, STEP_JUDGE_READS), critical(False), critical(True), concise=True)
        self.assertEqual((row["read_calls"], row["final_read_calls"]), (STEP_JUDGE_READS, STEP_JUDGE_READS))
        self.assertTrue(row["stopped_early"])
        self.assertFalse(self.calls[-1]["tools"])

        row = self.audit(TWO_STAGE_STEP_EARLY, report(MODEL), *[report()] * 4, critical(True), profile="interaction")
        self.assertEqual((row["read_calls"], row["stopped_early"]), (0, False))
        for call in self.calls:
            self.assertFalse(call["tools"])
            self.assertNotIn("tool_events", payload(call)["public_trace"])
        row["stage_reports"][0]["read_calls"] = row["read_calls"] = 1
        with self.assertRaises(ValueError):
            validate_stepwise(row)

    def test_equal_step_never_breaks_ties_by_event_id_or_candidate_order(self):
        other = dict(TOOL, event_id=3)
        for a, b in [(TOOL, other), (other, TOOL)]:
            with self.subTest(first=a):
                row = self.audit(TWO_STAGE_STEP_EARLY, report(), report(a, b), report(LATER), report(), report(),
                                 critical(True), critical(True))
                self.assertEqual(row["abstention_reason"], "ambiguous_earliest_step")
                self.assertEqual((row["origin"], row["evidence"]), (None, []))
                self.assertTrue(row["explanation"])
                self.assertEqual((row["stopped_early"], row["stop_step"]), (True, 2))

    def test_different_violations_at_one_position_merge_positive_evidence(self):
        findings = [finding(TOOL, violation=v) for v in ("missing row", "missing value")]
        row = self.audit(TWO_STAGE_STEP, report(), note(candidates=findings), *[report()] * 3,
                         critical(True, "row", "A"), critical(True, "value", "B"))
        self.assertEqual(row["stage_reports"][1]["candidates"], findings)
        numbered = [dict(c, candidate_id=i) for i, c in enumerate(findings, 1)]
        for i, call in enumerate(self.calls[5:], 1):
            body = payload(call)
            self.assertEqual(body["local_error_report"]["candidates"], numbered)
            self.assertEqual(body["target_candidate_id"], i)
        self.assertEqual(row["origin"], TOOL)
        self.assertEqual(row["evidence"], ["row", "value"])
        self.assertEqual(row["explanation"], "A\nB")

    def test_no_candidates_negative_reviews_and_empty_trajectories(self):
        for method in TWO_STAGE_STEP_METHODS:
            for code, replies in [
                    ("no_local_candidates", [report()] * 5),
                    ("no_critical_candidates", [report(MODEL), report(TOOL), *[report()] * 3,
                                                critical(False), critical(False)])]:
                row = self.audit(method, *replies)
                self.assertEqual(row["abstention_reason"], code)
                self.assertFalse(row["stopped_early"])
                self.assertTrue(row["explanation"])
        save(self.root / "trajectory.json", dict(step_unit="model_decision", steps=[]))
        self.assertEqual(self.audit(TWO_STAGE_STEP)["abstention_reason"], "no_steps")
        self.assertEqual(self.audit(TWO_STAGE_STEP_EARLY)["abstention_reason"], "no_steps")

    def test_reject_wrong_step_fabricated_position_and_invalid_critical_outputs(self):
        for replies in ([report(TOOL)], [report(), report(MODEL)], [report(), report(dict(TOOL, event_id=1))]):
            with self.assertRaises(ValueError):
                self.audit(TWO_STAGE_STEP, *replies)
        local = [report(MODEL), *[report()] * 4]
        for invalid in (critical("false"), critical(1), critical(True, explanation=None), critical(False, ""),
                        note(critical=False, evidence=["S1"]), note(critical=False, evidence=[], explanation="x"),
                        note(critical=True, evidence=["S1"], explanation="x", target_candidate_id=1),
                        note(critical=True, evidence=["S1"], explanation="x", origin=MODEL)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.audit(TWO_STAGE_STEP, *local, invalid)
        with self.assertRaises(ValueError):
            self.audit(TWO_STAGE_STEP, *local, critical(False, explanation=" "))

    def test_format_retries_target_only_the_current_subtask(self):
        row = self.audit(TWO_STAGE_STEP, report(), report(MODEL), report(TOOL), *[report()] * 3,
                         critical(1), critical(True), provider="oneapi")
        self.assertEqual(row["origin"], TOOL)
        local, judge = self.calls[2], self.calls[-1]
        self.assertEqual(payload(judge), payload(self.calls[-2]))
        self.assertEqual(payload(judge)["target_candidate_id"], 1)
        self.assertIn("only permitted step is 2", local["messages"][-1]["content"])
        self.assertIn("critical", judge["messages"][-1]["content"])
        self.assertNotRegex(judge["messages"][-1]["content"], r"\borigin\b")
        for retry in (local, judge):
            self.assertEqual(retry["tools"], [])
            self.assertEqual(retry["response_format"], {"type": "json_object"})

    def test_conflicting_criticality_drafts_never_choose_the_last_answer(self):
        text = critical(True)["content"] + "\nRevised verdict\n" + critical(False)["content"]
        with self.assertRaises(ValueError):
            self.audit(TWO_STAGE_STEP, report(MODEL), *[report()] * 4, {"content": text})

    def test_replay_rejects_tampered_early_stopping_and_metadata(self):
        row = self.audit(TWO_STAGE_STEP_EARLY, report(), report(TOOL, CHANGE), report(LATER), report(), report(),
                         critical(True), critical(False))
        for change in [dict(method=TWO_STAGE_STEP), dict(origin=LATER), dict(reviewed_steps=4),
                       dict(critical_reports=row["critical_reports"][:1]), dict(stop_step=3),
                       dict(stopped_early=False), dict(evidence=["invented"]), dict(explanation="why")]:
            with self.assertRaises(ValueError):
                validate_stepwise(dict(row, **change))
        for key, i, field, value in [("critical_reports", 0, "explanation", None),
                                      ("critical_reports", 1, "candidate_index", 0),
                                      ("stage_reports", 2, "step", 4)]:
            altered = copy.deepcopy(row)
            altered[key][i][field] = value
            with self.assertRaises(ValueError):
                validate_stepwise(altered)
        # Consistent totals below 240 still fail when one stage exceeds its own cap.
        for stage, limit in (("stage_reports", STEP_LOCAL_READS), ("critical_reports", STEP_JUDGE_READS)):
            altered = copy.deepcopy(row)
            altered[stage][0]["read_calls"] = limit
            altered[stage][1]["read_calls"] = 1
            altered["read_calls"] = limit + 1
            if stage == "critical_reports":
                altered["final_read_calls"] = limit + 1
            with self.subTest(stage=stage), self.assertRaises(ValueError):
                validate_stepwise(altered)

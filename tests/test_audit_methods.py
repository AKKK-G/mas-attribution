"""Offline protocol checks with synthetic, decision-indexed public evidence."""
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from epistemic_mas.tool_contracts import current_schemas, digest
from research.audit_protocol import (BINARY_SEARCH_METHODS, BINARY_SEARCH_POLICIES, MAX_READ_CALLS,
                                     SPECIALIST_READS, all_at_once_prompt, final_output, recover_report,
                                     six_section_output)
from research.auditors import predict
from research.critical import CRITERION
from research.evaluation import audit_request_budget, run_audits
from research.storage import save
from tests.test_auditors import check_audit_prompt, reply


def note(**fields):
    return {"content": json.dumps(fields)}


def candidate(**changes):
    item = dict(component="orchestrator", step=1, call_index=None, violation="DISPUTED_BRIEF",
                evidence=["event 1"], impact="Possible reporting error.")
    return {**item, **changes}


def verdict(**changes):
    origin = dict(layer="agent", component="orchestrator", step=1)
    if "event_id" not in changes:
        origin["call_index"] = None
    return json.loads(reply({**origin, **changes})["content"])


def reads(ref, n):
    args = json.dumps({"workspace_ref": ref, "asset": "data.csv"})
    return {"content": "EXTRA_READ_PROSE", "tool_calls": [
        {"id": f"read_{i}", "type": "function", "function": {"name": "read_material", "arguments": args}}
        for i in range(n)
    ]}


class AuditMethodsTest(unittest.TestCase):
    def test_network_attempts_allow_for_retries_and_long_stepwise_traces(self):
        for method in ("all_at_once", "two_stage", "contract", "full_trace", "layer_wise", *BINARY_SEARCH_METHODS):
            self.assertEqual(audit_request_budget(method, 100, MAX_READ_CALLS), 240)
        for method in ("step_by_step", "step_by_step_early_stop"):
            self.assertEqual(audit_request_budget(method, 10, MAX_READ_CALLS), 240)
            self.assertEqual(audit_request_budget(method, 100, MAX_READ_CALLS), 120 + 101 * 3 + 3)
        self.assertEqual(audit_request_budget("all_at_once", 10, 0), 7)
        self.assertEqual(audit_request_budget("two_stage", 10, 0), 9)
        for method in BINARY_SEARCH_METHODS:
            for steps, budget in ((1, 7), (2, 9), (4, 12), (5, 15), (8, 15), (9, 18)):
                with self.subTest(method=method, steps=steps):
                    self.assertEqual(audit_request_budget(method, steps, 0), budget)

    def test_binary_search_manifest_keeps_its_version_and_shared_budget_in_mixed_runs(self):
        self.client.call_count = 0
        self.client.usage = {}
        self.assertEqual(BINARY_SEARCH_POLICIES, {
            "binary_search": "window_v1", "binary_search_full_context": "full_context_v1"})
        for profile, methods, version, reads in (
            ("full", list(BINARY_SEARCH_METHODS), "v16", MAX_READ_CALLS),
            ("interaction", [*BINARY_SEARCH_METHODS, "step_by_step"], "v9", 0),
        ):
            with self.subTest(profile=profile), redirect_stdout(io.StringIO()):
                with patch("research.evaluation.predict", return_value={"criterion": CRITERION, "origin": None}):
                    directory, errors = run_audits(self.root, ["case"], methods, model="offline",
                                                   make_client=lambda *args: self.client, persist=True,
                                                   profile=profile, views={"case": self.root})
                self.assertEqual(errors, 0)
                manifest = json.loads((directory / "manifest.json").read_text())
                self.assertEqual(manifest["prompt_version"], version)
                self.assertEqual(manifest["max_read_calls"], reads)
                for method in BINARY_SEARCH_METHODS:
                    binary = manifest[method]
                    self.assertEqual(binary["prompt_version"], "v16")
                    self.assertEqual(binary["prompt_layout"], "six_sections_v1")
                    self.assertEqual(binary["prompt_baseline"], f"{method}_v16")
                    self.assertEqual(binary["trace_guide"], "trace_fields_v3")
                    self.assertEqual(binary["report_policy"], "terminal_json_v2")
                    self.assertEqual(binary["policy"], BINARY_SEARCH_POLICIES[method])
                    self.assertTrue(binary["allow_preface"])
                    self.assertEqual(binary["max_read_calls"], reads)
                    self.assertTrue(binary["transfer_unused_reads"])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "spec").mkdir()
        (self.root / "spec/task_spec.txt").write_text("Report the total.")
        save(self.root / "roles.json", {"analyst": {"system_prompt": "Report observed facts."}})
        schemas = current_schemas()
        save(self.root / "tools.json", schemas)
        versions = {}
        (self.root / "workspace_versions").mkdir()
        for body in (b"amount\nBEFORE_CHANGE\n", b"amount\nAFTER_CHANGE\n"):
            sha = hashlib.sha256(body).hexdigest()
            (self.root / "workspace_versions" / sha).write_bytes(body)
            assets = [{"name": "data.csv", "bytes": len(body), "sha256": sha}]
            versions[digest(assets)] = assets
        self.initial, self.changed = versions
        steps, events = [], []
        for i, (agent, tool, args) in enumerate([
            ("orchestrator", "dispatch", {"target_role": "analyst", "brief": "CHECK_TOTAL"}),
            ("analyst", "report_findings", {"report": "REPORT_STEP_TWO"}),
            ("orchestrator", "submit", {"deliverable_version": "VERSION_STEP_THREE"}),
        ], start=1):
            pos = dict(step_id=i, assignment_id=i, turn_id=1, agent=agent)
            steps.append(dict(pos, event_ids=[i], output=dict(action_type=tool, action_payload=args)))
            events.append(dict(pos, event_id=i, tool_name=tool, call_index=None, execution_status="success",
                               environment_snapshot={"workspace_ref": self.initial if i == 1 else self.changed},
                               tool_args=args, artifacts=[]))
        events[0].update(return_observed_at_step=3, tool_return={"report": "DELAYED_RECEIPT"},
                         delivery={"step_id": 2, "recipient": "analyst", "content": {"probe_brief": "DELIVERY_TWO"}})
        save(self.root / "trajectory.json", dict(step_unit="model_decision", steps=steps, gold="NONPUBLIC"))
        log = self.root / "tool_events.json"
        save(log, dict(step_unit="model_decision", schema_version=1, events=events,
                       initial_workspace_ref=self.initial, workspaces=versions))
        save(self.root / "task_public.json", dict(tools_sha256=digest(schemas),
                                                  tool_events_sha256=hashlib.sha256(log.read_bytes()).hexdigest()))
        self.client = Mock()

    def audit(self, method, answers):
        self.client.complete.side_effect = answers
        result = predict(self.root, method, self.client)
        self.calls = [c.kwargs for c in self.client.complete.call_args_list]
        self.assertEqual(result["criterion"], CRITERION)
        for call in self.calls:
            messages = call["messages"]
            self.assertEqual([m["role"] for m in messages[:2]], ["system", "user"])
            if len(messages) == 2:
                stage_reads = bool(call["tools"])
            if method == "all_at_once":
                prompt = all_at_once_prompt(tool_names=("read_material",), trace=json.loads(messages[1]["content"]))
                self.assertEqual(messages[0]["content"], prompt)
                self.assertIn("return_observed_at_step", prompt)
            else:
                check_audit_prompt(self, messages[0]["content"], reads=stage_reads)
            self.assertEqual(call["max_tokens"], 4096)
            self.assertNotIn("NONPUBLIC", json.dumps(call))
            self.assertEqual(json.dumps(call).count("EXTRA_READ_PROSE"),
                             sum(bool(m.get("tool_calls")) for m in messages))
            self.assertLessEqual({t["function"]["name"] for t in call["tools"]}, {"read_material"})
            if self.client.provider == "oneapi" and method != "all_at_once":
                self.assertEqual(call["response_format"], {"type": "json_object"})
            if call["tools"]:
                self.assertTrue(all(m["role"] in ("assistant", "tool") for m in messages[2:]))
            for message in messages:
                if message.get("tool_calls"):
                    self.assertEqual(message["role"], "assistant")
                    self.assertEqual(message["content"], "EXTRA_READ_PROSE")
                if message["role"] in ("system", "user"):
                    # V16 discusses the intervention in prose but never supplies private labels.
                    self.assertNotIn('"counterfactual"', message["content"])
                    if message["role"] == "user" or method != "all_at_once":
                        self.assertNotIn("counterfactual", message["content"])
                    self.assertNotIn("earliest_reason", message["content"])
                    self.assertNotIn("agent|harness|environment", message["content"])
        if not result.get("stopped_early"):
            schema = six_section_output().split("\n\n", 1)[1] if method == "all_at_once" else final_output()
            self.assertIn(schema, self.calls[-1]["messages"][0]["content"])
        return result

    def test_all_at_once_has_one_decision_without_reads(self):
        result = self.audit("all_at_once", [reply()])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["read_calls"], 0)
        self.assertIsNone(result["origin"])
        self.assertIn("VERSION_STEP_THREE", json.dumps(self.calls[0]))

    def test_oneapi_reprompts_on_trailing_text_without_replaying_prose(self):
        self.client.provider = "oneapi"
        invalid = "Commentary before a JSON reply\n" + reply()["content"] + "\ntrailing text"
        first = reads(self.initial, 2)
        second = reads(self.changed, 1)
        second["tool_calls"][0]["id"] = "read_2"
        result = self.audit("all_at_once", [first, second, {"content": invalid}, reply()])
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(result["read_calls"], 3)
        self.assertIsNone(result["origin"])
        roles = ["system", "user"]
        for call, additions in zip(self.calls[:3], ([], ["assistant", "tool", "tool"], ["assistant", "tool"])):
            roles.extend(additions)
            self.assertNotIn("response_format", call)
            self.assertEqual([m["role"] for m in call["messages"]], roles)
        retry = self.calls[-1]
        self.assertEqual(retry["response_format"], {"type": "json_object"})
        self.assertEqual(retry["tools"], [])
        self.assertEqual(retry["messages"][-1]["role"], "user")
        self.assertIn("JSON", retry["messages"][-1]["content"])
        self.assertIn("origin, evidence, and explanation", retry["messages"][-1]["content"])
        self.assertEqual(retry["messages"][-2], {"role": "assistant", "content": ""})
        self.assertEqual(retry["messages"][:-2], self.calls[-2]["messages"])
        self.assertEqual([m["tool_calls"] for m in retry["messages"] if m.get("tool_calls")],
                         [first["tool_calls"], second["tool_calls"]])
        results = [m for m in retry["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], ["read_0", "read_1", "read_2"])
        self.assertIn("BEFORE_CHANGE", results[0]["content"])
        self.assertIn("AFTER_CHANGE", results[2]["content"])

    def test_simulated_call_inside_json_content_never_executes_a_read(self):
        self.client.provider = "oneapi"
        simulated = note(tool_calls=reads(self.initial, 1)["tool_calls"])
        with patch("research.materials.read_material") as read:
            result = self.audit("all_at_once", [simulated, reply()])
            read.assert_not_called()
        self.assertEqual(result["read_calls"], 0)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1]["tools"], [])
        self.assertEqual(self.calls[-1]["messages"][-2], {"role": "assistant", **simulated})

    def test_valid_attribution_with_missing_explanation_needs_no_retry(self):
        self.client.provider = "oneapi"
        body = verdict(layer="model", event_id=1)
        del body["explanation"]
        result = self.audit("all_at_once", [note(**body)])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result["origin"], verdict(event_id=1)["origin"])
        self.assertEqual(result["evidence"], body["evidence"])
        self.assertIsNone(result["explanation"])

    def test_early_verdict_accepts_missing_explanation_but_still_validates_position(self):
        body = verdict()
        del body["explanation"]
        result = self.audit("step_by_step_early_stop",
                            [note(candidates=[], updates="Decisive.", early_verdict=body)])
        self.assertTrue(result["stopped_early"])
        self.assertIsNone(result["explanation"])
        self.assertEqual(result["origin"], body["origin"])

    def test_oneapi_format_retry_stays_on_the_current_prefix_and_is_bounded(self):
        self.client.provider = "oneapi"
        self.client.complete.return_value = {"content": "Not a JSON object"}
        with self.assertRaises(ValueError):
            predict(self.root, "step_by_step", self.client)
        self.assertEqual(self.client.complete.call_count, 3)
        for call in self.client.complete.call_args_list:
            self.assertNotIn("REPORT_STEP_TWO", json.dumps(call.kwargs))
            self.assertNotIn(self.changed, json.dumps(call.kwargs))

    def test_retry_instructions_are_english_and_preserve_chinese_evidence_and_explanations(self):
        (self.root / "spec/task_spec.txt").write_text("请计算总额。")
        step = note(candidates=[], updates="未发现新的错误。", early_verdict=None)
        local = candidate(layer="model", violation="遗漏需求。", evidence=["步骤一"])
        del local["impact"], local["call_index"]
        local["event_id"] = 1
        event_final = note(**dict(verdict(layer="model", event_id=1), explanation="遗漏总额要求。"))
        final = note(**dict(verdict(layer="model"), explanation="遗漏总额要求。"))
        cases = {
            "all_at_once": [event_final],
            "two_stage": [note(candidates=[local]), event_final],
            "step_by_step": [step] * 3 + [final],
            "step_by_step_early_stop": [step] * 3 + [final],
            "layer_wise": [note(layer=name, candidates=[]) for name in ("model", "harness", "environment")] + [final],
        }
        for method, replies in cases.items():
            with self.subTest(method=method):
                client = Mock(provider="oneapi")
                client.complete.side_effect = [entry for good in replies for entry in (note(bad="中文原文"), good)]
                result = predict(self.root, method, client)
                self.assertEqual(result["explanation"], "遗漏总额要求。")
                calls = client.complete.call_args_list
                self.assertEqual(len(calls), 2 * len(replies))
                for retry in calls[1::2]:
                    messages = retry.kwargs["messages"]
                    self.assertIn("请计算总额。", messages[1]["content"])
                    self.assertEqual(json.loads(messages[-2]["content"]), {"bad": "中文原文"})
                    self.assertEqual(messages[-1]["role"], "user")
                    correction = messages[-1]["content"]
                    self.assertTrue(correction.isascii())
                    self.assertIn("Report validation failed", correction)
                    self.assertIn("Use concise Chinese explanations.", correction)
                    self.assertTrue(correction.endswith("Return only one JSON object."))
                    self.assertEqual(retry.kwargs["tools"], [])
                if method == "two_stage":
                    self.assertIn("遗漏需求。", calls[-1].kwargs["messages"][1]["content"])
                if method in ("step_by_step", "step_by_step_early_stop"):
                    first = calls[1].kwargs["messages"][-1]["content"]
                    self.assertIn("reviewing step 1", first)
                    self.assertEqual("Set early_verdict to null" in first, method == "step_by_step_early_stop")
                if method == "layer_wise":
                    for retry, layer in zip(calls[1::2], ("model", "harness", "environment")):
                        self.assertIn(f"Set layer to {layer}.", retry.kwargs["messages"][-1]["content"])

    def test_unique_terminal_json_after_format_retries_keeps_original_coordinates(self):
        self.client.provider = "oneapi"
        raw = dict(verdict(layer="model", event_id=1), evidence="event 1")
        response = {"content": "Here is my answer.\n```json\n" + json.dumps(raw) + "\n```"}
        result = self.audit("all_at_once", [response] * 3)
        self.assertEqual(result["origin"], verdict(event_id=1)["origin"])
        self.assertEqual(result["evidence"], ["event 1"])
        self.assertEqual(len(self.calls), 3)
        for text in ('{"origin":null} {"origin":null}', '{"origin":null,"origin":{}}',
                     'not JSON', '{} trailing text', '[{}]', '{"origin":'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                recover_report(text)

    def test_step_reports_survive_until_final_review_even_after_an_early_candidate(self):
        result = self.audit("step_by_step", [
            note(candidates=[candidate(layer="agent")], updates="FIRST_OBSERVATION"),
            note(candidates=[], updates="CORRECTED_LATER"),
            note(candidates=[], updates="FINAL_OBSERVATION"),
            reply(),
        ])
        self.assertEqual(len(self.calls), 4)
        self.assertEqual([r["step"] for r in result["stage_reports"]], [1, 2, 3])
        self.assertEqual(result["stage_reports"][0]["candidates"][0]["layer"], "agent")
        self.assertIn("model|harness|environment", self.calls[0]["messages"][0]["content"])
        for call in self.calls[1:]:
            packet = json.loads(call["messages"][1]["content"])
            self.assertEqual(packet["stage_reports"][0]["candidates"][0]["layer"], "model")
            self.assertEqual(packet["public_trace"]["steps"][0]["agent"], "orchestrator")
        self.assertFalse(result["stopped_early"])
        self.assertIsNone(result["stop_step"])
        self.assertEqual(result["reviewed_steps"], 3)
        self.assertIsNone(result["origin"])
        first, second, third, judge = map(json.dumps, self.calls)
        for marker in (self.changed, "DELIVERY_TWO", "REPORT_STEP_TWO", "VERSION_STEP_THREE", "DELAYED_RECEIPT"):
            self.assertNotIn(marker, first)
        for marker in (self.changed, "DELIVERY_TWO", "REPORT_STEP_TWO", "FIRST_OBSERVATION"):
            self.assertIn(marker, second)
        for marker in ("VERSION_STEP_THREE", "DELAYED_RECEIPT"):
            self.assertNotIn(marker, second)
            self.assertIn(marker, third)
        for marker in ("DISPUTED_BRIEF", "CORRECTED_LATER", "FINAL_OBSERVATION"):
            self.assertIn(marker, judge)

    def test_early_stop_retains_reads_and_can_identify_an_earlier_decision(self):
        self.client.provider = "oneapi"
        finding = candidate(layer="model")
        result = self.audit("step_by_step_early_stop", [
            note(candidates=[finding], updates="FIRST_OBSERVATION", early_verdict=None),
            reads(self.changed, 1),
            note(candidates=[finding], updates="CONFIRMED_SECOND", early_verdict=verdict(layer="model")),
        ])
        self.assertTrue(result["stopped_early"])
        self.assertEqual(result["stop_step"], 2)
        self.assertEqual(result["reviewed_steps"], 2)
        self.assertEqual(result["origin"], verdict()["origin"])
        self.assertEqual(result["stage_reports"][0]["candidates"][0]["layer"], "agent")
        system = self.calls[0]["messages"][0]["content"]
        self.assertIn(final_output().split("\n\n")[1], system)
        self.assertNotIn("{concrete_verdict}", system)
        self.assertNotIn('"origin": null', system)
        for call in self.calls:
            for field in ("candidates", "updates", "early_verdict"):
                self.assertIn(field, call["messages"][0]["content"])
        self.assertEqual([r["step"] for r in result["stage_reports"]], [1, 2])
        self.assertEqual([r["read_calls"] for r in result["stage_reports"]], [0, 1])
        self.assertEqual(result["read_calls"], 1)
        self.assertEqual(result["final_read_calls"], 0)
        self.assertEqual(len(self.calls), 3)
        self.assertNotIn(self.changed, json.dumps(self.calls[0]))
        self.assertIn("FIRST_OBSERVATION", json.dumps(self.calls[1]))
        self.assertIn("AFTER_CHANGE", json.dumps(self.calls[2]))
        for marker in ("DELAYED_RECEIPT", "VERSION_STEP_THREE"):
            self.assertNotIn(marker, json.dumps(self.calls))

    def test_early_stop_without_a_verdict_reaches_normal_final_review(self):
        result = self.audit("step_by_step_early_stop", [
            note(candidates=[candidate(layer="agent")], updates="Initial suspicion.", early_verdict=None),
            note(candidates=[], updates="Corrected.", early_verdict=None),
            note(candidates=[], updates="LAST_OBSERVATION"),
            reply(),
        ])
        self.assertFalse(result["stopped_early"])
        self.assertIsNone(result["stop_step"])
        self.assertEqual(result["reviewed_steps"], 3)
        self.assertIsNone(result["origin"])
        self.assertEqual(len(self.calls), 4)
        self.assertIn("LAST_OBSERVATION", json.dumps(self.calls[-1]))

    def test_malformed_or_future_early_verdict_is_not_a_continue_signal(self):
        for extra in [
            {},
            {"early_verdict": json.loads(reply()["content"])},
            {"early_verdict": verdict(step=3)},
            {"early_verdict": verdict(component="analyst")},
            {"early_verdict": {"origin": verdict()["origin"]}},
            {"early_verdict": False},
        ]:
            with self.subTest(extra=extra):
                client = Mock()
                client.complete.side_effect = [
                    note(candidates=[candidate(layer="agent")], updates="First report.", **extra)
                ]
                with self.assertRaises(ValueError):
                    predict(self.root, "step_by_step_early_stop", client)
                self.assertEqual(client.complete.call_count, 1)

    def test_future_material_cannot_be_read_even_by_guessing_its_hash(self):
        report = note(candidates=[], updates="No candidate.")
        result = self.audit("step_by_step", [
            reads(self.changed, 1), report, reads(self.changed, 1), report, report, reply(),
        ])
        self.assertEqual(result["read_calls"], 2)
        self.assertNotIn("AFTER_CHANGE", json.dumps(self.calls[1]))
        self.assertIn("AFTER_CHANGE", json.dumps(self.calls[3]))

    def test_step_budget_carries_across_decisions_and_final_review(self):
        self.client.provider = "oneapi"
        report = note(candidates=[], updates="No new claim.")
        charges = [11, 12, 7]
        final_reads = MAX_READ_CALLS - sum(charges)
        with patch("research.materials.read_material", return_value={"rows": []}) as read:
            result = self.audit("step_by_step", [
                reads(self.initial, charges[0]), report, reads(self.changed, charges[1]), report,
                reads(self.changed, charges[2]), report, reads(self.initial, final_reads + 1), reply(),
            ])
        self.assertEqual(read.call_count, MAX_READ_CALLS)
        self.assertEqual([s["read_calls"] for s in result["stage_reports"]], charges)
        self.assertEqual(result["final_read_calls"], final_reads)
        self.assertEqual(result["read_calls"], MAX_READ_CALLS)
        self.assertEqual(self.calls[-1]["tools"], [])
        messages = self.calls[-1]["messages"]
        self.assertEqual([m["role"] for m in messages[-2:]], ["tool", "user"])
        self.assertEqual(sum(m["role"] == "user" for m in messages), 2)
        self.assertIn("budget exhausted", messages[-1]["content"].lower())
        self.assertTrue(messages[-1]["content"].isascii())
        for stage, index in enumerate((1, 3, 5, 7)):
            left = MAX_READ_CALLS - sum(charges[:stage]) - 1
            first = next(m for m in self.calls[index]["messages"] if m["role"] == "tool")
            self.assertEqual(json.loads(first["content"])["audit_metadata"],
                             {"remaining_reads": left, "identical_call_count": 1})

    def test_no_files_for_interaction_and_serialized_audit_results(self):
        self.client.provider = "oneapi"
        report = note(candidates=[], updates="No new claim.")
        self.client.complete.side_effect = [
            reply(), report, report, report, reply(),
            note(candidates=[candidate(layer="agent")], updates="Decisive.", early_verdict=verdict()),
            note(layer="agent", candidates=[]), note(layer="harness", candidates=[]),
            note(layer="environment", candidates=[]), reply(),
        ]
        self.client.call_count = 0
        self.client.usage = {}
        methods = ["all_at_once", "step_by_step", "step_by_step_early_stop", "layer_wise"]
        with redirect_stdout(io.StringIO()):
            directory, errors = run_audits(self.root, ["case"], methods, model="offline",
                                           make_client=lambda *args: self.client, persist=True,
                                           profile="interaction", views={"case": self.root})
        self.assertEqual(errors, 0)
        self.assertEqual(self.client.complete.call_count, 10)
        for call in self.client.complete.call_args_list:
            self.assertEqual(call.kwargs["tools"], [])
            self.assertEqual([m["role"] for m in call.kwargs["messages"]], ["system", "user"])
            self.assertNotIn(self.changed, json.dumps(call.kwargs))
        manifest = json.loads((directory / "manifest.json").read_text())
        self.assertEqual(manifest["max_read_calls"], 0)
        self.assertIsNone(manifest["read_policy"])
        self.assertIsNone(manifest["tool_history_policy"])
        self.assertEqual(manifest["prompt_version"], "v9")
        self.assertEqual(manifest["trace_guide"], "trace_fields_v2")
        self.assertEqual(manifest["all_at_once"]["prompt_version"], "v16")
        self.assertEqual(manifest["all_at_once"]["trace_guide"], "trace_fields_v3")
        self.assertEqual(manifest["prompt_layout"], "concise_v1")
        self.assertEqual(manifest["verdict_policy"], "optional_attribution_explanation_v1")
        self.assertEqual((manifest["output_tokens"], manifest["retry_output_tokens"]), (4096, 4096))
        self.assertEqual(manifest["max_length_retries_per_request"], 1)
        self.assertEqual(manifest["trace_encoding"], "inline")
        self.assertEqual(manifest["output_limit_policy"], "bounded_length_recovery_v1")
        self.assertEqual(manifest["lossless_methods"], methods)
        rows = [json.loads(s) for s in (directory / "predictions.jsonl").read_text().splitlines()]
        self.assertEqual([r["method"] for r in rows], methods)
        self.assertEqual([len(r["stage_reports"]) for r in rows], [0, 3, 1, 3])
        self.assertEqual([r["status"] for r in rows], ["abstained", "abstained", "answered", "abstained"])
        self.assertTrue(all(r["read_calls"] == 0 for r in rows))
        self.assertFalse(rows[1]["stopped_early"])
        self.assertTrue(rows[2]["stopped_early"])
        self.assertEqual(rows[2]["stop_step"], 1)
        self.assertEqual(rows[2]["reviewed_steps"], 1)

    def test_early_stop_continuations_and_judge_share_one_read_allowance(self):
        pending = note(candidates=[], updates="No candidate.", early_verdict=None)
        report = note(candidates=[], updates="No candidate.")
        with patch("research.materials.read_material", return_value={"rows": []}) as read:
            result = self.audit("step_by_step_early_stop", [
                reads(self.initial, 1), pending, reads(self.changed, 1), pending,
                reads(self.changed, 1), report, reads(self.changed, MAX_READ_CALLS), reply(),
            ])
        self.assertEqual(read.call_count, MAX_READ_CALLS)
        self.assertEqual(result["read_calls"], MAX_READ_CALLS)
        self.assertEqual(result["final_read_calls"], MAX_READ_CALLS - 3)
        self.assertEqual(self.calls[-1]["tools"], [])

    def test_independent_layers_and_judge_can_override_all_proposals(self):
        origin = dict(layer="agent", component="analyst", step=2, call_index=None)
        self.client.provider = "oneapi"
        result = self.audit("layer_wise", [
            note(layer="model", candidates=[candidate(layer="model")]),
            note(layer="harness", candidates=[]),
            note(layer="environment", candidates=[]),
            reply(dict(origin, layer="model")),
        ])
        self.assertEqual(len(self.calls), 4)
        self.assertEqual([r["layer"] for r in result["stage_reports"]], ["agent", "harness", "environment"])
        self.assertEqual(result["stage_reports"][0]["candidates"][0]["layer"], "agent")
        for call, layer in zip(self.calls[:3], ("model", "harness", "environment")):
            self.assertIn(f'"{layer}"', call["messages"][0]["content"])
            self.assertEqual(len(call["messages"]), 2)
        presented = json.loads(self.calls[-1]["messages"][1]["content"])["stage_reports"]
        self.assertEqual([r["layer"] for r in presented], ["model", "harness", "environment"])
        self.assertEqual(presented[0]["candidates"][0]["layer"], "model")
        self.assertEqual(result["origin"], origin)
        for call in self.calls[:3]:
            self.assertNotIn("DISPUTED_BRIEF", json.dumps(call))
        self.assertIn("DISPUTED_BRIEF", json.dumps(self.calls[3]))

    def test_invalid_stage_outputs_are_not_treated_as_abstentions(self):
        for method, report in [
            ("step_by_step", note(candidates=[candidate(layer="agent", step=2, component="analyst")],
                                  updates="Future decision")),
            ("layer_wise", note(layer="harness", candidates=[])),
            ("layer_wise", note(layer="model", candidates=[candidate(layer="harness", component="dispatch")])),
            ("layer_wise", note(layer="agent", candidates=[candidate(component="analyst")])),
            ("layer_wise", note(layer="agent", candidates=[candidate(evidence=[])])),
        ]:
            with self.subTest(method=method, report=report), self.assertRaises(ValueError):
                client = Mock()
                client.complete.side_effect = [report]
                predict(self.root, method, client)

    def test_layer_budget_reserves_judge_reads_and_transfers_unused_allowances(self):
        self.assertEqual(MAX_READ_CALLS, 120)
        self.assertEqual(SPECIALIST_READS, 30)
        judge_reads = MAX_READ_CALLS - SPECIALIST_READS
        with patch("research.materials.read_material", return_value={"rows": [["READ_BY_AGENT"]]}) as read:
            result = self.audit("layer_wise", [
                reads(self.initial, SPECIALIST_READS + 1), note(layer="agent", candidates=[]),
                note(layer="harness", candidates=[]), note(layer="environment", candidates=[]),
                reads(self.initial, judge_reads + 1), reply(),
            ])
        self.assertEqual(read.call_count, MAX_READ_CALLS)
        self.assertEqual(result["read_calls"], MAX_READ_CALLS)
        self.assertEqual(result["final_read_calls"], judge_reads)
        self.assertEqual(self.calls[1]["tools"], [])
        self.assertEqual(self.calls[-1]["tools"], [])
        for specialist in self.calls[2:4]:
            self.assertNotIn("READ_BY_AGENT", json.dumps(specialist))
        self.assertEqual(sum(m["role"] == "tool" and "READ_BY_AGENT" in m["content"]
                             for m in self.calls[1]["messages"]), SPECIALIST_READS)
        for index, left in ((1, SPECIALIST_READS - 1), (-1, judge_reads - 1)):
            first = next(m for m in self.calls[index]["messages"] if m["role"] == "tool")
            self.assertEqual(json.loads(first["content"])["audit_metadata"],
                             {"remaining_reads": left, "identical_call_count": 1})

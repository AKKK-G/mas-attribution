"""Offline checks. No provider, keys, live tools or benchmark data required."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from epistemic_mas.tool_contracts import digest
from research.auditors import METHODS, PROFILES, predict
from research.critical import CRITERION
from research.audit_protocol import audit_definition, final_output, instruction, output_reminder


def check_audit_prompt(case, system, *, reads):
    """Check only instructions so a trace may still contain verbatim historical evidence."""
    case.assertEqual(system.count(audit_definition(reads=reads)), 1)
    case.assertEqual(system.count(output_reminder(reads=reads)), 1)
    case.assertEqual("native tool_calls" in system, reads)
    case.assertNotRegex(system, r'"origin"\s*:\s*null')
    for obsolete in ("role_assignment", "text_table", "$text_ref", "text-table keys",
                     "Pair a dispatch", "Do not impose independent verification duties",
                     "交互与输出铁律"):
        case.assertNotIn(obsolete, system)


def reply(origin=None):
    return {"content": json.dumps({
        "origin": origin, "explanation": "Observation inconsistent." if origin else "Insufficient evidence.",
        "evidence": ["trajectory.json"] if origin else [],
    })}


class AuditorTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "audit"
        self.art = self.root / "frozen_artifacts"
        self.art.mkdir(parents=True)
        (self.root / "spec").mkdir()
        (self.root / "spec/task_spec.txt").write_text("Report the total.")
        (self.root / "roles.json").write_text(json.dumps({
            "analyst": {"duties": {"A1": "Report observed facts."}},
        }))
        (self.art / "tool.json").write_text('{"result":{"total":7}}')
        self.steps = [
            {"step_id": 1, "agent": "analyst", "visible_inputs": {"probe_brief": "Check total."},
             "output": {"action_type": "report_findings", "action_payload": {"report": "total=6"},
                        "internal_tool_calls": [{"tool": "inspect_schema", "call_index": 0,
                                                 "result_ref": "frozen_artifacts/tool.json"}]}},
            {"step_id": 2, "agent": "orchestrator", "output": {"action_type": "submit"}},
        ]
        self.write_trace()
        self.client = Mock()
        self.client.complete.return_value = reply()

    def write_trace(self):
        (self.root / "trajectory.json").write_text(json.dumps({
            "trace_id": "RUN_IDENTIFIER", "steps": self.steps, "gold": "DO_NOT_SEND",
        }))

    def packet(self, index=0):
        call = self.client.complete.call_args_list[index]
        self.assertEqual(call.kwargs["tools"], [])
        return json.loads(call.kwargs["messages"][1]["content"])

    def test_last_agent_includes_submission_and_uses_no_model(self):
        self.assertEqual(METHODS, ("last_agent", "full_trace", "contract", "all_at_once",
                                   "step_by_step", "step_by_step_early_stop", "layer_wise", "two_stage",
                                   "two_stage_step_by_step", "two_stage_step_by_step_early_stop",
                                   "binary_search", "binary_search_full_context"))
        (self.root / "roles.json").unlink()
        result = predict(self.root, "last_agent", self.client)
        self.assertEqual(result["criterion"], CRITERION)
        self.assertEqual(result["baseline"], "last_agent")
        self.assertEqual(result["origin"], {"layer": "agent", "component": "orchestrator",
                                            "step": 2, "call_index": None})
        self.client.complete.assert_not_called()

    def test_public_evidence_only_and_complete_legacy_plain_text(self):
        secret = self.root.parent / "private"
        secret.mkdir()
        (secret / "note.txt").write_text("PRIVATE_MARKER")
        (self.art / "link.txt").symlink_to(secret / "note.txt")
        (self.art / "link_dir").symlink_to(secret, target_is_directory=True)
        (self.art / "unreferenced.txt").write_text("UNREFERENCED")
        (self.art / "binary").write_bytes(b"\x00BINARY")
        marker = self.root / "executed"
        source = f"open({str(marker)!r}, 'w').close()\r\n" + "x" * 200_000
        (self.art / "script.py").write_bytes(source.encode("utf-8"))
        self.steps[0]["artifacts_written"] = [
            "frozen_artifacts/script.py", "frozen_artifacts/binary", "frozen_artifacts/link.txt",
            "frozen_artifacts/link_dir/note.txt", "frozen_artifacts/../../private/note.txt",
            str(secret / "note.txt"), "../private/note.txt", "frozen_artifacts/missing.txt",
        ]
        self.write_trace()
        self.assertIsNone(predict(self.root, "full_trace", self.client)["origin"])
        self.assertEqual(self.client.complete.call_count, 1)
        packet = self.packet()
        self.assertEqual(packet["spec"]["spec/task_spec.txt"], "Report the total.")
        self.assertIn("A1", packet["roles"]["analyst"]["duties"])
        self.assertEqual(set(packet["frozen_artifacts"]), {"frozen_artifacts/tool.json", "frozen_artifacts/script.py"})
        self.assertEqual(packet["frozen_artifacts"]["frozen_artifacts/script.py"], source)
        for marker_text in ("PRIVATE_MARKER", "BINARY", "UNREFERENCED", "RUN_IDENTIFIER", "DO_NOT_SEND"):
            self.assertNotIn(marker_text, json.dumps(packet))
        self.assertFalse(marker.exists())

    def test_binary_search_uses_legacy_ids_and_scopes_prior_artifacts(self):
        self.steps[0]["step_id"] = 3
        self.steps[1]["step_id"] = 9
        self.steps[1]["visible_inputs"] = {"tool_result_refs": ["frozen_artifacts/tool.json"]}
        self.write_trace()
        for method in ("binary_search", "binary_search_full_context"):
            with self.subTest(method=method):
                self.client.reset_mock()
                target = dict(layer="model", component="orchestrator", step=9, event_id=None)
                self.client.complete.side_effect = [{"content": '{"half":"right"}'}, reply(target)]
                result = predict(self.root, method, self.client)
                self.assertEqual(result["search_step_ids"], [3, 9])
                self.assertEqual(result["selected_step"], 9)
                self.assertEqual(self.packet()["search"], {"left": [3, 3], "right": [9, 9]})
                original = self.packet()["public_trace"]
                final = self.packet(1)["public_trace"]
                self.assertIn("frozen_artifacts/tool.json", original["frozen_artifacts"])
                if method == "binary_search":
                    self.assertEqual([s["step_id"] for s in final["steps"]], [9])
                    self.assertNotIn("frozen_artifacts/tool.json", final["frozen_artifacts"])
                else:
                    self.assertEqual(final, original)

    def test_contract_checks_ledger_against_same_evidence(self):
        origin = {"layer": "agent", "component": "analyst", "step": 1, "call_index": None}
        self.client.complete.side_effect = [{"content": "A1 discrepancy"}, reply(origin)]
        self.assertEqual(predict(self.root, "contract", self.client)["origin"], origin)
        self.assertEqual(self.client.complete.call_count, 2)
        self.assertEqual(self.packet(1)["public_trace"], self.packet(0))
        self.assertEqual(self.packet(1)["preliminary_notes"], "A1 discrepancy")

    def test_v9_shared_definition_and_unchanged_verdict_example(self):
        prompts = Path(__file__).resolve().parents[1] / "prompts/audit"
        reminder = " ".join(output_reminder().split())
        for instruction in ("native tool_calls", "retained verbatim in the current conversation",
                            "does not constitute a report submission", "Never simulate tool calls",
                            "Avoid repeating previous content or providing a full analysis"):
            self.assertEqual(reminder.count(instruction), 1)
        self.assertNotRegex(reminder, r"[\u4e00-\u9fff]")
        self.assertNotIn("Leave assistant content empty", reminder)
        for language in ("en", "zh"):
            with self.subTest(language=language):
                definition = audit_definition(language)
                self.assertIn("Model Error", definition)
                self.assertNotIn("Agent Error", definition)
                self.assertIn("decision reflected in the model's" if language == "en" else "模型输出所体现的决策",
                              definition)
                self.assertNotIn("Exclude fully repaired" if language == "en" else "排除已被完全修复", definition)
                self.assertIn("exogenous conditions fixed" if language == "en" else "外生条件不变", definition)
                schema = final_output(language)
                previous_schema = (prompts / "v8" / f"final_output.{language}.md").read_text().strip()
                self.assertEqual(schema.split("\n\n")[1], previous_schema.split("\n\n")[1])
                rule = "call_index MUST be null" if language == "en" else "call_index 必须使用 null"
                self.assertIn(rule, schema)
                examples = [json.loads(s) for s in schema.split("\n\n") if s.startswith("{")]
                self.assertEqual(len(examples), 1)
                answer = examples[0]
                self.assertEqual(set(answer), {"origin", "evidence", "explanation"})
                self.assertTrue(answer["explanation"])
                self.assertTrue(answer["evidence"])
                self.assertEqual(set(answer["origin"]), {"layer", "component", "step", "call_index"})
                self.assertEqual(answer["origin"]["layer"], "model|harness|environment")
                self.assertIsNone(answer["origin"]["call_index"])
                self.assertNotRegex(schema.lower(), r'"origin"\s*:\s*null|if abstaining|如果选择弃答')

    def test_environment_index_is_explicit_in_intermediate_candidate_prompts(self):
        for stage in ("step_by_step", "step_by_step_early_stop", "layer_environment"):
            with self.subTest(stage=stage):
                self.assertIn("For environment errors and unindexed actions, call_index MUST be null.",
                              instruction(stage))

    def test_shared_criterion_in_every_method_stage_and_profile(self):
        for method in ("full_trace", "contract"):
            for profile in PROFILES:
                with self.subTest(method=method, profile=profile):
                    client = Mock(provider="oneapi")
                    client.complete.return_value = reply()
                    result = predict(self.root, method, client, profile=profile)
                    self.assertIsNone(result["origin"])
                    self.assertEqual(result["criterion"], CRITERION)
                    for call in client.complete.call_args_list:
                        messages = call.kwargs["messages"]
                        self.assertEqual([m["role"] for m in messages], ["system", "user"])
                        system = messages[0]["content"]
                        check_audit_prompt(self, system, reads=bool(call.kwargs["tools"]))
                        self.assertEqual(call.kwargs["max_tokens"], 4096)
                    self.assertIn(final_output(), system)
                    self.assertNotIn("counterfactual", system)
                    self.assertNotIn("earliest_reason", system)

    def test_three_field_reports_accept_model_and_historical_agent(self):
        origin = dict(layer="agent", component="analyst", step=1, call_index=0)
        for source in (dict(origin, layer="model"), origin, None):
            body = json.loads(reply(source)["content"])
            historical = dict(body, counterfactual="Repair.", earliest_reason="First.")
            for answer in (body, historical):
                with self.subTest(answer=answer):
                    self.client.complete.return_value = {"content": json.dumps(answer)}
                    result = predict(self.root, "full_trace", self.client)
                    self.assertEqual(result["origin"], origin if source else None)
                    self.assertEqual(result["explanation"], body["explanation"])
                    self.assertEqual(result["evidence"], body["evidence"])
                    self.assertNotIn("counterfactual", result)
                    self.assertNotIn("earliest_reason", result)

    def test_missing_explanation_does_not_replace_coordinate_or_evidence_checks(self):
        origin = dict(layer="model", component="analyst", step=1, call_index=0)
        for fields in ({}, {"explanation": None}, {"explanation": " "}):
            self.client.complete.return_value = {"content": json.dumps(
                dict(origin=origin, evidence=["step 1"], **fields))}
            result = predict(self.root, "full_trace", self.client)
            self.assertIsNone(result["explanation"])
            self.assertEqual(result["origin"], dict(origin, layer="agent"))
        for bad in [dict(origin=origin, evidence=[]),
                    dict(origin=dict(origin, step=999), evidence=["step 1"]),
                    dict(origin=dict(origin, call_index=999), evidence=["step 1"]),
                    dict(origin=origin, evidence=["step 1"], explanation=42)]:
            self.client.complete.return_value = {"content": json.dumps(bad)}
            with self.assertRaises(ValueError):
                predict(self.root, "full_trace", self.client)

    def test_invalid_three_field_reports_cannot_be_scored(self):
        origin = dict(layer="model", component="analyst", step=1, call_index=0)
        for source in (origin, None):
            body = json.loads(reply(source)["content"])
            for field in (("origin", "evidence") if source else ("origin", "explanation", "evidence")):
                with self.subTest(source=source, field=field), self.assertRaises(ValueError):
                    incomplete = {k: v for k, v in body.items() if k != field}
                    self.client.complete.return_value = {"content": json.dumps(incomplete)}
                    predict(self.root, "full_trace", self.client)
            for change in [dict(criterion="other"), dict(explanation=[] if source else " "), dict(evidence=[" "]),
                           dict(evidence=[] if source else ["not empty"]),
                           dict(origin=dict(layer="model", component="analyst", step=1))]:
                with self.subTest(source=source, change=change), self.assertRaises(ValueError):
                    self.client.complete.return_value = {"content": json.dumps({**body, **change})}
                    predict(self.root, "full_trace", self.client)

    def test_environment_boundary_and_impact_can_differ(self):
        versions = {}
        for h in ("a", "b"):
            assets = [{"name": "data.csv", "bytes": 8, "sha256": h * 64}]
            versions[digest(assets)] = assets
        initial, changed = versions
        log = self.root / "tool_events.json"
        log.write_text(json.dumps({
            "schema_version": 1, "initial_workspace_ref": initial, "workspaces": versions,
            "events": [], "after_steps": [{"after_step": k, "workspace_ref": changed} for k in (1, 2)],
        }))
        (self.root / "task_public.json").write_text(json.dumps({
            "tool_events_sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
        }))
        origin = dict(layer="environment", component="data.csv", step=2, call_index=None)
        self.client.complete.return_value = reply(origin)
        result = predict(self.root, "full_trace", self.client)
        self.assertEqual(result["origin"]["step"], 2)
        self.assertEqual(result["changed_at_step"], 1)
        self.assertNotIn("changed_at_step", predict(self.root, "full_trace", self.client, profile="trace"))
        self.client.complete.return_value = reply(dict(origin, component="absent.csv"))
        with self.assertRaisesRegex(ValueError, "No observed change"):
            predict(self.root, "full_trace", self.client)

    def test_initial_data_flaws_are_outside_new_criterion(self):
        self.client.complete.return_value = reply(dict(layer="environment", component="data.csv",
                                                       step=0, call_index=None))
        with self.assertRaises(ValueError):
            predict(self.root, "full_trace", self.client)

    def test_legacy_answer_format_and_zero_based_call(self):
        for origin in [
            {"layer": "environment", "component": "data.csv", "step": 1, "call_index": None},
            {"layer": "harness", "component": "inspect_schema", "step": 1, "call_index": 0},
        ]:
            answer = reply(origin)["content"]
            self.client.complete.return_value = {"content": "```json\n" + answer + "\n```"}
            self.assertEqual(predict(self.root, "full_trace", self.client)["origin"], origin)

    def test_invalid_predictions_are_not_abstentions(self):
        valid = {"layer": "agent", "component": "analyst", "step": 1, "call_index": None}
        for change in [{"step": 0}, {"step": True}, {"step": 2}, {"step": 3}, {"call_index": 1},
                       {"call_index": False}, {"layer": "unknown"}, {"component": ""}]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.client.complete.return_value = reply({**valid, **change})
                predict(self.root, "full_trace", self.client)
        for bad_answer in ["", "not JSON", "{}", '{"origin":null}']:
            with self.subTest(bad_answer=bad_answer), self.assertRaises(ValueError):
                self.client.complete.return_value = {"content": bad_answer}
                predict(self.root, "full_trace", self.client)

    def test_unsafe_required_file_fails_before_prompt(self):
        roles = self.root / "roles.json"
        roles.rename(self.root.parent / "roles.json")
        roles.symlink_to(self.root.parent / "roles.json")
        with self.assertRaises(ValueError):
            predict(self.root, "contract", self.client)
        self.client.complete.assert_not_called()

    def test_single_step_has_the_same_closing_review_for_both_policies(self):
        self.steps = self.steps[:1]
        self.write_trace()
        requests = []
        for method in ("step_by_step", "step_by_step_early_stop"):
            client = Mock()
            client.complete.side_effect = [
                {"content": json.dumps({"candidates": [], "updates": "No supported error."})}, reply()
            ]
            result = predict(self.root, method, client)
            self.assertEqual(result["reviewed_steps"], 1)
            self.assertFalse(result["stopped_early"])
            self.assertIsNone(result["stop_step"])
            self.assertEqual(client.complete.call_count, 2)
            requests.append(client.complete.call_args_list)
        self.assertEqual(requests[0], requests[1])

    def test_no_implicit_client_and_empty_trace(self):
        for method in ("unknown", "full_trace", "contract"):
            with self.assertRaises(ValueError):
                predict(self.root, method)
        self.steps.clear()
        self.write_trace()
        for method in METHODS:
            result = predict(self.root, method, self.client)
            self.assertIsNone(result["origin"])
            self.assertEqual(result["evidence"], [])
            self.assertTrue(result["explanation"])
            self.assertNotIn("counterfactual", result)
            self.assertNotIn("earliest_reason", result)
            self.assertEqual(result["criterion"], CRITERION)
            if method in ("step_by_step", "step_by_step_early_stop"):
                self.assertEqual(result["reviewed_steps"], 0)
                self.assertFalse(result["stopped_early"])
                self.assertIsNone(result["stop_step"])
        self.client.complete.assert_not_called()

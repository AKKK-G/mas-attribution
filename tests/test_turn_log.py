"""Local evidence is bounded by the actual model decision, including batched calls."""
import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

from epistemic_mas.llm_client import LLMTruncatedResponse
from epistemic_mas.tool_contracts import current_schemas
from epistemic_mas.turn_log import TurnLog, export_turns, local_turn
from tests.test_protocol import call


class TurnLogTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.private = self.root / "private"
        self.audit = self.root / "audit"
        self.private.mkdir()
        self.audit.mkdir()
        self.log = TurnLog(self.private)
        self.toolset = current_schemas()
        self.tools = self.toolset["analyst"]
        self.messages = [{"role": "system", "content": "只读"},
                         {"role": "user", "content": "Check two tables."}]
        self.step = {"step_id": 2, "agent": "analyst", "output": {}}
        self.private_log = self.private / "model_turns.json"
        self.public_log = self.audit / "model_turns.json"
        (self.audit / "tools.json").write_text(json.dumps(self.toolset))

    def test_actual_request_snapshot_and_same_turn_batch(self):
        batch = call("list_assets")
        batch["tool_calls"].extend(call("inspect_schema", asset="a.csv")["tool_calls"])
        batch["content"] = None
        expected = deepcopy(self.messages)

        def invoke():
            # Request is durable before provider invocation. Mutable messages are not retained.
            self.assertEqual(json.loads(self.private_log.read_text())["turns"][0]["status"], "pending")
            return batch

        self.assertIsNone(self.log.latest_id(2))
        self.assertIs(self.log.capture(2, "analyst", self.messages, self.tools, invoke), batch)
        self.messages.extend([batch, {"role": "tool", "tool_call_id": "call_list_assets", "content": "ASSET-ONE"},
                              {"role": "tool", "tool_call_id": "call_inspect_schema", "content": "SCHEMA-TWO"}])
        report = call("report_findings", report="Have two observations.")
        self.log.capture(2, "analyst", self.messages, self.tools[-1:], lambda: report)
        self.log.capture(3, "orchestrator", [{"role": "user", "content": "SECRET-TASK"}],
                         self.toolset["orchestrator"], lambda: call("dispatch", target_role="analyst", brief="Retry"))
        self.assertEqual(self.log.latest_id(2), 2)
        turns = self.log.turns_for(2)
        turns[0]["response"]["tool_calls"].clear()
        self.assertEqual(len(self.log.turns_for(2)[0]["response"]["tool_calls"]), 2)
        export_turns(self.private, self.audit, [self.step])
        stored = json.loads(self.public_log.read_text())
        self.assertEqual(len(stored["messages"]), len(self.messages))
        self.assertNotIn("SECRET-TASK", self.public_log.read_text())
        first = local_turn(self.audit, 2, 1)
        self.assertEqual(first["messages"], expected)
        self.assertEqual(first["tools"], self.tools)
        self.assertEqual(first["response"], batch)
        second = local_turn(self.audit, 2, 2)
        self.assertEqual(second["messages"], self.messages)
        self.assertEqual(second["tools"], self.tools[-1:])
        self.assertEqual(second["response"], report)
        with self.assertRaises(ValueError):
            local_turn(self.audit, 2, 3)

    def test_truncation_error_and_retry_leave_only_public_fields(self):
        with self.assertRaises(LLMTruncatedResponse):
            self.log.capture(2, "analyst", self.messages, self.tools,
                             Mock(side_effect=LLMTruncatedResponse("SECRET-ERROR")))
        self.messages.append({"role": "user", "content": "Retry shorter."})
        no_calls = dict(role="assistant", content="  Public reply.\n", reasoning_content="SECRET-REASONING",
                        provider_headers="SECRET-HEADERS")
        self.log.capture(2, "analyst", self.messages, self.tools, lambda: no_calls)
        with self.assertRaises(TimeoutError):
            self.log.capture(2, "analyst", self.messages, self.tools, Mock(side_effect=TimeoutError("SECRET")))
        export_turns(self.private, self.audit, [self.step])
        for p in (self.private_log, self.public_log):
            self.assertNotIn("SECRET", p.read_text())
        self.assertEqual(local_turn(self.audit, 2, 1)["status"], "truncated")
        recovered = local_turn(self.audit, 2, 2)
        self.assertEqual(recovered["retry_of"], 1)
        self.assertEqual(recovered["response"], dict(role="assistant", content=no_calls["content"]))
        self.assertEqual(recovered["messages"], self.messages)
        self.assertEqual(local_turn(self.audit, 2, 3)["status"], "error")
        self.assertIsNone(local_turn(self.audit, 2, 3)["response"])

    def test_restore_and_replay_only_reachable_messages_without_original_arguments(self):
        original = call("report_findings", report="ORIGINAL")
        self.log.capture(2, "analyst", self.messages, self.tools, lambda: original)
        self.log.capture(3, "orchestrator", [{"role": "tool", "content": "ORIGINAL"}],
                         self.toolset["orchestrator"], lambda: call("submit", deliverable_version="v1"))
        prior = self.private_log.read_bytes()
        branch = self.root / "branch"
        branch.mkdir()
        trace = TurnLog(branch)
        step = dict(self.step, output=dict(action_type="report_findings", tool_call_id="call_report_findings",
                                          action_payload=dict(report="REPLACEMENT")))
        trace.restore(self.private, [step])
        trace.replay(4, "analyst", self.messages, self.tools, call("list_assets"))
        export_turns(branch, self.audit, [step, dict(self.step, step_id=4)])
        self.assertEqual(prior, self.private_log.read_bytes())
        self.assertNotIn("ORIGINAL", self.public_log.read_text())
        self.assertNotIn("replayed", self.public_log.read_text())
        self.assertNotIn("ORIGINAL", (branch / "model_turns.json").read_text())
        self.assertIn("REPLACEMENT", local_turn(self.audit, 2, 1)["response"]["tool_calls"][0]["function"]["arguments"])
        self.assertEqual(local_turn(self.audit, 4, 1)["response"], call("list_assets"))

    def test_no_invented_fallback_or_legacy_turns_and_preserved_optional_arguments(self):
        self.log.restore(self.root, [self.step])
        self.assertFalse(self.log.turns_for(2))
        blocked = call("report_build", status="BLOCKED", summary="Need more data.")
        blocked["tool_calls"][0]["function"]["arguments"] = '{ "status":"BLOCKED", "summary": "Need more data." }'
        self.log.capture(4, "implementer", self.messages, self.toolset["implementer"], lambda: blocked)
        self.log.capture(6, "implementer", self.messages, self.toolset["implementer"],
                         lambda: {"role": "assistant", "content": "No valid action."})
        first = {"step_id": 4, "agent": "implementer", "output": {
            "action_type": "report_build", "tool_call_id": "call_report_build",
            "action_payload": dict(status="BLOCKED", summary="Need more data.", deliverable_version="")}}
        fallback = {"step_id": 6, "agent": "implementer", "output": {"report_source": "harness"}}
        branch = TurnLog(self.audit)
        branch.restore(self.private, [first, fallback])
        self.assertEqual(branch.turns_for(4)[0]["response"], blocked)
        self.assertNotIn("tool_calls", branch.turns_for(6)[0]["response"])

    def test_published_hash_protects_turns_even_when_input_messages_are_unchanged(self):
        self.log.capture(2, "analyst", self.messages, self.tools, lambda: call("list_assets"))
        export_turns(self.private, self.audit, [self.step])
        data = self.public_log.read_bytes()
        manifest = self.audit / "task_public.json"
        manifest.write_text(json.dumps({"schema_version": "2.0", "model_turns_sha256": hashlib.sha256(data).hexdigest()}))
        self.assertEqual(local_turn(self.audit, 2, 1)["status"], "ok")
        self.public_log.write_bytes(data + b" ")
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            local_turn(self.audit, 2, 1)
        self.public_log.unlink()
        with self.assertRaises(ValueError):
            local_turn(self.audit, 2, 1)

    def test_modified_messages_menus_and_linked_files_are_rejected(self):
        self.log.capture(2, "analyst", self.messages, self.tools, lambda: call("list_assets"))
        export_turns(self.private, self.audit, [self.step])
        original = self.public_log.read_text()
        for field in ("input_message_refs", "available_tools"):
            record = json.loads(original)
            record["turns"][0][field][0] = "../../private"
            self.public_log.write_text(json.dumps(record))
            with self.subTest(field=field), self.assertRaises(ValueError):
                local_turn(self.audit, 2, 1)
        self.public_log.write_text(original.replace("Check two tables.", "See other task."))
        with self.assertRaises(ValueError):
            local_turn(self.audit, 2, 1)
        self.public_log.unlink()
        self.public_log.symlink_to(self.private_log)
        with self.assertRaises(ValueError):
            local_turn(self.audit, 2, 1)
        with self.assertRaises(ValueError):
            export_turns(self.private, self.audit, [self.step])

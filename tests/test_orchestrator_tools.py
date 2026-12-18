"""Small pure tests of dispatch, function envelopes and terminal submissions."""
import json
import unittest
from unittest.mock import Mock

from epistemic_mas.function_calls import FunctionCall
from epistemic_mas.orchestrator_tools import OrchestratorTools
from epistemic_mas.tool_contracts import current_schemas
from tests.test_protocol import call


class OrchestratorToolsTest(unittest.TestCase):
    def setUp(self):
        self.check = Mock(return_value=None)
        self.tools = OrchestratorTools(current_schemas()["orchestrator"], self.check)
        self.dispatched = {"step_id": 1, "agent": "orchestrator", "output": {
            "tool_call_id": "d1", "action_type": "dispatch",
            "action_payload": {"target_role": "analyst", "brief": "  Check.\n"},
        }}
        self.report = {"step_id": 2, "agent": "analyst", "visible_inputs": {"dispatch_from_step": 1},
                       "output": {"action_type": "report_findings", "action_payload": {
                           "report": "  Findings.\n", "private_notes": "SHOULD_NOT_APPEAR"}}}

    def test_envelope_validation(self):
        malformed = call("dispatch", brief="hi")["tool_calls"][0]
        for batch in ([malformed, malformed], [dict(malformed, id="")], [dict(malformed, type="other")],
                      [dict(malformed, function={})], [None], 4):
            with self.subTest(batch=batch), self.assertRaises(ValueError):
                FunctionCall.from_message({"tool_calls": batch})

    def test_bad_arguments_cannot_trigger_side_effects(self):
        for name, raw in [
            ("dispatch", '["not an object"]'), ("dispatch", '{'),
            ("dispatch", '{"target_role":"analyst","brief":"x","brief":"y"}'),
            ("dispatch", '{"target_role":"analyst","brief":"  "}'),
            ("dispatch", '{"target_role":"analyst","brief":false}'),
            ("dispatch", '{"target_role":"other","brief":"x"}'),
            ("dispatch", '{"target_role":"implementer","brief":"x"}'),
            ("submit", '{"deliverable_version":12}'),
            ("submit", '{"deliverable_version":"v","extra":"invalid"}'),
            ("write_script", '{}'),
        ]:
            with self.subTest(name=name, args=raw), self.assertRaises(ValueError):
                self.tools.execute(FunctionCall("bad", name, raw), [])
        self.check.assert_not_called()

    def test_exact_handoff_and_limited_replies(self):
        analyst, implementer = Mock(), Mock()
        self.assertTrue(self.tools.resume_dispatch([self.dispatched], {
            "analyst": analyst, "implementer": implementer}))
        analyst.assert_called_once_with(1, "  Check.\n")
        implementer.assert_not_called()
        with self.assertRaises(ValueError):
            self.tools.history([self.dispatched])
        history = self.tools.history([self.dispatched, self.report])
        self.assertEqual(history[1]["tool_call_id"], "d1")
        self.assertEqual(json.loads(history[1]["content"]),
                         {"from_role": "analyst", "step_id": 2, "report": "  Findings.\n"})
        self.report["visible_inputs"]["dispatch_from_step"] = 3
        with self.assertRaises(ValueError):
            self.tools.history([self.dispatched, self.report])

    def test_legacy_fallback_and_blocked_retry(self):
        self.dispatched["output"].pop("tool_call_id")
        steps = [self.dispatched, self.report]
        self.assertEqual(self.tools.history(steps)[1]["tool_call_id"], "orch_step_1")
        action = self.tools.execute(FunctionCall("d2", "dispatch",
                                    '{"target_role":"implementer","brief":"Build."}'), steps)
        steps.extend([{"agent": "orchestrator", "step_id": 3, "output": {
            "action_type": action.action, "action_payload": action.payload, "tool_call_id": "d2"}},
            {"agent": "implementer", "step_id": 4, "visible_inputs": {"dispatch_from_step": 3},
             "output": {"action_type": "report_build", "action_payload": {
                "status": "BLOCKED", "deliverable_version": "", "summary": "Need info."}}}])
        self.assertEqual(json.loads(self.tools.history(steps)[-1]["content"])["status"], "BLOCKED")
        self.assertEqual(self.tools.ready_versions(steps), [])
        self.assertEqual(self.tools.execute(FunctionCall("d3", "dispatch",
                         '{"target_role":"analyst","brief":"Recheck."}'), steps).action, "dispatch")

    def test_submission_rechecks_availability_and_integrity(self):
        steps = [{"agent": "implementer", "visible_inputs": {"deliverable_versions_created": ["v1"]},
                  "output": {"action_type": "report_build", "action_payload": {
                      "status": "READY", "deliverable_version": "v1"}}}]
        request = FunctionCall("final", "submit", '{"deliverable_version":"v1"}')
        self.assertEqual(self.tools.ready_versions(steps), ["v1"])
        self.check.return_value = "File changed while the model was deciding."
        with self.assertRaises(ValueError):
            self.tools.execute(request, steps)
        self.check.return_value = None
        self.assertEqual(self.tools.execute(request, steps).submitted_version, "v1")
        self.check.assert_called_with("v1", ["v1"])

"""DeepSeek wire-format checks with only urllib I/O replaced by a local fixture."""
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from epistemic_mas.llm_client import OpenAICompatClient
from epistemic_mas.three_role_runner import ThreeRoleEpistemicRunner
from tests.test_protocol import CODE, call


@unittest.skipUnless(sys.platform == "darwin", "Requires the local macOS sandbox")
class DispatchTransportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        source = self.root / "inputs"
        source.mkdir()
        (source / "data.csv").write_text("amount\n42\n")
        self.task = dict(task_id="wire", input_dir=str(source), question="Copy this CSV.",
                         expected_output_filename="result.csv", benchmark_domain="local")

    def execute(self, script, max_steps=19):
        requests = []
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "offline-fixture-key"}):
            client = OpenAICompatClient(provider="deepseek", base_url="https://offline.invalid",
                                        model="deepseek-flash", request_dir=self.root / "requests",
                                        max_calls=len(script), max_retries=0, disable_thinking=True)

        def respond(request, timeout):
            self.assertEqual(request.full_url, "https://offline.invalid/chat/completions")
            payload = json.loads(request.data)
            call_id, name, kwargs = script[len(requests)]
            requests.append(payload)
            self.assertIn(name, [item["function"]["name"] for item in payload["tools"]])
            message = call(name, **kwargs)
            message["tool_calls"][0]["id"] = call_id
            body = {"choices": [{"finish_reason": "tool_calls", "message": message}]}
            return io.BytesIO(json.dumps(body).encode())

        with patch("epistemic_mas.llm_client.build_opener") as opener:
            opener.return_value.open.side_effect = respond
            runner = ThreeRoleEpistemicRunner(self.task, self.root / "run", client,
                                              max_assignments=max_steps)
            record = runner.run_to_completion(grade=False)
        self.assertEqual(len(requests), len(script))
        return record, requests

    def test_dispatch_replies_reuse_original_ids_and_submit_is_terminal(self):
        probe = "  Inspect data.csv\n"
        dev = "\nCopy data.csv to result.csv.  "
        record, requests = self.execute([
            ("first-dispatch", "dispatch", dict(target_role="analyst", brief=probe)),
            ("inspect", "inspect_schema", dict(asset="data.csv")),
            ("found", "report_findings", dict(report="Column amount.")),
            ("second-dispatch", "dispatch", dict(target_role="implementer", brief=dev)),
            ("write", "write_script", dict(code=CODE)),
            ("build", "build_deliverable", dict(script_version="script_v1")),
            ("ready", "report_build", dict(status="READY", deliverable_version="deliverable_v1",
                                            summary="CSV built.")),
            ("final", "submit", dict(deliverable_version="deliverable_v1")),
        ])
        self.assertEqual(record["submitted_version"], "deliverable_v1")
        self.assertEqual(record["assignments"][-1]["output"]["action_type"], "submit")
        self.assertEqual(json.loads(requests[1]["messages"][1]["content"])["probe_brief"], probe)
        self.assertEqual(json.loads(requests[4]["messages"][1]["content"])["dev_brief"], dev)
        self.assertEqual(json.loads(requests[4]["messages"][1]["content"])["dispatch_from_step"], 4)
        expected = [
            ("first-dispatch", dict(from_role="analyst", step_id=2, report="Column amount.")),
            ("second-dispatch", dict(from_role="implementer", step_id=4, status="READY",
                                     deliverable_version="deliverable_v1", summary="CSV built.")),
        ]
        for i, (call_id, result) in enumerate(expected):
            sent, followup = record["assignments"][2*i], record["assignments"][2*i+2]
            self.assertEqual(sent["output"]["tool_call_id"], call_id)
            self.assertEqual(followup["visible_inputs"]["dispatch_result"], {
                "dispatch_from_step": sent["step_id"], "tool_call_id": call_id, "result": result})
        self.assertEqual(record["assignments"][-1]["output"]["tool_call_id"], "final")
        for index, count in [(0, 0), (3, 1), (7, 2)]:
            packet = requests[index]
            self.assertEqual({t["function"]["name"] for t in packet["tools"]}, {"dispatch", "submit"})
            messages = packet["messages"]
            self.assertEqual(len(messages), 2 + 2 * count)
            for offset, (call_id, report) in enumerate(expected[:count]):
                action, result = messages[2 + offset * 2:4 + offset * 2]
                self.assertEqual(action["role"], "assistant")
                self.assertEqual(action["tool_calls"][0]["id"], call_id)
                self.assertEqual(result["role"], "tool")
                self.assertEqual(result["tool_call_id"], call_id)
                self.assertEqual(json.loads(result["content"]), dict(report, step_id=(3, 7)[offset]))
            context = json.dumps(messages)
            for hidden in ("write_bytes", "distinct_non_null", "strict_score", "final_evaluation"):
                self.assertNotIn(hidden, context)

    def test_unexpected_argument_returns_error_to_same_call_before_redispatch(self):
        record, requests = self.execute([
            ("invalid", "dispatch", dict(target_role="analyst", brief="Bad request.", extra=True)),
            ("valid", "dispatch", dict(target_role="analyst", brief="Inspect data.csv.")),
        ], max_steps=1)
        rejection = requests[1]["messages"][-1]
        self.assertEqual(rejection["role"], "tool")
        self.assertEqual(rejection["tool_call_id"], "invalid")
        self.assertIs(json.loads(rejection["content"])["ok"], False)
        self.assertEqual(len(record["assignments"]), 1)
        self.assertEqual(record["assignments"][0]["output"]["action_payload"]["brief"], "Inspect data.csv.")
        self.assertIsNone(record["submitted_version"])

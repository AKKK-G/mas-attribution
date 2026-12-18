"""Exercise the Analyst's DeepSeek messages against a local, scripted HTTP transport."""
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from epistemic_mas.llm_client import OpenAICompatClient
from epistemic_mas.three_role_runner import ThreeRoleEpistemicRunner


def function(call_id, name, **args):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


def assign(call_id, text):
    return function(call_id, "dispatch", target_role="analyst", brief=text)


def report(call_id, text):
    return function(call_id, "report_findings", report=text)


class AnalystTransportTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = self.root / "run"
        source = self.root / "inputs"
        source.mkdir()
        (source / "data.csv").write_text("item,amount\nRAW_ONLY,42\n", encoding="utf-8")
        (source / "README.md").write_text("PRIVATE_DOCUMENT", encoding="utf-8")
        self.task = dict(task_id="probe", input_dir=str(source), question="PRIVATE_REQUEST",
                         expected_output_filename="result.csv", benchmark_domain="local")

    def execute(self, responses, *, max_steps=2, **options):
        requests = []
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "offline-fixture-key"}):
            client = OpenAICompatClient(provider="deepseek", model="deepseek-flash",
                                        base_url="https://offline.invalid", request_dir=self.root / "requests",
                                        max_calls=len(responses), max_retries=0, disable_thinking=True)

        def respond(request, timeout):
            self.assertEqual(request.full_url, "https://offline.invalid/chat/completions")
            batch = responses[len(requests)]
            requests.append(json.loads(request.data))
            message = {"role": "assistant", "content": "",
                       "tool_calls": batch if isinstance(batch, list) else [batch]}
            return io.BytesIO(json.dumps({"choices": [
                {"finish_reason": "tool_calls", "message": message}]}).encode())

        # None of these scripts dispatch the implementer. Keep the tests portable.
        with patch("epistemic_mas.llm_client.build_opener") as opener, \
                patch("epistemic_mas.three_role_runner.ImplementerSandbox", autospec=True) as sandbox:
            opener.return_value.open.side_effect = respond
            runner = ThreeRoleEpistemicRunner(self.task, self.run, client,
                                              max_assignments=max_steps, **options)
            (self.run / "frozen_artifacts").mkdir(exist_ok=True)
            sandbox.return_value.deliverables = {}
            sandbox.return_value.scripts = {}
            record = runner.run_to_completion(grade=False)
            sandbox.return_value.build_deliverable.assert_not_called()
        self.assertEqual(len(requests), len(responses))
        return record["assignments"], requests

    def test_batched_probes_independent_report_and_limited_history(self):
        text = "  Observed one row.\n"
        steps, packets = self.execute([
            assign("d1", "Check the data."),
            [function("schema", "inspect_schema", asset="data.csv"),
             function("rows", "sample_rows", asset="data.csv", n=1)],
            report("finish-1", text),
            assign("d2", "List the assets."),
            function("assets", "list_assets"),
            report("finish-2", "data.csv"),
        ], max_steps=4)
        for idx in (1, 2, 4, 5):
            packet = packets[idx]
            self.assertTrue({t["function"]["name"] for t in packet["tools"]} <= {
                "list_assets", "inspect_schema", "sample_rows", "profile_column",
                "check_join_key", "report_findings"})
            for secret in ("PRIVATE_REQUEST", "PRIVATE_DOCUMENT"):
                self.assertNotIn(secret, json.dumps(packet))
        self.assertIn("PRIVATE_DOCUMENT", json.dumps(packets[0]))
        probes, schema, rows = packets[2]["messages"][-3:]
        self.assertEqual([c["id"] for c in probes["tool_calls"]], ["schema", "rows"])
        self.assertEqual([m["tool_call_id"] for m in (schema, rows)], ["schema", "rows"])
        self.assertEqual(json.loads(schema["content"])["row_count"], 1)
        self.assertEqual(json.loads(rows["content"])["rows"][0]["item"], "RAW_ONLY")
        output = steps[1]["output"]
        self.assertEqual(output["tool_call_id"], "finish-1")
        self.assertEqual(output["action_payload"], {"report": text})
        self.assertEqual(steps[3]["output"]["tool_call_id"], "finish-2")
        calls = output["internal_tool_calls"]
        self.assertEqual([c["tool_call_id"] for c in calls], ["schema", "rows"])
        for internal, wire in zip(calls, (schema, rows)):
            stored = json.loads((self.run / internal["result_ref"]).read_text(encoding="utf-8"))
            self.assertEqual(stored["result"], json.loads(wire["content"]))
        delivered = packets[3]["messages"][-1]
        self.assertEqual(delivered["tool_call_id"], "d1")
        self.assertEqual(json.loads(delivered["content"])["report"], text)
        self.assertNotIn("RAW_ONLY", json.dumps(packets[3:]))
        context = json.loads(packets[4]["messages"][1]["content"])
        self.assertEqual(context["prior_own_reports"], [
            {"step_id": 3, "probe_brief": "Check the data.", "report": text}])
        self.assertEqual(context["probe_brief"], "List the assets.")

    def test_invalid_calls_cannot_stand_in_for_a_probe(self):
        malformed = function("bad-json", "list_assets")
        malformed["function"]["arguments"] = '{"asset":'
        steps, packets = self.execute([
            assign("d", "List the assets."),
            function("unknown", "read_all_files"),
            malformed,
            function("bad-type", "sample_rows", asset="data.csv", n=True),
            report("early", "I did not query anything."),
            function("real", "list_assets"),
            report("finish", "data.csv"),
        ])
        for idx, expected in enumerate(("unknown", "bad-json", "bad-type", "early"), 2):
            reply = packets[idx]["messages"][-1]
            self.assertEqual((reply["role"], reply["tool_call_id"]), ("tool", expected))
            self.assertIs(json.loads(reply["content"])["ok"], False)
        output = steps[1]["output"]
        self.assertEqual(output["tool_call_id"], "finish")
        self.assertEqual([p["tool_call_id"] for p in output["internal_tool_calls"]], ["real"])

    def test_combined_report_does_not_terminate_the_assignment(self):
        steps, packets = self.execute([
            assign("d", "Inspect."),
            function("p", "list_assets"),
            [function("rows", "sample_rows", asset="data.csv"), report("mixed", "Premature")],
            report("separate", "Confirmed."),
        ])
        replies = packets[-1]["messages"][-2:]
        self.assertEqual([m["tool_call_id"] for m in replies], ["rows", "mixed"])
        self.assertIs(json.loads(replies[-1]["content"])["ok"], False)
        self.assertEqual(steps[1]["output"]["tool_call_id"], "separate")
        self.assertEqual(steps[1]["output"]["action_payload"], {"report": "Confirmed."})

    def test_attempted_read_can_be_reported_as_unresolved(self):
        text = "The requested file was unavailable."
        steps, packets = self.execute([
            assign("d", "Check unavailable.csv."),
            function("attempt", "inspect_schema", asset="unavailable.csv"),
            report("blocked", text),
        ], max_profiler_queries_per_dispatch=1)
        reply = packets[-1]["messages"][-1]
        self.assertEqual(reply["tool_call_id"], "attempt")
        self.assertIs(json.loads(reply["content"])["ok"], False)
        self.assertEqual([fn["function"]["name"] for fn in packets[-1]["tools"]], ["report_findings"])
        output = steps[1]["output"]
        self.assertEqual(output["tool_call_id"], "blocked")
        self.assertEqual(output["action_payload"], {"report": text})
        self.assertEqual(output["internal_tool_calls"][0]["tool_call_id"], "attempt")

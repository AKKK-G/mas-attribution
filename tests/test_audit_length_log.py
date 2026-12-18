"""Check persistence boundaries, redaction and actual request limits on the common audit path."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from epistemic_mas.llm_client import OpenAICompatClient
from research.evaluation import _RecordedClient
from research.auditors import _ask, _ReadAccess
from research.audit_protocol import audit_definition
from tests.test_llm_truncation import response


class AuditLengthLogTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"ONEAPI_KEY": "private-key",
                                                 "ONEAPI_BASE_URL": "https://gateway.example.test/v1"}, clear=True))
        self.open = self.enterContext(patch("epistemic_mas.llm_client.build_opener")).return_value.open
        self.client = OpenAICompatClient(provider="oneapi", disable_thinking=True,
                                        request_dir=self.root / "tmp", max_retries=0)
        self.calls = self.root / "audit_calls"
        self.logger = _RecordedClient(self.client, self.calls, "full")
        self.length = self.calls / "truncations.jsonl"
        self.access = _ReadAccess(self.root, [], {})

    def test_oneapi_visible_read_text_round_trips_verbatim_in_logs_and_wire_history(self):
        schema = {"name": "read_artifact", "parameters": {
            "properties": {"path": {"type": "string"}}, "required": ["path"]}}
        access = _ReadAccess(self.root, [{"type": "function", "function": schema}],
                             {"events": [{"artifacts": [{"path": "script.py"}]}]})
        purpose = "核对脚本中的聚合条件。"
        contents = [f"  {purpose}\n", None, "", "  \t\n"]
        calls = [{"id": f"call_{i}", "type": "function", "function": {
            "name": "read_artifact", "arguments": '{"path":"script.py"}'}} for i in range(len(contents))]
        self.open.side_effect = [
            response("tool_calls", {"content": content, "tool_calls": [call], "reasoning_content": "hidden"})
            for content, call in zip(contents, calls)
        ] + [response("stop", {"content": '{"valid":true}'})]
        with patch("research.artifacts.read_artifact", return_value={"text": "SCRIPT_EVIDENCE"}):
            self.assertEqual(_ask(self.logger, "stage", {}, access), '{"valid":true}')
        requests = [json.loads(c.args[0].data) for c in self.open.call_args_list]
        records = [json.loads(path.read_text()) for path in sorted(self.calls.glob("*.json"))]
        self.assertEqual([r["response"] for r in records[:-1]], contents)
        self.assertEqual([r["tool_content_present"] for r in records[:-1]], [True, False, False, False])
        self.assertTrue(all("tool_content_violation" not in r for r in records))
        self.assertNotIn(purpose, json.dumps(requests[0], ensure_ascii=False))
        self.assertNotIn("hidden", json.dumps(records))
        for index, (req, record) in enumerate(zip(requests, records, strict=True)):
            self.assertEqual(req["messages"], record["request"]["messages"])
            self.assertEqual([m for m in req["messages"] if m["role"] == "assistant"],
                             [{"role": "assistant", "content": contents[i], "tool_calls": [calls[i]]}
                              for i in range(index)])
            self.assertEqual(req["max_tokens"], 4096)
            self.assertEqual(record["request"]["max_tokens"], 4096)
            self.assertEqual(req["response_format"], {"type": "json_object"})
            self.assertEqual(req["thinking"], {"type": "disabled"})
        history = requests[-1]["messages"]
        results = [m for m in history if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in results], [call["id"] for call in calls])
        self.assertTrue(all("SCRIPT_EVIDENCE" in m["content"] for m in results))

    def test_cutoff_stays_private_while_the_replacement_has_a_correction(self):
        self.open.side_effect = [
            response("length", {"content": "fragment private-key", "reasoning_content": "hidden"}, 4096),
            response("stop", {"content": '{"valid":true}'}, 4)]
        self.assertEqual(_ask(self.logger, "stage", {"task":"full"}, self.access), '{"valid":true}')
        first, retry = [json.loads(c.args[0].data) for c in self.open.call_args_list]
        self.assertEqual([first["max_tokens"], retry["max_tokens"]], [4096, 4096])
        self.assertEqual(retry["messages"][:-1], first["messages"])
        self.assertIn("Do not call tools", retry["messages"][-1]["content"])
        self.assertNotIn("fragment", json.dumps(retry))
        self.assertTrue(self.client.auto_expand_on_truncation)
        self.assertTrue(first["messages"][0]["content"].startswith(audit_definition(reads=False)))
        self.assertNotIn("fragment", (self.calls/"001.json").read_text())
        self.assertNotIn("private-key", self.length.read_text())
        self.assertNotIn("hidden", self.length.read_text())
        item = json.loads(self.length.read_text())
        self.assertEqual((item["request_number"], item["max_tokens"]), (1,4096))
        self.assertIn("fragment", item["content"])
        self.assertEqual(self.length.stat().st_mode & 0o077, 0)
        self.assertIsNone(self.client.on_truncation)

    def test_provider_length_failure_does_not_execute_incomplete_call(self):
        self.open.side_effect = [response("length", {"tool_calls": [{"function":{
            "name":"read_material", "arguments":'{"asset":"incomplete'}}]}, 4096) for _ in range(2)]
        with self.assertRaisesRegex(RuntimeError, "still truncated"):
            _ask(self.logger, "stage", {}, self.access)
        items = list(map(json.loads, self.length.read_bytes().splitlines()))
        self.assertEqual([x["max_tokens"] for x in items], [4096, 4096])
        self.assertEqual([x["request_number"] for x in items], [1, 2])
        self.assertEqual(self.access.observations, [])
        self.assertIsNone(self.client.on_truncation)
        self.assertEqual(json.loads((self.calls/"001.json").read_text())["status"], "truncated")
        self.assertEqual(self.open.call_count, 2)

    def test_six_section_methods_drop_text_of_truncated_formal_submission(self):
        for method in ("two_stage", "all_at_once"):
            with self.subTest(method=method):
                self.open.return_value = response("length", {"content": "DISCARD\n{\"candidates\":"}, 4096)
                logger = _RecordedClient(self.client, self.calls / method, "full", method=method)
                with self.assertRaisesRegex(RuntimeError, "LLMTruncatedResponse"):
                    logger.complete(messages=[{"role": "user", "content": method}], tools=[],
                                    temperature=0.0, max_tokens=None)
                log = logger.path / "truncations.jsonl"
                row = json.loads(log.read_bytes())
                self.assertEqual(row["finish_reason"], "length")
                self.assertIsNone(row["content"])
                self.assertNotIn("DISCARD", log.read_text())

    def test_stream_recovery_keeps_private_checkpoints_out_of_future_requests(self):
        from tests.test_audit_stream import sse, start_call
        from research.providers import audit_deepseek
        with patch.dict(os.environ, {"MAS_DEEPSEEK_PROVIDER": "oneapi"}):
            client = audit_deepseek("deepseek-v4-flash", self.root / "cache", 2)
        logger = _RecordedClient(client, self.calls, "full", method="all_at_once")
        self.open.side_effect = [
            sse({"content": "cut-off private-key", "reasoning_content": "UNEXPOSED"},
                {"tool_calls": [start_call(0, '{"path":"partial')]}, finish="length"),
            sse({"content": 'prefix\n{"valid":true}'})]
        from research.auditors import _complete
        out = _complete(logger, "instructions", {}, self.access, decode=None, hint="",
                        max_tokens=4096, method="all_at_once")
        self.assertEqual(out, '{"valid":true}')
        self.assertEqual(client.call_count, 2)
        self.assertFalse(client.auto_expand_on_truncation)
        self.assertIsNone(client.on_stream_snapshot)
        self.assertEqual(self.access.observations, [])
        partial, final = [json.loads(f.read_text()) for f in sorted((self.calls / "stream").glob("*.json"))]
        self.assertEqual((partial["request_number"], partial["attempt"], partial["finish_reason"]), (1, 1, "length"))
        self.assertTrue(partial["complete"] and partial["terminal"])
        self.assertIn("cut-off", partial["content"])
        self.assertNotIn("private-key", json.dumps(partial))
        self.assertNotIn("UNEXPOSED", json.dumps(partial))
        self.assertEqual((final["request_number"], final["attempt"], final["finish_reason"]), (2, 2, "stop"))
        self.assertNotIn("content", final)
        self.assertNotIn("cut-off", (self.calls / "002.json").read_text())
        self.assertNotIn("prefix", (self.calls / "002.json").read_text())

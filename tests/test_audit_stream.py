"""Offline SSE tests at the same provider boundary used by the blind auditors."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from epistemic_mas.chat_stream import StreamError, read_chat_stream
from epistemic_mas.llm_client import LLMProviderError, LLMTruncatedResponse
from research.auditors import _ask_sections, _ReadAccess
from research.evaluation import _RecordedClient
from research.providers import audit_deepseek, deepseek


class EventStream(io.BytesIO):
    headers = {"Content-Type": "text/event-stream; charset=utf-8"}

    def read(self, size=-1):
        if size < 0:
            raise AssertionError("The audit client must not buffer the entire stream before parsing.")
        return super().read(size)


def sse(*deltas, finish="stop", done=True):
    events = [": keep-alive"]
    for delta, reason in [({"role": "assistant"}, None), *((d, None) for d in deltas), ({}, finish)]:
        choice = {"index": 0, "delta": delta, "finish_reason": reason}
        events.append("data: " + json.dumps({"model": "deepseek-v4-flash", "choices": [choice], "usage": None},
                                           ensure_ascii=False))
    events.append('data: {"choices":[],"usage":{"prompt_tokens":13,"completion_tokens":5,"total_tokens":18}}')
    if done:
        events.append("data: [DONE]")
    return EventStream(("\r\n\r\n".join(events) + "\r\n\r\n").encode())


def start_call(index, arguments):
    return {"index": index, "id": f"call_{index}", "type": "function",
            "function": {"name": "read_artifact", "arguments": arguments}}


class AuditStreamTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"MAS_DEEPSEEK_PROVIDER": "oneapi", "ONEAPI_KEY": "fixture-key",
                                                 "ONEAPI_BASE_URL": "https://gateway.example.test/v1"},
                                     clear=True))
        self.enterContext(patch("research.providers.PROJECT_ROOT", self.root))
        self.enterContext(patch("epistemic_mas.llm_client.time.sleep"))
        self.open = self.enterContext(patch("epistemic_mas.llm_client.build_opener")).return_value.open
        self.model = "deepseek-v4-flash"
        self.cache = self.root / "cache"
        self.client = audit_deepseek(self.model, self.cache, 10)
        self.messages = [{"role": "user", "content": "test"}]

    def test_interleaved_calls_reach_audit_history_and_logs_after_assembly(self):
        tools = [{"type": "function", "function": {"name": "read_artifact", "parameters": {
            "properties": {"path": {"type": "string"}}, "required": ["path"]}}}]
        access = _ReadAccess(self.root, tools, {})
        recorder = _RecordedClient(self.client, self.root / "log", "full", method="all_at_once")
        self.open.side_effect = [
            sse({"content": "  检查"}, {"content": "两份文件。\n"},
                {"tool_calls": [start_call(0, '{"path":"数'), start_call(1, '{"path":')]},
                {"tool_calls": [{"index": 1, "function": {"arguments": '"b.csv"}'}},
                                {"index": 0, "function": {"arguments": '据.csv"}'}}]},
                finish="tool_calls"),
            sse({"content": '依据如下。\n{"explanation":"已'}, {"content": '确认"}'}),
        ]
        with patch.object(access, "_read", return_value={"ok": True}) as inspect:
            result = _ask_sections(recorder, "all_at_once", {}, access, profile="full",
                                   unit="model_decision", decode=json.loads)
        self.assertEqual(result, {"explanation": "已确认"})
        self.assertEqual(inspect.call_count, 2)
        self.assertEqual(self.open.call_count, 2)
        history = json.loads(self.open.call_args.args[0].data)["messages"]
        self.assertEqual(history[-3]["content"], "  检查两份文件。\n")
        calls = history[-3]["tool_calls"]
        self.assertEqual([c["id"] for c in calls], ["call_0", "call_1"])
        self.assertEqual([c["function"]["arguments"] for c in calls], ['{"path":"数据.csv"}', '{"path":"b.csv"}'])
        self.assertEqual([m["tool_call_id"] for m in history[-2:]], ["call_0", "call_1"])
        logged = json.loads((recorder.path / "001.json").read_bytes())
        self.assertEqual(logged["response"], history[-3]["content"])
        self.assertEqual(logged["response_tool_calls"], calls)
        self.assertEqual(json.loads((recorder.path / "002.json").read_bytes())["response"], '{"explanation":"已确认"}')
        self.assertEqual(self.client.usage["network"]["total_tokens"], 36)

    def test_unterminated_response_retries_without_replaying_partial_output(self):
        self.open.side_effect = [
            sse({"content": "partial", "tool_calls": [start_call(0, '{"path":"x.csv"}')]},
                finish="tool_calls", done=False),
            sse({"content": "complete"}),
        ]
        reply = self.client.complete(self.messages, [], max_tokens=393216)
        self.assertEqual(reply["content"], "complete")
        self.assertFalse(reply.get("tool_calls"))
        first, retry = self.open.call_args_list
        self.assertEqual(first.args[0].data, retry.args[0].data)
        self.assertEqual(self.client.call_count, 2)
        self.assertEqual(self.client.usage["network"]["completion_tokens"], 5)
        self.assertEqual(len(list(self.cache.glob("*.json"))), 1)
        self.assertEqual(self.client.complete(self.messages, [], max_tokens=393216), reply)
        self.assertEqual(self.open.call_count, 2)

    def test_periodic_snapshots_mask_credentials_and_exclude_reasoning_and_tool_arguments(self):
        snapshots, progress = [], []
        self.client.on_stream_snapshot = snapshots.append
        self.client.on_stream_progress = progress.append
        note = "检查 fixture-key Bearer confidential"
        argument = '{"path":"private.csv"}'
        self.open.return_value = sse({"content": "检查 fixture-", "reasoning_content": "internal"},
                                     {"content": "key Bearer confidential"},
                                     {"tool_calls": [start_call(0, argument)]},
                                     *({"content": "字"} for _ in range(1020)), finish="tool_calls")
        result = self.client.complete(self.messages, [])
        self.assertEqual(result["tool_calls"][0]["function"]["arguments"], argument)
        self.assertEqual(progress, [1, 1024])
        self.assertEqual([r["chunks"] for r in snapshots], [1, 256, 512, 768, 1024, 1026])
        for r in snapshots:
            self.assertEqual(r["request_hash"], self.client.last_call["request_hash"])
            self.assertEqual(r["attempt"], 1)
            self.assertEqual(r["complete"], r is snapshots[-1])
            self.assertEqual(r["terminal"], r is snapshots[-1])
        self.assertEqual(snapshots[1]["content"], "检查 [REDACTED] [REDACTED]" + "字" * 252)
        self.assertEqual(snapshots[-1]["content_chars"], len(note) + 1020)
        self.assertEqual(snapshots[-1]["tool_argument_chars"], len(argument))
        self.assertEqual(snapshots[-1]["reasoning_chars"], len("internal"))
        self.assertEqual(snapshots[-1]["finish_reason"], "tool_calls")
        for private in ("fixture-key", "confidential", "internal", "private.csv", "reasoning_content"):
            self.assertNotIn(private, json.dumps(snapshots))
        self.assertEqual(self.client.complete(self.messages, []), result)
        self.assertEqual(len(snapshots), 6)

    def test_snapshots_reset_on_connection_error_and_stream_retry(self):
        snapshots = []
        self.client.on_stream_snapshot = snapshots.append
        self.open.side_effect = [
            TimeoutError("private connection message"),
            sse({"content": "visible fragment", "reasoning_content": "private reasoning",
                 "tool_calls": [start_call(0, "private argument")]}, finish="tool_calls", done=False),
            sse({"content": "final"}),
        ]
        self.assertEqual(self.client.complete(self.messages, [])["content"], "final")
        end = [r for r in snapshots if r["terminal"]]
        self.assertEqual([r["attempt"] for r in end], [1, 2, 3])
        self.assertEqual([r["complete"] for r in end], [False, False, True])
        self.assertEqual([r["content"] for r in end], ["", "visible fragment", "final"])
        self.assertEqual([r["chunks"] for r in end], [0, 4, 4])
        self.assertEqual([r["reasoning_chars"] for r in end], [0, len("private reasoning"), 0])
        self.assertEqual([r["tool_argument_chars"] for r in end], [0, len("private argument"), 0])
        self.assertEqual({r["request_hash"] for r in snapshots}, {self.client.last_call["request_hash"]})
        self.assertNotIn("private", json.dumps(snapshots))

    def test_explicit_single_cap_returns_truncation_to_caller_after_last_snapshot(self):
        snapshots = []
        self.client.on_stream_snapshot = snapshots.append
        self.client.auto_expand_on_truncation = False
        self.open.return_value = sse({"content": 'partial {"api_key":"private-fragment'}, finish="length")
        with self.assertRaises(LLMTruncatedResponse):
            self.client.complete(self.messages, [], max_tokens=4096)
        self.open.assert_called_once()
        self.assertTrue(snapshots[-1]["complete"])
        self.assertTrue(snapshots[-1]["terminal"])
        self.assertEqual(snapshots[-1]["finish_reason"], "length")
        self.assertNotIn("private-fragment", json.dumps(snapshots))
        self.assertEqual(list(self.cache.glob("*.json")), [])

    def test_snapshot_failure_is_not_a_transport_retry(self):
        def broken(row):
            raise OSError("sensitive diagnostic detail")
        self.client.on_stream_snapshot = broken
        self.open.return_value = sse({"content": "visible"})
        with self.assertRaisesRegex(LLMProviderError, "Could not record stream progress") as error:
            self.client.complete(self.messages, [])
        self.assertNotIn("sensitive", str(error.exception))
        self.open.assert_called_once()

    def test_disconnects_exhaust_transport_retries_without_caching_partial_calls(self):
        self.open.side_effect = [EventStream(b'data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n')
                                 for _ in range(3)]
        with self.assertRaises(LLMProviderError):
            self.client.complete(self.messages, [])
        self.assertEqual(self.open.call_count, 3)
        self.assertEqual(self.client.call_count, 3)
        self.assertEqual(list(self.cache.glob("*.json")), [])

    def test_invalid_events_cannot_produce_a_valid_report_or_partial_tool(self):
        error = EventStream(b'data: {"error":{"message":"service unavailable"}}\n\ndata: [DONE]\n\n')
        for stream in (
            error,
            sse({"content": '{"candidates":[]}'}, finish=None),
            sse({"tool_calls": [start_call(1, "{}")]}, finish="tool_calls"),
            sse({"tool_calls": [start_call(0, "{")]},
                {"tool_calls": [{"index": 0, "id": "different-id", "function": {"arguments": "}"}}]},
                finish="tool_calls"),
        ):
            with self.subTest(stream=stream), self.assertRaises(StreamError):
                read_chat_stream(stream)

    def test_empty_tool_note_distinct_from_missing_and_reasoning_separate(self):
        for note in (None, "", "   \n"):
            with self.subTest(note=note):
                body = read_chat_stream(sse({"content": note, "reasoning_content": "internal"},
                                            {"tool_calls": [start_call(0, "{}")]}, finish="tool_calls"))
                message = body["choices"][0]["message"]
                self.assertEqual(message["content"], note)
                self.assertEqual(message["reasoning_content"], "internal")
                self.assertEqual(body["usage"]["total_tokens"], 18)

    def test_length_preserves_usage_and_redacted_fragment_without_accepting_call(self):
        records = []
        self.client.on_truncation = records.append
        self.open.return_value = sse({"content": "fixture-"}, {"content": "key"},
                                     {"tool_calls": [start_call(0, '{"path":"incom')]},
                                     {"tool_calls": [{"index": 0, "function": {"arguments": "plete"}}]},
                                     finish="length")
        with self.assertRaises(LLMTruncatedResponse):
            self.client.complete(self.messages, [], max_tokens=393216)
        self.open.assert_called_once()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["finish_reason"], "length")
        self.assertNotIn("fixture-key", json.dumps(records))
        self.assertEqual(records[0]["usage"]["completion_tokens"], 5)
        self.assertEqual(records[0]["tool_calls"], [{"name": "read_artifact", "arguments": '{"path":"incomplete'}])
        self.assertEqual(list(self.cache.glob("*.json")), [])

    def test_audit_and_execution_have_distinct_cache_entries(self):
        agent = deepseek(self.model, self.cache, 10)
        self.open.side_effect = [io.BytesIO(b'{"choices":[{"finish_reason":"stop","message":{"content":"agent"}}]}'),
                                 sse({"content": "audit"})]
        self.assertEqual(agent.complete(self.messages, [])["content"], "agent")
        self.assertEqual(self.client.complete(self.messages, [])["content"], "audit")
        self.assertNotEqual(self.client.last_call["request_hash"], agent.last_call["request_hash"])
        self.assertEqual(self.client.complete(self.messages, [])["content"], "audit")
        self.assertEqual(self.open.call_count, 2)
        self.assertEqual(self.client.usage["network"]["total_tokens"], 18)
        self.assertEqual(self.client.usage["cache"]["total_tokens"], 18)

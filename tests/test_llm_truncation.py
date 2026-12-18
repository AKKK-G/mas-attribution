"""Exercise per-attempt truncation reporting with simulated responses only."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from epistemic_mas.llm_client import LLMProviderError, LLMTruncatedResponse, OpenAICompatClient


def response(reason, message=None, tokens=0):
    choice = {"finish_reason": reason, "message": message, "metadata": "private-choice"}
    body = {"choices": [choice], "usage": {"completion_tokens": tokens, "extra": "private-usage"}}
    return io.BytesIO(json.dumps(body).encode())


class TruncationTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"ONEAPI_KEY": "private-client",
                                                 "ONEAPI_BASE_URL": "https://gateway.example.test/v1"}, clear=True))
        self.open = self.enterContext(patch("epistemic_mas.llm_client.build_opener")).return_value.open
        self.client = OpenAICompatClient(provider="oneapi", disable_thinking=True,
                                         request_dir=self.path, max_retries=0)
        self.messages = [{"role": "user", "content": "private-request"}]

    def test_provider_default_omits_field_and_keeps_separate_cache(self):
        self.open.side_effect = [response("stop", {"content": "default"}),
                                 response("stop", {"content": "provider"})]
        self.assertEqual(self.client.complete(self.messages, [])["content"], "default")
        for _ in range(2):
            reply = self.client.complete(self.messages, [], max_tokens=None)
            self.assertEqual(reply["content"], "provider")
        default, delegated = [json.loads(c.args[0].data) for c in self.open.call_args_list]
        self.assertEqual(default.pop("max_tokens"), 1800)
        self.assertEqual(delegated, default)
        self.assertNotIn("max_tokens", delegated)
        cache = self.path / (self.client.last_call["request_hash"] + ".json")
        self.assertEqual(json.loads(cache.read_text())["request"], delegated)
        self.assertEqual(self.client.cache_hits, 1)
        self.assertEqual(self.client.call_count, 2)

    def test_provider_truncation_without_explicit_limit_is_logged_once(self):
        records = []
        self.client.on_truncation = records.append
        self.open.return_value = response("length", {"content": "partial"}, 8192)
        with self.assertRaises(LLMTruncatedResponse):
            self.client.complete(self.messages, [], max_tokens=None)
        self.assertEqual(self.open.call_count, 1)
        self.assertNotIn("max_tokens", json.loads(self.open.call_args.args[0].data))
        self.assertEqual(len(records), 1)
        self.assertIsNone(records[0]["max_tokens"])
        self.assertEqual(records[0]["usage"]["completion_tokens"], 8192)

    def test_reasoning_minimum_only_applies_to_explicit_token_budgets(self):
        client = OpenAICompatClient(provider="oneapi", model="deepseek-reasoner",
                                    request_dir=self.path)
        self.open.side_effect = [response("stop", {"content": "ok"}) for _ in range(2)]
        client.complete(self.messages, [], max_tokens=None)
        client.complete(self.messages, [], max_tokens=4096)
        delegated, explicit = [json.loads(c.args[0].data) for c in self.open.call_args_list]
        self.assertNotIn("max_tokens", delegated)
        self.assertEqual(explicit["max_tokens"], 16384)

    def test_retry_success_does_not_hide_initial_truncation(self):
        self.assertIsNone(self.client.on_truncation)
        records = []
        self.client.on_truncation = records.append
        self.open.side_effect = [
            response("length", {
                "content": "Partial private-client sk-private-key Authorization: Bearer private-bearer",
                "tool_calls": [{"id": "private-id", "function": {
                    "name": "read_material", "arguments": '{"path":"abc","api_key":"private-argument',
                    "metadata": "private-function"}}],
                "reasoning_content": "private-reasoning",
            }, 4096),
            response("stop", {"content": "ok"}, 1),
            response("length", None, 4096),
        ]
        for _ in range(2):  # The successful retry is cached, the failed attempt is not.
            self.assertEqual(self.client.complete(self.messages, [], max_tokens=4096)["content"], "ok")
        record, second = records
        self.assertEqual(record["finish_reason"], "length")
        self.assertEqual(record["max_tokens"], 4096)
        self.assertEqual(record["usage"]["completion_tokens"], 4096)
        self.assertEqual(record["request_hash"], second["request_hash"])
        self.assertTrue(record["content"].startswith("Partial"))
        self.assertEqual(record["tool_calls"], [
            {"name": "read_material", "arguments": '{"path":"abc","api_key":"[REDACTED]'}])
        self.assertIsNone(second["content"])
        self.assertNotIn("private-", json.dumps(records))
        self.assertEqual(self.open.call_count, 3)
        self.assertEqual(self.client.cache_hits, 1)

    def test_both_attempts_logged_and_original_error_propagated(self):
        records = []
        self.client.on_truncation = records.append
        self.open.side_effect = [
            response("length", {"content": "Authorization: Basic private-basic"}, 4096),
            response("length", {"content": 'Bearer private-token {"access_token": "private-token"}',
                                "tool_calls": [None, {}, {"function": {"name": "read_artifact"}}]}, 8192),
        ]
        with self.assertRaises(LLMTruncatedResponse) as raised:
            self.client.complete(self.messages, [], max_tokens=4096)
        self.assertEqual([r["max_tokens"] for r in records], [4096, 8192])
        self.assertEqual([r["usage"]["completion_tokens"] for r in records], [4096, 8192])
        self.assertEqual(self.client.usage["network"]["completion_tokens"], 12288)
        self.assertNotIn("private-", json.dumps(records) + str(raised.exception))
        self.assertEqual(list(self.path.glob("*.json")), [])

    def test_sink_failure_cannot_leak_content_or_trigger_http_retry(self):
        def broken(_):
            raise OSError("private-details")

        self.client.on_truncation = broken
        self.open.return_value = response("length", {"content": "partial"})
        with self.assertRaises(LLMProviderError) as raised:
            self.client.complete(self.messages, [], max_tokens=4096)
        self.assertNotIn("private-", str(raised.exception))
        self.assertEqual(self.open.call_count, 1)

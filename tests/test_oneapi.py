"""Use only temporary dotenv files and simulated OpenAI-compatible responses."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from epistemic_mas.llm_client import LLMProviderError
from research.providers import audit_deepseek, configuration, connection, deepseek
from tests.test_audit_stream import sse


class OneAPITest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp)
        self.env = self.root / ".env"
        self.cache = self.root / "requests"
        self.enterContext(patch("research.providers.PROJECT_ROOT", self.root))
        self.enterContext(patch.dict(os.environ, {"ONEAPI_BASE_URL": "https://gateway.example.test/v1"}, clear=True))
        self.opener = self.enterContext(patch("epistemic_mas.llm_client.build_opener")).return_value
        self.opener.open.return_value = io.BytesIO(json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "OK"}}],
            "usage": {"completion_tokens_details": {"reasoning_tokens": 0}},
        }).encode())

    def test_oneapi_request_and_private_key_isolation(self):
        self.env.write_text("MAS_DEEPSEEK_PROVIDER=oneapi\nONEAPI_KEY=dotenv-fixture\n"
                            "DEEPSEEK_API_KEY=direct-fixture\n")
        os.environ["ONEAPI_KEY"] = "shell-fixture"
        files, model = configuration()
        self.assertEqual(files, [self.env])
        self.assertEqual(model, "deepseek-v4-flash")
        self.assertTrue(connection().key_configured())
        client = deepseek(model, self.cache, 1)
        tools = [{"type": "function", "function": {"name": "list_assets"}}]
        client.complete([{"role": "user", "content": "test"}], tools)
        request, = self.opener.open.call_args.args
        self.assertEqual(self.opener.open.call_args.kwargs["timeout"], 60)
        self.assertEqual(request.full_url, "https://gateway.example.test/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer shell-fixture")
        payload = json.loads(request.data)
        self.assertEqual(payload["model"], "deepseek-v4-flash")
        self.assertEqual(payload["thinking"], {"type": "disabled"})
        self.assertNotIn("enable_thinking", payload)
        self.assertFalse(payload.get("stream"))
        self.assertNotIn("stream_options", payload)
        self.assertNotIn("response_format", payload)
        self.assertEqual(payload["tools"], tools)
        for file in self.cache.iterdir():
            self.assertNotIn(b"fixture", file.read_bytes())

    def test_audit_json_mode_preserves_native_tools_and_survives_length_retry(self):
        from research.auditors import _ReadAccess, _complete
        self.env.write_text("MAS_DEEPSEEK_PROVIDER=oneapi\nONEAPI_KEY=dotenv-fixture\n")
        client = audit_deepseek(connection().model, self.cache, 2)
        tools = [{"type": "function", "function": {"name": "read_artifact"}}]
        self.opener.open.side_effect = [
            sse({"content": "{"}, finish="length"),
            sse({"content": "{}"}),
        ]
        self.assertFalse(client.auto_expand_on_truncation)
        answer = _complete(client, "Return JSON", {}, _ReadAccess(self.root, tools, {}),
                           decode=None, hint="", max_tokens=4096)
        self.assertEqual(answer, "{}")
        self.assertEqual(self.opener.open.call_count, 2)
        first, retry = [json.loads(c.args[0].data) for c in self.opener.open.call_args_list]
        self.assertEqual(first["messages"], retry["messages"][:-1])
        self.assertIn("native tool call", retry["messages"][-1]["content"])
        for call in self.opener.open.call_args_list:
            self.assertEqual(call.kwargs["timeout"], 900)
            payload = json.loads(call.args[0].data)
            self.assertEqual(payload["max_tokens"], 4096)
            self.assertEqual(payload["response_format"], {"type": "json_object"})
            self.assertEqual(payload["tools"], tools)
            self.assertEqual(payload["thinking"], {"type": "disabled"})
            self.assertTrue(payload["stream"])
            self.assertEqual(payload["stream_options"], {"include_usage": True})

    def test_audit_transport_retry_uses_same_timeout_for_both_providers(self):
        for provider, key in (("oneapi", "ONEAPI_KEY"), ("deepseek", "DEEPSEEK_API_KEY")):
            with self.subTest(provider=provider), patch("epistemic_mas.llm_client.time.sleep"):
                self.env.write_text(f"MAS_DEEPSEEK_PROVIDER={provider}\n{key}=dotenv-fixture\n")
                client = audit_deepseek(connection().model, self.cache / provider, 2)
                self.opener.open.reset_mock()
                self.opener.open.side_effect = [
                    TimeoutError(),
                    sse({"content": "OK"}),
                ]
                self.assertEqual(client.complete([{"role": "user", "content": "audit"}], [])["content"], "OK")
                self.assertEqual([call.kwargs["timeout"] for call in self.opener.open.call_args_list],
                                 [900, 900])
                for call in self.opener.open.call_args_list:
                    payload = json.loads(call.args[0].data)
                    self.assertTrue(payload["stream"])
                    self.assertEqual(payload["stream_options"], {"include_usage": True})

    def test_oneapi_cannot_fall_back_to_direct_api_credentials(self):
        self.env.write_text("MAS_DEEPSEEK_PROVIDER=oneapi\nDEEPSEEK_API_KEY=direct-fixture\n")
        self.assertFalse(connection().key_configured())
        with self.assertRaisesRegex(LLMProviderError, "ONEAPI_KEY"):
            deepseek(connection().model, self.cache, 1)
        self.opener.open.assert_not_called()

    def test_existing_direct_config_still_uses_its_own_key_and_endpoint(self):
        self.env.write_text("MAS_DEEPSEEK_CONFIG=shared.env\n")
        (self.root / "shared.env").write_text("DEEPSEEK_API_KEY=direct-fixture\n")
        config = connection()
        self.assertEqual((config.provider, config.model), ("deepseek", "deepseek-flash"))
        client = deepseek(config.model, self.cache, 1)
        client.complete([{"role": "user", "content": "test"}], [])
        request, = self.opener.open.call_args.args
        self.assertEqual(self.opener.open.call_args.kwargs["timeout"], 180)
        self.assertEqual(request.get_header("Authorization"), "Bearer direct-fixture")
        self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")

    def test_no_implicit_oneapi_gateway(self):
        del os.environ["ONEAPI_BASE_URL"]
        self.env.write_text("MAS_DEEPSEEK_PROVIDER=oneapi\nONEAPI_KEY=dotenv-fixture\n")
        with self.assertRaisesRegex(LLMProviderError, "ONEAPI_BASE_URL"):
            deepseek(connection().model, self.cache, 1)
        self.opener.open.assert_not_called()
        self.assertFalse(self.cache.exists())

    def test_full_url_is_not_doubled_and_unknown_provider_is_rejected(self):
        del os.environ["ONEAPI_BASE_URL"]
        self.env.write_text("MAS_DEEPSEEK_PROVIDER=oneapi\nONEAPI_KEY=dotenv-fixture\n"
                            "ONEAPI_BASE_URL=https://example.invalid/v1/chat/completions\n")
        client = deepseek(connection().model, self.cache, 1)
        self.assertEqual(client.endpoint, "https://example.invalid/v1/chat/completions")
        os.environ["MAS_DEEPSEEK_PROVIDER"] = "invalid"
        with self.assertRaisesRegex(ValueError, "MAS_DEEPSEEK_PROVIDER"):
            deepseek("deepseek-v4-flash", self.cache, 1)

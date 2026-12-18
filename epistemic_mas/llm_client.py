#!/usr/bin/env python3
"""Auditable, disk-cached OpenAI-compatible LLM client (DeepSeek / OneAPI / Kimi / Qwen).

Stdlib-only, thread-safe per instance, with:
- Provider preset resolution from .env or env vars
- Reasoning-model handling (Kimi k3/k2.5 fixed temperature=1, generous max_tokens,
  preserving reasoning_content on multi-turn tool calls, recording reasoning_tokens)
- Exponential backoff on HTTP 429/5xx/timeouts with Retry-After support
- Atomic disk caching & accounting.jsonl compatible with resumable benchmarks
- Strict API key redaction in logs and cache files.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import random
import re
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


# Shared network-attempt budget. Replayed decisions and cache hits do not count.
DEFAULT_MAX_CALLS = 80


class LLMProviderError(RuntimeError):
    """Sanitized provider/configuration/transport error."""


class LLMBudgetExceeded(LLMProviderError):
    """Per-client call budget exceeded."""


class LLMTruncatedResponse(LLMProviderError):
    """Response hit finish_reason == 'length'."""


PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "oneapi": {
        "key_vars": ("ONEAPI_KEY",),
        "url_vars": ("ONEAPI_BASE_URL",),
        "default_base_url": None,
    },
    "deepseek": {
        "key_vars": ("DEEPSEEK_API_KEY",),
        "url_vars": ("DEEPSEEK_BASE_URL",),
        "default_base_url": "https://api.deepseek.com",
    },
    "kimi": {
        "key_vars": ("KIMI_API_KEY", "MOONSHOT_API_KEY"),
        "url_vars": ("KIMI_BASE_URL", "MOONSHOT_BASE_URL"),
        "default_base_url": "https://api.moonshot.cn/v1",
    },
    "qwen": {
        "key_vars": ("DASHSCOPE_API_KEY", "QWEN_API_KEY"),
        "url_vars": ("QWEN_BASE_URL", "DASHSCOPE_BASE_URL"),
        "default_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    },
}


def infer_provider(model: str, explicit_provider: str | None = None) -> str:
    if explicit_provider and explicit_provider != "auto":
        return explicit_provider.lower()
    m = (model or "").lower()
    if m.startswith(("kimi", "moonshot")):
        return "kimi"
    if m.startswith(("qwen", "qwq")):
        return "qwen"
    return "deepseek"


def is_reasoning_model(model: str) -> bool:
    m = (model or "").lower()
    return any(tok in m for tok in ("kimi-k3", "kimi-k2.5", "kimi-k2-thinking", "deepseek-reasoner", "qwq", "thinking"))


def fixed_temperature_for_model(model: str, *, disable_thinking: bool = False) -> float | None:
    m = (model or "").lower()
    if m.startswith(("kimi-k3", "kimi-k2.5")):
        return 0.6 if disable_thinking else 1.0
    return None


def read_dotenv(paths: list[Path]) -> dict[str, str]:
    values: dict[str, str] = {}
    for path in paths:
        if not path or not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeError):
            continue
        for line in lines:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if s.startswith("export "):
                s = s[7:].lstrip()
            key, sep, val = s.partition("=")
            if not sep:
                continue
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                val = val[1:-1]
            if key and not values.get(key):
                values[key] = val
    return values


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _extract_tokens(usage: Any) -> dict[str, int]:
    u = usage if isinstance(usage, dict) else {}
    ctd = u.get("completion_tokens_details") if isinstance(u.get("completion_tokens_details"), dict) else {}
    ptd = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
    def _pos_int(v: Any) -> int:
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0
    return {
        "prompt_tokens": _pos_int(u.get("prompt_tokens")),
        "completion_tokens": _pos_int(u.get("completion_tokens")),
        "total_tokens": _pos_int(u.get("total_tokens")),
        "reasoning_tokens": _pos_int(ctd.get("reasoning_tokens", u.get("reasoning_tokens"))),
        "prompt_cache_hit_tokens": _pos_int(u.get("prompt_cache_hit_tokens") or ptd.get("cached_tokens")),
        "prompt_cache_miss_tokens": _pos_int(u.get("prompt_cache_miss_tokens")),
    }


# Truncated text and function arguments can be incomplete JSON. Mask common
# credential forms even when the closing quote or brace has not arrived.
_CREDENTIAL_FIELD = re.compile(
    r"""(?ix)
    (\b(?:authorization|(?:[a-z0-9]+[-_])*(?:api[-_]?key|token|password|secret)|oneapi_key)
     \\?["']?\s*[:=]\s*\\?["']?)
    (?:bearer\s+|basic\s+)?[^\s"'\\,;}\]&]+
    """
)
_CREDENTIAL = re.compile(r"(?i)\b(?:sk-[a-z0-9_.-]+|bearer\s+[a-z0-9._~+/=-]+)")


class OpenAICompatClient:
    """Drop-in replacement for DeepSeekClient supporting DeepSeek, Kimi, and Qwen."""

    def __init__(
        self,
        *,
        provider: str = "auto",
        model: str = "deepseek-flash",
        config_paths: list[Path] | None = None,
        base_url: str | None = None,
        max_calls: int = DEFAULT_MAX_CALLS,
        request_dir: Path = Path("requests"),
        timeout: float = 180.0,
        max_retries: int = 6,
        disable_thinking: bool = False,
        stream: bool = False,
        on_truncation: Callable[[dict[str, Any]], None] | None = None,
        on_stream_snapshot: Callable[[dict[str, Any]], None] | None = None,
        auto_expand_on_truncation: bool = True,
    ) -> None:
        self.provider = infer_provider(model, provider)
        preset = PROVIDER_PRESETS.get(self.provider)
        if not preset:
            raise LLMProviderError(f"Unsupported provider: {self.provider}")

        dotenv = read_dotenv(config_paths or [])
        api_key = ""
        for kv in preset["key_vars"]:
            api_key = os.environ.get(kv, dotenv.get(kv, "")).strip()
            if api_key:
                break
        if not api_key or any(ch in api_key for ch in "\r\n"):
            raise LLMProviderError(f"API key not configured for provider '{self.provider}' (expected one of {preset['key_vars']}).")
        self._api_key = api_key

        selected_url = base_url
        if not selected_url:
            for uv in preset["url_vars"]:
                cand = os.environ.get(uv, dotenv.get(uv, "")).strip()
                if cand:
                    selected_url = cand
                    break
        selected_url = selected_url or preset["default_base_url"]
        if not selected_url:
            raise LLMProviderError(f"Set {preset['url_vars'][0]} to the HTTPS endpoint for {self.provider}.")
        selected_url = selected_url.rstrip("/")
        parsed = urlsplit(selected_url)
        if parsed.scheme != "https" or not parsed.hostname or self._api_key in selected_url:
            raise LLMProviderError("Base URL must be a valid HTTPS URL.")
        self.base_url = selected_url
        self.endpoint = selected_url if selected_url.endswith("/chat/completions") else (selected_url + "/chat/completions")

        self.model = model
        self.max_calls = max_calls
        self.timeout = timeout
        self.max_retries = max_retries
        self.disable_thinking = disable_thinking
        self.stream = stream
        self.on_stream_progress: Callable[[int], None] | None = None
        self.on_stream_snapshot = on_stream_snapshot
        self.auto_expand_on_truncation = auto_expand_on_truncation
        self.on_truncation = on_truncation
        self.request_dir = Path(request_dir)
        self.request_dir.mkdir(parents=True, exist_ok=True)
        self.cache_scope = "default"
        self.call_count = 0
        self.cache_hits = 0
        self.usage = {"network": _extract_tokens({}), "cache": _extract_tokens({})}
        self.last_call: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._accounting = self.request_dir / "accounting.jsonl"
        self._restore_accounting()

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return value.replace(self._api_key, "[REDACTED]")
        if isinstance(value, list):
            return [self._redact(v) for v in value]
        if isinstance(value, dict):
            return {self._redact(k): self._redact(v) for k, v in value.items()}
        return value

    def _diagnostic_text(self, value: Any) -> str | None:
        """Redact credentials from visible, potentially incomplete response text."""
        if not isinstance(value, str):
            return None
        text = _CREDENTIAL_FIELD.sub(r"\1[REDACTED]", self._redact(value))
        return _CREDENTIAL.sub("[REDACTED]", text)

    def _truncation_record(
        self, choice: dict[str, Any], max_tokens: int | None, req_hash: str, usage: dict[str, int],
    ) -> dict[str, Any]:
        """Allow only visible response text, public tool arguments and token counts."""
        visible = self._diagnostic_text
        message = choice.get("message")
        if not isinstance(message, dict):
            message = {}
        calls = []
        raw = message.get("tool_calls")
        if isinstance(raw, list):
            for item in raw:
                fn = item.get("function") if isinstance(item, dict) else None
                if isinstance(fn, dict):
                    calls.append({"name": visible(fn.get("name")), "arguments": visible(fn.get("arguments"))})
        return {
            "finish_reason": "length", "request_hash": req_hash, "max_tokens": max_tokens,
            "usage": dict(usage), "content": visible(message.get("content")), "tool_calls": calls,
        }

    def _write_json(self, path: Path, value: Any) -> None:
        tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            tmp.write_bytes(_canonical(self._redact(value)))
            tmp.replace(path)
        finally:
            if tmp.exists():
                tmp.unlink()

    def _apply_accounting(self, entry: dict[str, Any]) -> None:
        kind = entry.get("kind")
        if kind == "attempt":
            self.call_count += 1
        elif kind in ("network_usage", "cache_hit"):
            b = "cache" if kind == "cache_hit" else "network"
            for k, v in _extract_tokens(entry.get("usage")).items():
                self.usage[b][k] += v
            if kind == "cache_hit":
                self.cache_hits += 1

    def _restore_accounting(self) -> None:
        if not self._accounting.exists():
            return
        for line in self._accounting.read_text(encoding="utf-8").splitlines():
            if line.strip():
                self._apply_accounting(json.loads(line))

    def _record(self, kind: str, **fields: Any) -> None:
        entry = {"kind": kind, "time": time.time(), **fields}
        with self._accounting.open("ab") as fh:
            fh.write(_canonical(self._redact(entry)) + b"\n")
            fh.flush()
        self._apply_accounting(entry)

    @staticmethod
    def _parse_assistant(body: Any) -> dict[str, Any]:
        choice = body["choices"][0]
        fr = choice.get("finish_reason")
        if fr == "length":
            raise LLMTruncatedResponse("Response hit completion token limit.")
        if fr == "content_filter":
            raise LLMProviderError("Response blocked by content filter.")
        msg = choice["message"]
        if not isinstance(msg, dict) or msg.get("role", "assistant") != "assistant":
            raise LLMProviderError("Invalid assistant message format.")
        if not (msg.get("content") or msg.get("tool_calls")):
            raise LLMProviderError("Assistant message had neither content nor tool_calls.")
        return {"role": "assistant", **msg}

    def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float = 0.0,
        max_tokens: int | None = 1800,
        *,
        response_format: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Pass None to leave output length to the provider, including on truncation."""
        with self._lock:
            eff_temp = fixed_temperature_for_model(self.model, disable_thinking=self.disable_thinking)
            if eff_temp is None:
                eff_temp = temperature
            if max_tokens is None:
                return self._complete(messages, tools, eff_temp, None, response_format)
            use_reasoning_cap = is_reasoning_model(self.model) and not self.disable_thinking
            eff_max = max(max_tokens, 16384) if use_reasoning_cap else max_tokens
            flash = self.provider in ("deepseek", "oneapi") and (self.disable_thinking or self.model == "deepseek-flash")
            bump_cap = 8192 if flash else 64000
            try:
                return self._complete(messages, tools, eff_temp, eff_max, response_format)
            except LLMTruncatedResponse:
                if not self.auto_expand_on_truncation:
                    raise
                bump = min(bump_cap, max(4096, eff_max * 2))
                if bump <= eff_max:
                    raise
                return self._complete(messages, tools, eff_temp, bump, response_format)

    def _receive(self, opener, req: Request, request_hash: str) -> dict:
        """Bind diagnostics to one network attempt. Cache hits never enter this path."""
        if not self.stream:
            with opener.open(req, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        from .chat_stream import read_chat_stream
        sink = self.on_stream_snapshot
        attempt = self.call_count
        failed = False

        def notify(row: dict) -> None:
            nonlocal failed
            if sink is None or failed:
                return
            row.update(attempt=attempt, request_hash=request_hash,
                       content=self._diagnostic_text(row["content"]),
                       finish_reason=self._diagnostic_text(row["finish_reason"]))
            try:
                sink(row)
            except Exception:
                # A logging failure is not a transport failure and must not replay a request.
                failed = True
                raise LLMProviderError("Could not record stream progress.") from None

        try:
            response = opener.open(req, timeout=self.timeout)
        except Exception:
            # No SSE reader was started for this attempt.
            notify(dict(chunks=0, content="", content_chars=0, reasoning_chars=0,
                        tool_argument_chars=0, terminal=True, complete=False, finish_reason=None))
            raise
        with response as stream:
            return read_chat_stream(stream, on_progress=self.on_stream_progress,
                                    on_snapshot=notify if sink is not None else None)

    def _complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        temperature: float,
        max_tokens: int | None,
        response_format: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        # The Comate gateway rejects a bare "disabled" string for DeepSeek V4.
        if self.provider in ("deepseek", "oneapi") and (self.disable_thinking or self.model == "deepseek-flash"):
            payload["thinking"] = {"type": "disabled"}
        elif self.disable_thinking:
            if self.provider == "kimi":
                payload["thinking"] = {"type": "disabled"}
            elif self.provider == "qwen":
                payload["enable_thinking"] = False
        if response_format is not None:
            payload["response_format"] = response_format
        if self.stream:
            payload.update(stream=True, stream_options={"include_usage": True})
        if tools:
            payload["tools"] = tools

        req_hash = _digest({"scope": self.cache_scope, "endpoint": self.endpoint, "payload": payload})
        cache_file = self.request_dir / f"{req_hash}.json"
        if cache_file.is_file():
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and cached.get("status") == "ok" and "assistant" in cached:
                usage = _extract_tokens(cached.get("usage"))
                self._record("cache_hit", request_hash=req_hash, usage=usage)
                self.last_call = {"source": "cache", "request_hash": req_hash, "usage": usage}
                return cached["assistant"]

        raw_payload = _canonical(payload)
        opener = build_opener(_NoRedirects())
        last_err: Exception | None = None

        for attempt in range(self.max_retries + 1):
            if self.call_count >= self.max_calls:
                raise LLMBudgetExceeded(f"Budget of {self.max_calls} network calls reached.")
            self._record("attempt", request_hash=req_hash, attempt=attempt)
            req = Request(
                self.endpoint,
                data=raw_payload,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                body = self._receive(opener, req, req_hash)
                usage = _extract_tokens(body.get("usage"))
                self._record("network_usage", request_hash=req_hash, usage=usage)
                assistant = self._redact(self._parse_assistant(body))
                self._write_json(cache_file, {
                    "status": "ok",
                    "scope": self.cache_scope,
                    "model": self.model,
                    "response_model": body.get("model"),
                    "request": payload,
                    "usage": usage,
                    "assistant": assistant,
                })
                self.last_call = {"source": "network", "request_hash": req_hash, "usage": usage}
                if self.stream:
                    self.last_call.update(stream_chunks=body["_stream_chunks"],
                                          usage_reported=bool(body.get("usage")))
                return assistant
            except LLMTruncatedResponse:
                if self.on_truncation is not None:
                    try:
                        self.on_truncation(self._truncation_record(body["choices"][0], max_tokens, req_hash, usage))
                    except Exception:
                        raise LLMProviderError("Could not record truncated response.") from None
                raise
            except HTTPError as exc:
                code = exc.code
                err_body = exc.read().decode("utf-8", errors="ignore")[:300]
                last_err = LLMProviderError(f"HTTP {code}: {self._redact(err_body)}")
                if (code == 429 or 500 <= code < 600) and attempt < self.max_retries:
                    ra = exc.headers.get("Retry-After") if exc.headers else None
                    try:
                        wait_s = float(ra) if ra else (2.0 * (2 ** attempt) + random.uniform(0.3, 1.5))
                    except ValueError:
                        wait_s = 2.0 * (2 ** attempt) + random.uniform(0.3, 1.5)
                    time.sleep(min(wait_s, 45.0))
                    continue
                raise last_err from None
            except (URLError, TimeoutError, socket.timeout, http.client.HTTPException, OSError, json.JSONDecodeError) as exc:
                last_err = LLMProviderError(f"Transport error: {type(exc).__name__}: {exc}")
                if attempt < self.max_retries:
                    time.sleep(min(2.0 * (2 ** attempt) + random.uniform(0.2, 1.2), 30.0))
                    continue
                raise last_err from None

        raise last_err or LLMProviderError("Unknown provider failure.")

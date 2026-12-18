"""Reassemble one OpenAI-compatible chat completion from a binary SSE response."""
from __future__ import annotations

import http.client
import json
from typing import BinaryIO, Callable, Iterator


class StreamError(http.client.HTTPException):
    """Incomplete or invalid stream. Retry the request without replaying partial deltas."""


def _data_events(response: BinaryIO) -> Iterator[bytes]:
    lines = []
    first = True
    for raw in response:
        if first:
            raw = raw.removeprefix(b"\xef\xbb\xbf")
            first = False
        line = raw.rstrip(b"\r\n")
        if not line:
            if lines:
                yield b"\n".join(lines)
                lines.clear()
        elif line.startswith(b"data:"):
            lines.append(line[5:].removeprefix(b" "))
        # Ignore heartbeats, event labels and SSE control fields.
    if lines:
        yield b"\n".join(lines)


def _append(parts: list[str], value) -> None:
    if value is not None:
        if not isinstance(value, str):
            raise StreamError("Invalid chat delta")
        parts.append(value)


def _add_choice(choices: list, content: list[str], reasoning: list[str], calls: dict) -> str | None:
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise StreamError("Expected one streamed choice")
    choice = choices[0]
    if choice.get("index", 0) != 0:
        raise StreamError("Unexpected streamed choice index")
    delta = choice.get("delta") or {}
    if not isinstance(delta, dict) or delta.get("role") not in (None, "assistant", ""):
        raise StreamError("Invalid streamed assistant message")
    _append(content, delta.get("content"))
    _append(reasoning, delta.get("reasoning_content"))
    tools = delta.get("tool_calls") or []
    if not isinstance(tools, list):
        raise StreamError("Invalid tool deltas")
    for entry in tools:
        if not isinstance(entry, dict):
            raise StreamError("Invalid tool delta")
        index = entry.get("index")
        if type(index) is not int or index < 0:
            raise StreamError("Invalid streamed tool index")
        call = calls.setdefault(index, {"id": None, "type": None, "name": [], "arguments": []})
        for key in ("id", "type"):
            value = entry.get(key)
            if value:
                if not isinstance(value, str) or call[key] not in (None, value):
                    raise StreamError("Conflicting streamed tool identifiers")
                call[key] = value
        fn = entry.get("function") or {}
        if not isinstance(fn, dict):
            raise StreamError("Invalid streamed function")
        for key in ("name", "arguments"):
            _append(call[key], fn.get(key))
    return choice.get("finish_reason")


def read_chat_stream(response: BinaryIO, *, on_progress: Callable[[int], None] | None = None,
                     on_snapshot: Callable[[dict], None] | None = None) -> dict:
    """Buffer one attempt. Snapshots disclose visible text and counts only, never pending tools."""
    content, reasoning = [], []
    calls = {}
    finish = model = usage = None
    chunks = 0
    complete = False

    def snapshot(terminal: bool) -> None:
        if on_snapshot is None:
            return
        text = "".join(content)
        on_snapshot({
            "chunks": chunks, "content": text, "content_chars": len(text),
            "reasoning_chars": sum(map(len, reasoning)),
            "tool_argument_chars": sum(len(arg) for c in calls.values() for arg in c["arguments"]),
            "finish_reason": finish if isinstance(finish, str) else None,
            "terminal": terminal, "complete": complete,
        })

    try:
        for data in _data_events(response):
            if not data.strip():
                continue
            if data.strip() == b"[DONE]":
                break
            try:
                chunk = json.loads(data)
            except (ValueError, UnicodeError) as exc:
                raise StreamError("Invalid JSON in chat stream") from exc
            if not isinstance(chunk, dict) or chunk.get("error"):
                raise StreamError("Chat stream returned an error")
            chunks += 1
            if on_progress and (chunks == 1 or chunks % 1024 == 0):
                on_progress(chunks)
            model = chunk.get("model") or model
            if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                usage = chunk["usage"]
            choices = chunk.get("choices", [])
            if choices:
                finish = _add_choice(choices, content, reasoning, calls) or finish
            if on_snapshot is not None and (chunks == 1 or chunks % 256 == 0):
                snapshot(False)
        else:
            raise StreamError("Chat stream ended before [DONE]")
        if not finish:
            raise StreamError("Missing finish reason in chat stream")
        message = {"role": "assistant", "content": "".join(content) if content else None}
        if reasoning:
            message["reasoning_content"] = "".join(reasoning)
        if calls:
            if sorted(calls) != list(range(len(calls))):
                raise StreamError("Missing streamed tool index")
            message["tool_calls"] = [
                {"id": call["id"], "type": call["type"],
                 "function": {"name": "".join(call["name"]), "arguments": "".join(call["arguments"])}}
                for _, call in sorted(calls.items())
            ]
        complete = True
    finally:
        snapshot(True)
    return {"model": model, "choices": [{"message": message, "finish_reason": finish}],
            "usage": usage, "_stream_chunks": chunks}

"""Model decisions before any tool executes, without transport metadata or hidden reasoning.

Input messages are content-addressed. One batch of calls is one decision. Retries
below client.complete belong to the provider's private accounting log.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile

from .llm_client import LLMTruncatedResponse
from .tool_contracts import digest

_FILE = "model_turns.json"
_ROLES = ("orchestrator", "analyst", "implementer")


def _fields(data: dict, names: tuple[str, ...]) -> dict:
    return {name: deepcopy(data[name]) for name in names if name in data}


def _message(raw: dict) -> dict:
    """Only API-visible chat fields. Never forward usage or private reasoning."""
    message = _fields(raw, ("role", "content", "tool_call_id", "name"))
    calls = raw.get("tool_calls")
    if isinstance(calls, list):
        message["tool_calls"] = []
        for item in calls:
            call = _fields(item, ("id", "type")) if isinstance(item, dict) else {}
            fn = item.get("function") if isinstance(item, dict) else None
            if isinstance(fn, dict):
                call["function"] = _fields(fn, ("name", "arguments"))
            message["tool_calls"].append(call)
    elif "tool_calls" in raw:
        message["tool_calls"] = None
    return message


def _read(root: Path, name: str, *, expected_hash: str | None = None) -> dict:
    path = root / name
    if root.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"Missing or unsafe {name}")
    data = path.read_bytes()
    if expected_hash is not None and hashlib.sha256(data).hexdigest() != expected_hash:
        raise ValueError(f"Unexpected evidence fingerprint for {name}.")
    obj = json.loads(data)
    if not isinstance(obj, dict):
        raise ValueError(f"Invalid {name}")
    return obj


def _document(root: Path, *, expected_hash: str | None = None) -> dict:
    data = _read(root, _FILE, expected_hash=expected_hash)
    if (data.get("schema_version") != 1 or not isinstance(data.get("messages"), dict)
            or not isinstance(data.get("turns"), list)):
        raise ValueError("Unsupported model turn log.")
    return data


def _observed(row: dict, pool: dict) -> tuple[dict, dict]:
    """Resolve only the selected turn. References never address filesystem paths."""
    selected = _fields(row, ("agent", "step_id", "turn_id", "input_message_refs", "available_tools",
                             "tools_sha256", "status", "retry_of"))
    if (selected.get("agent") not in _ROLES
            or selected.get("status") not in ("ok", "error", "truncated", "pending")
            or any(type(selected.get(k)) is not int or selected[k] < 1 for k in ("step_id", "turn_id"))
            or not isinstance(selected.get("input_message_refs"), list)
            or not isinstance(selected.get("available_tools"), list)
            or not all(isinstance(t, str) for t in selected["available_tools"])
            or not isinstance(selected.get("tools_sha256"), str)
            or ("retry_of" in selected and (type(selected["retry_of"]) is not int
                                           or not 0 < selected["retry_of"] < selected["turn_id"]))):
        raise ValueError("Malformed model turn.")
    observed = {}
    for ref in selected["input_message_refs"]:
        if not isinstance(ref, str) or not isinstance(pool.get(ref), dict):
            raise ValueError("Missing turn input message.")
        message = _message(pool[ref])
        if digest(message) != ref:
            raise ValueError("Turn input message does not match its fingerprint.")
        observed[ref] = message
    response = row.get("response")
    if (selected["status"] == "ok") != isinstance(response, dict):
        raise ValueError("Inconsistent model outcome.")
    selected["response"] = _message(response) if isinstance(response, dict) else None
    return selected, observed


def _sync_final(turn: dict, step: dict) -> None:
    """Keep the original serialization except when the branch actually replaces a report."""
    event = step["output"]
    if event.get("report_source") == "harness" or not event.get("tool_call_id"):
        return
    calls = (turn.get("response") or {}).get("tool_calls") or []
    if len(calls) != 1 or calls[0].get("id") != event["tool_call_id"]:
        raise ValueError("Recorded final call does not match its model turn.")
    fn = calls[0]["function"]
    if fn["name"] != event["action_type"]:
        raise ValueError("Recorded final action and model response disagree.")
    raw = fn["arguments"]
    orig = json.loads(raw) if isinstance(raw, str) else dict(raw)
    if fn["name"] == "report_build" and orig.get("status") == "BLOCKED":
        orig.setdefault("deliverable_version", "")
    args = event["action_payload"]
    if orig != args:
        fn["arguments"] = json.dumps(args, ensure_ascii=False) if isinstance(raw, str) else deepcopy(args)


class TurnLog:
    """Atomic checkpoints cover interruptions during a slow completion."""

    def __init__(self, run_dir: Path):
        self.root = Path(run_dir)
        self._messages: dict[str, dict] = {}
        self._turns: list[dict] = []

    @property
    def decision_count(self) -> int:
        return sum(row["status"] == "ok" and isinstance(row.get("response"), dict)
                   for row in self._turns)

    def index(self, events):
        from .decision_steps import DecisionIndex
        return DecisionIndex(self._turns, events)

    def assignment_ends(self) -> dict[int, int]:
        observed = (r for r in self._turns if r["status"] == "ok")
        return {row["step_id"]: i for i, row in enumerate(observed, 1)}

    def turns_for(self, step_id: int) -> list[dict]:
        return [deepcopy(t) for t in self._turns if t["step_id"] == step_id]

    def latest_id(self, step_id: int) -> int | None:
        return next((r["turn_id"] for r in reversed(self._turns) if r["step_id"] == step_id), None)

    def flush(self) -> None:
        path = self.root / _FILE
        if self.root.is_symlink() or path.is_symlink():
            raise ValueError(f"Unsafe {_FILE} destination")
        record = {"schema_version": 1, "messages": self._messages, "turns": self._turns}
        out = NamedTemporaryFile(mode="w", dir=self.root, encoding="utf-8", delete=False)
        tmp = Path(out.name)
        try:
            with out:
                json.dump(record, out, ensure_ascii=True, separators=(",", ":"))
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)

    def capture(self, step_id: int, role: str, messages: list, schemas: list,
                invoke: Callable[[], dict], *, _replayed: bool = False) -> dict:
        refs = []
        for raw in messages:
            message = _message(raw)
            ref = digest(message)
            self._messages.setdefault(ref, message)
            refs.append(ref)
        previous = self._turns[-1] if self._turns and self._turns[-1]["step_id"] == step_id else None
        turn = {"step_id": step_id, "agent": role, "turn_id": previous["turn_id"] + 1 if previous else 1,
                "input_message_refs": refs, "available_tools": [s["function"]["name"] for s in schemas],
                "tools_sha256": digest(schemas), "response": None, "status": "pending"}
        if previous and previous["status"] in ("truncated", "error"):
            turn["retry_of"] = previous["turn_id"]
        if _replayed:
            turn["replayed"] = True
        self._turns.append(turn)
        self.flush()
        try:
            response = invoke()
            turn["response"] = _message(response)
            turn["status"] = "ok"
            return response
        except BaseException as exc:
            turn["status"] = "truncated" if isinstance(exc, LLMTruncatedResponse) else "error"
            raise
        finally:
            self.flush()

    def replay(self, step_id: int, role: str, messages: list, schemas: list, response: dict) -> dict:
        return self.capture(step_id, role, messages, schemas, lambda: response, _replayed=True)

    def _import(self, source: Path, steps: list[dict], *, rewrite: bool) -> None:
        document = _document(source)
        wanted = {s["step_id"]: s for s in steps}
        last = {}
        for row in document["turns"]:
            sid = row["step_id"]
            if sid not in wanted:
                continue
            turn, observed = _observed(row, document["messages"])
            n = last[sid]["turn_id"] + 1 if sid in last else 1
            if turn["agent"] != wanted[sid]["agent"] or turn["turn_id"] != n:
                raise ValueError("Turn sequence does not match the selected steps.")
            last[sid] = turn
            self._messages.update(observed)
            self._turns.append(turn)
        if rewrite:
            for sid, turn in last.items():
                _sync_final(turn, wanted[sid])

    def restore(self, seed_dir: Path, steps: list[dict]) -> None:
        """Copy the selected prefix only. Missing legacy turns remain unobserved."""
        if not steps:
            return
        if self._turns:
            raise ValueError("Restore a turn prefix before making live model calls.")
        path = Path(seed_dir) / _FILE
        if not path.exists() and not path.is_symlink():
            return
        self._import(Path(seed_dir), steps, rewrite=True)
        self.flush()


def export_turns(private: Path, audit: Path, steps: list[dict]) -> None:
    """Publish only role-visible fields and messages referenced by exported turns."""
    original = Path(private) / _FILE
    if not original.exists() and not original.is_symlink():
        return
    public = TurnLog(audit)
    public._import(Path(private), steps, rewrite=False)
    public.flush()


def local_turn(audit: Path, step_id: int, turn_id: int | None = None) -> dict:
    """The prompt, ordered inputs, menu and action at one decision. No subsequent results."""
    if (type(step_id) is not int or step_id < 1 or
            (turn_id is not None and (type(turn_id) is not int or turn_id < 1))):
        raise ValueError("A local decision requires positive integer step_id and turn_id.")
    audit = Path(audit)
    manifest = audit / "task_public.json"
    meta = _read(audit, manifest.name) if manifest.exists() or manifest.is_symlink() else {}
    if ("model_turns_sha256" in meta or meta.get("schema_version") == "2.0") and not meta.get("model_turns_sha256"):
        raise ValueError("Missing model turn fingerprint.")
    log = _document(audit, expected_hash=meta.get("model_turns_sha256"))
    if turn_id is None and not any("assignment_id" in r for r in log["turns"]):
        raise ValueError("An older assignment-based log requires both --step and --turn.")
    found = [r for r in log["turns"] if r["step_id"] == step_id
             and (turn_id is None or r["turn_id"] == turn_id)]
    if len(found) != 1:
        raise ValueError("A unique observed turn is required. No history can be inferred.")
    row, pool = _observed(found[0], log["messages"])
    if "assignment_id" in found[0]:
        from .decision_steps import STEP_UNIT
        a = found[0]["assignment_id"]
        if type(a) is not int or a < 1 or row["status"] != "ok":
            raise ValueError("Invalid projected decision.")
        row.update(assignment_id=a, step_unit=STEP_UNIT,
                   message_step_unit=meta.get("message_step_unit", "role_assignment"))
    schemas = _read(audit, "tools.json")
    if "tools_sha256" in meta and digest(schemas) != meta["tools_sha256"]:
        raise ValueError("The public tools do not match their fingerprint.")
    menu = {tool["function"]["name"]: tool for tool in schemas.get(row["agent"], [])}
    names = row.pop("available_tools")
    if len(names) != len(set(names)) or any(name not in menu for name in names):
        raise ValueError("Turn references a tool outside the acting role.")
    tools = [menu[name] for name in names]
    if digest(tools) != row.pop("tools_sha256"):
        raise ValueError("The turn's offered tools have changed.")
    messages = [pool[ref] for ref in row.pop("input_message_refs")]
    return {**row, "messages": messages, "tools": tools}

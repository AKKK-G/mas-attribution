"""Project the public, allowlisted assignment records onto the decision clock.

Only structural coordinates change. In particular, chat messages are opaque,
content-addressed evidence, even if their text includes old assignment IDs.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy

from .decision_steps import DecisionIndex, STEP_UNIT


def _boundary(lookup, assignment: int) -> int:
    step = lookup(assignment)
    if step is None:
        raise ValueError(f"Missing decision for assignment {assignment}.")
    return step


def _handoff(body, lookup):
    if isinstance(body, dict) and "step_id" in body:
        body["assignment_id"] = body["step_id"]
        body["step_id"] = _boundary(lookup, body["assignment_id"])


def project_tools(doc: dict, index: DecisionIndex) -> dict:
    """Remap a copy of a raw ledger. Preserve the full batch and each event ID."""
    result = deepcopy(doc)
    result["step_unit"] = STEP_UNIT
    snapshots = {}
    # A workspace change can precede a malformed reply with no tool event.
    # A truncated attempt leaves the same snapshot for its first complete retry.
    for row in result.pop("before_turns", []):
        sid = next((decision["step_id"] for decision in index.steps
                    if decision["assignment_id"] == row["step_id"]
                    and decision["turn_id"] >= row["turn_id"]), None)
        if sid is not None:
            snapshots[sid] = row["workspace_ref"]
    for event in result["events"]:
        sid = index.event_step(event["event_id"])
        if sid is None or sid != index.step_for(event["step_id"], event["turn_id"]):
            raise ValueError("Tool event is outside the published decision sequence.")
        event["assignment_id"] = event["step_id"]
        event["step_id"] = sid
        state = event["environment_snapshot"]
        snapshots[sid] = state["workspace_ref"]
        if "dispatch_from_step" in state:
            state["dispatch_from_step"] = _boundary(index.last, state["dispatch_from_step"])
        if delivery := event.get("delivery"):
            _handoff(delivery, index.first)
            _handoff(delivery["content"], index.last)
        if event["tool_name"] == "dispatch":
            _handoff(event.get("tool_return"), index.last)
            if event.get("return_observed_at_step") is not None:
                event["return_observed_at_step"] = _boundary(index.first, event["return_observed_at_step"])

    # Within an assignment the last tool snapshot is the latest known state.
    # An explicit end checkpoint takes precedence on the terminal decision.
    for row in doc.get("after_steps", []):
        snapshots[_boundary(index.last, row["after_step"])] = row["workspace_ref"]
    ref = doc["initial_workspace_ref"]
    result["after_steps"] = []
    for sid in range(1, len(index) + 1):
        ref = snapshots.get(sid, ref)
        result["after_steps"].append({"after_step": sid, "workspace_ref": ref})
    return result


def project_workspace(rows: list, tools: dict | None, index: DecisionIndex) -> list:
    if tools is None:
        return [dict(row, after_step=_boundary(index.last, row["after_step"])) for row in rows]
    # Both files describe the same observations. Never look ahead to the
    # assignment's final workspace to fill an earlier decision.
    result = []
    for row in tools["after_steps"]:
        assets = tools["workspaces"][row["workspace_ref"]]
        result.append({**row, "sha256": {a["name"]: a["sha256"] for a in assets}})
    return result


def project_turns(turns: dict, index: DecisionIndex) -> None:
    turns["step_unit"] = STEP_UNIT
    for row in turns["turns"]:
        row["assignment_id"] = row["step_id"]
        row["step_id"] = index.step_for(row["assignment_id"], row["turn_id"])


def _inputs(assignment: dict, index: DecisionIndex) -> dict:
    visible = deepcopy(assignment["visible_inputs"])
    if "dispatch_from_step" in visible:
        visible["dispatch_from_step"] = _boundary(index.last, visible["dispatch_from_step"])
    if receipt := visible.get("dispatch_result"):
        if "dispatch_from_step" in receipt:
            receipt["dispatch_from_step"] = _boundary(index.last, receipt["dispatch_from_step"])
        _handoff(receipt.get("result"), index.last)
    # A prior assignment was visible via its final handoff, never its private
    # chain of intermediate calls.
    for name in ("visible_prior_steps", "prior_own_steps"):
        if name in visible:
            visible[name] = [_boundary(index.last, a) for a in visible[name]]
    return visible


_CREATED = {"tool_result_refs": "result_ref", "run_summary_refs": "run_summary_ref",
            "script_versions_created": "script_version", "deliverable_versions_created": "deliverable_version"}


def _output(original: dict, response: dict, final: bool, calls: list, rejected: list) -> dict:
    if final:
        out = {k: v for k, v in original.items() if k not in ("internal_tool_calls", "rejected_actions")}
    else:
        out = {"summary_text": response.get("content") or "", "action_payload": {}}
        if len(calls) + len(rejected) > 1:
            out["action_type"] = "tool_batch"
        elif calls:
            call = calls[0]
            out.update(action_type=call["tool"], action_payload=call.get("args", {}))
            if "tool_call_id" in call:
                out["tool_call_id"] = call["tool_call_id"]
        else:
            out["action_type"] = "rejected"
    out["internal_tool_calls"] = calls
    if rejected:
        out["rejected_actions"] = rejected
    return out


def _batches(assignment, decisions, turns, events):
    """Match by indexed execution, never by a possibly reused provider call ID."""
    output = assignment["output"]
    calls = {c["call_index"]: c for c in output.get("internal_tool_calls", [])}
    errors = iter(output.get("rejected_actions", []))
    rejected = next(errors, None)
    for key in decisions:
        sid = key["step_id"]
        executed, failures, artifacts = [], [], set()
        batch = [events[eid] for eid in key["event_ids"]]
        for event in batch:
            if event.get("call_index") is not None:
                call = calls.pop(event["call_index"], None)
                if (not call or call["tool"] != event["tool_name"]
                        or call.get("tool_call_id", event["tool_call_id"]) != event["tool_call_id"]):
                    raise ValueError("Recorded internal call disagrees with the tool ledger.")
                executed.append(call)
                artifacts.update(item["path"] for item in event["artifacts"])
            elif event["execution_status"] in ("rejected", "error") and rejected is not None:
                if rejected.get("tool_call_id") != event["tool_call_id"]:
                    raise ValueError("Rejection disagrees with the tool ledger.")
                failures.append(rejected)
                rejected = next(errors, None)
        # Some historical runs recorded decisions before tool ledgers existed.
        if not events:
            for candidate in turns[sid]["response"].get("tool_calls") or ():
                call = next(iter(calls.values()), None)
                if rejected and rejected.get("tool_call_id") == candidate.get("id"):
                    failures.append(rejected)
                    rejected = next(errors, None)
                elif (call and call.get("tool_call_id") == candidate.get("id")
                      and call["tool"] == candidate.get("function", {}).get("name")):
                    executed.append(calls.pop(call["call_index"]))
        # Malformed envelopes and no-call replies have no executable event.
        if not batch and rejected and "tool_call_id" not in rejected and not failures and not executed:
            failures.append(rejected)
            rejected = next(errors, None)
        for call in executed:
            artifacts.update(call[k] for k in ("result_ref", "artifact_ref", "run_summary_ref") if k in call)
        failures = [dict(row, step_id=sid, assignment_id=key["assignment_id"]) for row in failures]
        yield executed, failures, artifacts
    if calls or rejected is not None:
        raise ValueError("Unmatched internal call or rejection in published assignment.")


def project_steps(assignments: list, model: dict, tools: dict | None, index: DecisionIndex) -> list:
    """Split each assignment without exposing later reports, artifacts or menus."""
    turns = {row["step_id"]: row for row in model["turns"] if row["step_id"] is not None}
    events = {e["event_id"]: e for e in tools["events"]} if tools else {}
    grouped = defaultdict(list)
    for decision in index.steps:
        grouped[decision["assignment_id"]].append(decision)
    steps = []
    for assignment in assignments:
        decisions = grouped[assignment["step_id"]]
        if not decisions:
            continue
        visible = _inputs(assignment, index)
        earlier = {name: [] for name in _CREATED if name in visible}
        written = assignment.get("artifacts_written", [])
        batches = _batches(assignment, decisions, turns, events)
        for key, (calls, rejected, refs) in zip(decisions, batches, strict=True):
            sid = key["step_id"]
            row = turns[sid]
            if assignment["agent"] != key["agent"]:
                raise ValueError("Published assignment and model actor disagree.")
            final = key == decisions[-1]
            inputs = {**visible, **deepcopy(earlier), "tools_by_turn": [row["available_tools"]]}
            output = _output(assignment["output"], row["response"], final, calls, rejected)
            step = {**key, "visible_inputs": inputs, "output": output,
                    "artifacts_written": [ref for ref in written if ref in refs or final]}
            if "role_spec_ref" in assignment:
                step["role_spec_ref"] = assignment["role_spec_ref"]
            steps.append(step)
            written = [ref for ref in written if ref not in refs]
            for name, items in earlier.items():
                field = _CREATED[name]
                items.extend(c[field] for c in calls if field in c and c[field] in visible[name])
    if len(steps) != len(index):
        raise ValueError("Public trajectory is missing a model decision.")
    return steps

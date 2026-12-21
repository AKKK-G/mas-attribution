"""Pure validation of public trajectory events shared by auditors and annotators."""
from __future__ import annotations

from epistemic_mas.decision_steps import RAW_UNIT, STEP_UNIT

ENVIRONMENT_INDEX_ERROR = "For environment errors, call_index MUST be null"


def step_unit(document: dict) -> str:
    """Untagged historical labels and predictions counted entire assignments."""
    unit = document.get("step_unit", RAW_UNIT)
    if unit not in (RAW_UNIT, STEP_UNIT):
        raise ValueError(f"Unrecognized step_unit {unit!r}")
    return unit


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def event_index(steps: list[dict], *, unit=RAW_UNIT, ledger=None) -> dict:
    """Index only the public events actually present, including non-contiguous call IDs."""
    if not isinstance(steps, list):
        raise ValueError("expected a list of trajectory steps")
    recorded = {}
    if unit == STEP_UNIT and ledger is not None:
        if step_unit(ledger) != unit:
            raise ValueError("Tool events and trajectory use different step_unit values.")
        for row in ledger["events"]:
            sid = row.get("step_id")
            if type(sid) is not int or not 1 <= sid <= len(steps):
                raise ValueError("tool event outside the decision sequence")
            recorded.setdefault(sid, []).append(row)
    events = {}
    previous = (0, 0)
    for step in steps:
        if not isinstance(step, dict) or not _text(step.get("agent")):
            raise ValueError("missing trajectory actor")
        sid = step.get("step_id")
        if type(sid) is not int or sid <= 0 or sid in events:
            raise ValueError("invalid or duplicate trajectory step_id")
        if unit == STEP_UNIT:
            coordinate = step.get("assignment_id"), step.get("turn_id")
            if (sid != len(events) + 1 or any(type(i) is not int or i < 1 for i in coordinate)
                    or coordinate <= previous):
                raise ValueError(f"invalid model decision at step {sid}")
            previous = coordinate
        output = step.get("output", {})
        if not isinstance(output, dict) or not isinstance(output.get("internal_tool_calls", []), list):
            raise ValueError(f"malformed output at step {sid}")
        tools = {}
        for call in output.get("internal_tool_calls", []):
            idx = call.get("call_index") if isinstance(call, dict) else None
            if type(idx) is not int or idx < 0 or idx in tools or not _text(call.get("tool")):
                raise ValueError(f"invalid internal_tool_calls at step {sid}")
            tools[idx] = call["tool"]
        action = output.get("action_type")
        unindexed = {action} if _text(action) else set()
        if unit == STEP_UNIT and ledger is not None:
            # Failed sandbox executions may have no artifact or call_index.
            # A rejected request never reached the tool.
            rows = recorded.get(sid, [])
            if (step.get("event_ids") != [e["event_id"] for e in rows]
                    or any(e[k] != step[k] for e in rows for k in ("assignment_id", "turn_id", "agent"))
                    or tools != {e["call_index"]: e["tool_name"] for e in rows if e["call_index"] is not None}):
                raise ValueError(f"tool ledger disagrees with decision {sid}")
            unindexed = {e["tool_name"] for e in rows if e["call_index"] is None
                         and e["execution_status"] in ("success", "error")}
        elif unit == STEP_UNIT and (tools or action in ("tool_batch", "rejected")):
            # A batch summary is not a separate unindexed execution.
            unindexed = set()
        events[sid] = (step["agent"], unindexed, tools, unit)
    if not events:
        raise ValueError("empty trajectory")
    return events


def audit_event_position(event: dict, events=None, ledger=None) -> None:
    """Validate an event_id position. Offline report checks may lack the public trace.

    An ID only identifies a request within this trace. All requests in a
    decision have the same step, including requests rejected before execution.
    """
    if not isinstance(event, dict) or "event_id" not in event or "call_index" in event:
        raise ValueError("An attribution requires event_id (including null) and must omit call_index")
    layer, component = event.get("layer"), event.get("component")
    sid, eid = event.get("step"), event["event_id"]
    if layer not in ("agent", "harness", "environment") or not _text(component):
        raise ValueError("Invalid layer or empty component")
    if type(sid) is not int or sid < 1 or (events is not None and sid not in events):
        raise ValueError("Expected a positive step in the visible trajectory")
    if layer == "environment":
        if eid is not None:
            raise ValueError("For environment errors, event_id MUST be null")
        return
    if eid is not None and (type(eid) is not int or eid < 1):
        raise ValueError("event_id must be a positive integer or null")
    if layer == "harness" and eid is None:
        raise ValueError("A harness attribution requires the event_id of an executed tool")
    if events is None:
        return
    actor = events[sid][0]
    if layer == "agent" and component != actor:
        raise ValueError(f"Component does not match the acting role at step {sid}")
    if eid is None:
        return  # Decision-wide model error or no visible request.
    rows = [row for row in (ledger or {}).get("events", []) if row.get("event_id") == eid]
    if len(rows) != 1 or type(rows[0]["event_id"]) is not int:
        raise ValueError("event_id must identify one visible tool event")
    row = rows[0]
    if row.get("step_id") != sid or row.get("agent") != actor:
        raise ValueError(f"event_id {eid} does not belong to the acting role at step {sid}")
    if layer == "harness":
        if row.get("tool_name") != component:
            raise ValueError(f"Component does not match the tool at event_id {eid}")
        if row.get("execution_status") not in ("success", "error"):
            raise ValueError("A rejected or unexecuted request cannot be a harness error")


def event_position(event: dict, events: dict) -> tuple:
    """Workspace changes precede calls. Legacy assignments may end in a report."""
    if not isinstance(event, dict) or "call_index" not in event:
        raise ValueError("expected an event with call_index (null if not applicable)")
    layer, component = event.get("layer"), event.get("component")
    sid, idx = event.get("step"), event["call_index"]
    if layer not in ("agent", "harness", "environment") or not _text(component):
        raise ValueError("invalid layer or empty component")
    if type(sid) is not int or (sid not in events and not (sid == 0 and layer == "environment")):
        raise ValueError("invalid step (0 is reserved for the initial environment)")
    if layer == "environment":
        if idx is not None:
            raise ValueError(ENVIRONMENT_INDEX_ERROR)
        return sid, -1
    agent, unindexed, tools, unit = events[sid]
    if idx is not None and (type(idx) is not int or idx not in tools):
        raise ValueError("call_index is not present at this step")
    if unit == STEP_UNIT and tools and idx is None and not unindexed:
        raise ValueError("an internal call requires its original call_index")
    expected = {agent} if layer == "agent" else (unindexed if idx is None else {tools[idx]})
    if component not in expected:
        raise ValueError(f"component does not match the {layer} event at step {sid}")
    if unit == STEP_UNIT:
        # One response cannot react to the results of another call in its batch.
        return sid, 0
    return sid, float("inf") if idx is None else idx

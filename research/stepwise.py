"""Collect prefix-local findings, then review one target at a time against the full report."""
from __future__ import annotations

from epistemic_mas.decision_steps import STEP_UNIT
from .audit_protocol import (STEP_JUDGE_READS, STEP_LOCAL_READS, TWO_STAGE_STEP_EARLY, TWO_STAGE_STEP_METHODS,
                             flat_candidates, local_error_report, response_object, wire_report)
from .auditors import _access, _ask_sections, _packet, _validate_environment


_POSITION = ("layer", "component", "step", "event_id")
_ABSTENTIONS = {
    "no_steps": "没有可供审计的执行步骤。",
    "no_local_candidates": "逐步初审未报告局部错误。",
    "no_critical_candidates": "终审未判定任何候选错误为关键性错误。",
    "ambiguous_earliest_step": "最早的关键性错误步骤包含多个不同的归因位置，无法确定唯一位置。",
}


def _local(text, sid, events, ledger):
    answer = response_object(text)
    if set(answer) != {"candidates"}:
        raise ValueError("Submit only the candidates array in a JSON object.")
    report = local_error_report(answer, events, ledger)
    if any(c["step"] != sid for c in report["candidates"]):
        raise ValueError(f"Each candidate step must equal current_step ({sid}).")
    return report


def _critical(text):
    answer = response_object(text)
    if set(answer) != {"critical", "evidence", "explanation"} or type(answer["critical"]) is not bool:
        raise ValueError("Expected a critical boolean, evidence and explanation only.")
    evidence = answer["evidence"]
    if not isinstance(evidence, list) or not evidence or any(not isinstance(e, str) or not e.strip() for e in evidence):
        raise ValueError("Expected nonempty evidence for the criticality decision.")
    if not isinstance(answer["explanation"], str) or not answer["explanation"].strip():
        raise ValueError("Expected a nonempty criticality explanation.")
    return answer


def _resolve(candidates, decisions, *, early, has_steps):
    """Recompute the permitted stopping boundary and answer from validated reports."""
    positives = [(c, d) for c, d in zip(candidates, decisions) if d["critical"]]
    first = positives[0][0]["step"] if positives else None
    required = len(candidates)
    if early and first is not None:
        required = sum(c["step"] <= first for c in candidates)
    if len(decisions) != required:
        raise ValueError("Critical reviews must cover the entire earliest positive step or all candidates.")
    stopped = required < len(candidates)
    selection = dict(stopped_early=stopped, stop_step=first if stopped else None)
    if not has_steps:
        reason = "no_steps"
    elif not candidates:
        reason = "no_local_candidates"
    elif not positives:
        reason = "no_critical_candidates"
    else:
        # Never order simultaneous requests by event ID. Multiple findings at
        # the same coordinates can still support a single unambiguous answer.
        group = [(c, d) for c, d in positives if c["step"] == first]
        positions = {tuple(c[key] for key in _POSITION) for c, _ in group}
        if len(positions) == 1:
            origin = dict(zip(_POSITION, positions.pop()))
            evidence = list(dict.fromkeys(e for _, d in group for e in d["evidence"]))
            explanation = "\n".join(dict.fromkeys(d["explanation"] for _, d in group))
            return dict(selection, origin=origin, evidence=evidence, explanation=explanation)
        reason = "ambiguous_earliest_step"
    return dict(selection, origin=None, evidence=[], abstention_reason=reason,
                explanation=_ABSTENTIONS[reason])


def _judge_report(candidates):
    """Give each finding a stable one-based ID only in the copy sent to the judge."""
    visible = wire_report({"candidates": candidates})["candidates"]
    return {"candidates": [dict(candidate_id=i, **c) for i, c in enumerate(visible, 1)]}


def run_stepwise(root, client, method, steps, packet, events, *, profile, legacy, unit, concise=False):
    """Both variants finish every local review before making the first causal judgment."""
    early = method == TWO_STAGE_STEP_EARLY
    local_remaining = 0 if profile == "interaction" else STEP_LOCAL_READS
    judge_remaining = 0 if profile == "interaction" else STEP_JUDGE_READS
    reports, candidates, decisions = [], [], []
    seen = {}
    for n, step in enumerate(steps, 1):
        sid = step["step_id"]
        if reports and sid <= reports[-1]["step"]:
            raise ValueError("Stepwise audits require increasing global step IDs.")
        seen[sid] = events[sid]
        # Re-project at each cutoff. Slicing the full ledger would reveal late
        # dispatch returns and grant access to future workspaces and artifacts.
        prefix = packet if n == len(steps) else _packet(root, steps[:n], legacy, profile=profile, unit=unit)
        ledger = prefix.get("tool_events", {})
        access = _access(root, profile, ledger, local_remaining, packet=prefix)
        report = _ask_sections(client, "step_local", {"current_step": sid, "public_trace": prefix}, access,
                               profile=profile, unit=unit, concise=concise,
                               decode=lambda text: _local(text, sid, seen, ledger))
        local_remaining = access.remaining
        reports.append(dict(report, step=sid, read_calls=len(access.observations)))
        candidates.extend(report["candidates"])

    reserve = getattr(client, "reserve_candidates", None)
    if callable(reserve):
        reserve(len(candidates))
    # Build the full report once, including later findings even for early stopping.
    # No previous criticality decisions or read counts enter the judge's input.
    local_error_report = _judge_report(candidates)
    # Ordering is for scheduling only. Stop after all candidates at the first
    # positive step have been reviewed, including any tied positions.
    stop_at = None
    capture = getattr(client, "capture_early", None)
    for i, candidate in enumerate(local_error_report["candidates"]):
        if stop_at is not None and candidate["step"] != stop_at:
            if early:
                break
            if callable(capture):
                # Freeze the complete first positive step before any suffix request.
                # A later transport failure must not invalidate this verdict.
                prefix = _stage_result(reports, candidates, decisions, early=True)
                _validate_environment(root, profile, packet.get("tool_events", {}), prefix)
                capture(prefix)
                capture = None
        access = _access(root, profile, packet.get("tool_events", {}), judge_remaining, packet=packet)
        request = {"public_trace": packet, "local_error_report": local_error_report,
                   "target_candidate_id": candidate["candidate_id"]}
        decision = _ask_sections(client, "step_critical", request, access, profile=profile, unit=unit,
                                 concise=concise, decode=_critical)
        judge_remaining = access.remaining
        decisions.append(dict(decision, candidate_index=i, read_calls=len(access.observations)))
        if stop_at is None and decision["critical"]:
            stop_at = candidate["step"]

    return _stage_result(reports, candidates, decisions, early=early)


def _stage_result(reports, candidates, decisions, *, early):
    result = _resolve(candidates, decisions, early=early, has_steps=bool(reports))
    final_reads = sum(d["read_calls"] for d in decisions)
    return dict(result, stage_reports=reports, critical_reports=list(decisions), reviewed_steps=len(reports),
                final_read_calls=final_reads, read_calls=final_reads + sum(r["read_calls"] for r in reports))


def validate_stepwise(entry, *, local_limit=STEP_LOCAL_READS, judge_limit=STEP_JUDGE_READS):
    """Replay a saved row without consulting private labels or the original trace."""
    reports, decisions = entry.get("stage_reports"), entry.get("critical_reports")
    if (entry.get("method") not in TWO_STAGE_STEP_METHODS
            or not isinstance(reports, list) or not isinstance(decisions, list)
            or type(entry.get("reviewed_steps")) is not int or entry["reviewed_steps"] != len(reports)):
        raise ValueError("Invalid stepwise audit reports.")
    candidates = []
    last = 0
    for n, report in enumerate(reports, 1):
        if (not isinstance(report, dict) or set(report) != {"step", "candidates", "read_calls"}
                or type(report["step"]) is not int or report["step"] <= last
                or entry.get("step_unit") == STEP_UNIT and report["step"] != n):
            raise ValueError("Invalid stepwise local report or step sequence.")
        last = report["step"]
        local = flat_candidates(report["candidates"])
        if any(c["step"] != last for c in local):
            raise ValueError("Local candidate outside current_step.")
        candidates.extend(local)
    for i, decision in enumerate(decisions):
        if (not isinstance(decision, dict) or "read_calls" not in decision
                or type(decision.get("candidate_index")) is not int or decision["candidate_index"] != i):
            raise ValueError("Invalid stepwise critical review order.")
        _critical({k: v for k, v in decision.items() if k not in ("candidate_index", "read_calls")})
    if any(type(r["read_calls"]) is not int or r["read_calls"] < 0 for r in (*reports, *decisions)):
        raise ValueError("Invalid stepwise read count.")
    local = sum(r["read_calls"] for r in reports)
    final = sum(d["read_calls"] for d in decisions)
    if (local > local_limit or final > judge_limit or entry.get("profile") == "interaction" and local + final
            or type(entry.get("read_calls")) is not int or entry["read_calls"] != local + final
            or type(entry.get("final_read_calls")) is not int or entry["final_read_calls"] != final):
        raise ValueError("Invalid stepwise read budget.")
    expected = _resolve(candidates, decisions, early=entry["method"] == TWO_STAGE_STEP_EARLY,
                        has_steps=bool(reports))
    if (any(k not in entry or type(entry[k]) is not type(v) or entry[k] != v for k, v in expected.items())
            or expected["origin"] and "abstention_reason" in entry):
        raise ValueError("Stepwise result does not match its recorded criticality decisions.")

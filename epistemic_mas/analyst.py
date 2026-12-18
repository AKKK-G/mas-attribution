"""One Analyst assignment. The caller supplies the model, probes, and evidence sinks."""
from __future__ import annotations

import json
from collections.abc import Callable

from .analyst_tools import AnalystTools, Findings
from .function_calls import FunctionCall


def analyst_context(steps: list[dict], dispatch_id: int, brief: str, inventory: list[dict]) -> dict:
    """Prior assignments expose only the analyst's own briefs and final reports."""
    previous = [
        {"step_id": step["step_id"], "probe_brief": step["visible_inputs"]["probe_brief"],
         "report": step["output"]["action_payload"]["report"]}
        for step in steps if step["agent"] == "analyst"
    ]
    return {"dispatch_from_step": dispatch_id, "probe_brief": brief,
            "workspace_inventory": inventory, "prior_own_reports": previous}


def investigate(*, prompt: str, context: dict, tools: AnalystTools, max_turns: int, complete: Callable,
                reject: Callable, record: Callable, replay: list[dict], finish_replay: bool,
                before: Callable, replay_turn: Callable) -> Findings:
    messages = [{"role": "system", "content": prompt},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False, indent=2)}]

    # A controlled tool-result branch replays only its prescribed observation prefix.
    for i, item in enumerate(replay):
        call = FunctionCall(item["tool_call_id"], item["tool"], json.dumps(item["args"], ensure_ascii=False))
        response = {"role": "assistant", "content": "", "tool_calls": [call.assistant_call()]}
        replay_turn(messages, tools.available(), response)
        before(call)
        observation = tools.execute(call, recorded_result=item["orig_result"])
        if isinstance(observation, Findings) or observation.index != i:
            raise ValueError("Replay must contain only ordered profiling observations.")
        record(observation)
        messages.extend([response, call.reply(observation.result)])

    # Keep a final report turn and three recovery attempts. A bad envelope never counts as a probe.
    turns = 0 if finish_replay else max_turns
    for turn in range(turns + 3):
        report_only = finish_replay or (turn >= turns - 1 and tools.count > 0)
        response = complete(messages, tools.available(report_only=report_only), max_tokens=4096)
        try:
            calls = FunctionCall.from_message(response)
            if not calls:
                raise ValueError("Invoke a profiling tool or call report_findings separately.")
        except ValueError as exc:
            reject("analyst", "(invalid call)", str(exc))
            messages.append({"role": "user", "content": str(exc)})
            continue

        messages.append({"role": "assistant", "content": response.get("content") or "",
                         "tool_calls": [call.assistant_call() for call in calls]})
        for call in calls:
            before(call)
            try:
                action = tools.execute(call, batch_size=len(calls), report_only=report_only)
            except ValueError as exc:
                error = reject("analyst", call.name, str(exc), call=call)
                messages.append(call.reply(error))
                continue
            if isinstance(action, Findings):
                return action
            record(action)
            messages.append(call.reply(action.result))
    raise RuntimeError(f"Analyst did not finish report_findings after dispatch {context['dispatch_from_step']}")

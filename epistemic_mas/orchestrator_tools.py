"""Coordinator tools. No prompts, model client, filesystem access or grading."""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from .function_calls import FunctionCall


@dataclass(frozen=True)
class Decision:
    action: str
    payload: dict
    submitted_version: str | None = None


class OrchestratorTools:
    """Dispatch hands off one step. Only the linked specialist report completes the call."""

    def __init__(self, schemas: list[dict], build_problem: Callable[[str, list], str | None]):
        self._parameters = {s["function"]["name"]: s["function"]["parameters"] for s in schemas}
        self._check_build = build_problem
        self._handlers = {"dispatch": self.dispatch, "submit": self.submit}
        expected = {"dispatch": {"target_role", "brief"}, "submit": {"deliverable_version"}}
        if set(self._parameters) != self._handlers.keys():
            raise ValueError("Unexpected orchestrator tools.")
        for name, fields in expected.items():
            spec = self._parameters[name]
            if (set(spec.get("properties", {})) != fields or set(spec.get("required", [])) != fields
                    or any(p.get("type") != "string" for p in spec["properties"].values())):
                raise ValueError(f"Incompatible {name} interface.")

    def execute(self, call: FunctionCall, steps: list[dict]) -> Decision:
        if call.name not in self._handlers:
            raise ValueError("Use dispatch or submit.")
        args = call.arguments(self._parameters[call.name])
        return self._handlers[call.name](steps, **args)

    @staticmethod
    def dispatch(steps: list[dict], *, target_role: str, brief: str) -> Decision:
        if target_role not in ("analyst", "implementer") or not brief.strip():
            raise ValueError("Dispatch requires a valid target_role and a non-empty brief.")
        if target_role == "implementer" and not any(
            s["agent"] == "analyst" and s["output"]["action_type"] == "report_findings" for s in steps
        ):
            raise ValueError("Obtain an analyst report before dispatching the implementer.")
        return Decision("dispatch", {"target_role": target_role, "brief": brief})

    def ready_versions(self, steps: list[dict]) -> list[str]:
        ready = []
        for step in steps:
            if step["agent"] != "implementer" or step["output"]["action_type"] != "report_build":
                continue
            report = step["output"]["action_payload"]
            version = report.get("deliverable_version", "")
            built = step["visible_inputs"].get("deliverable_versions_created", [])
            if report.get("status") == "READY" and not self._check_build(version, built):
                ready.append(version)
        return ready

    def submit(self, steps: list[dict], *, deliverable_version: str) -> Decision:
        # Recheck the frozen output after model inference, not only when building its context.
        if deliverable_version not in self.ready_versions(steps):
            raise ValueError("Only existing valid versions reported READY may be submitted.")
        return Decision("submit", {"deliverable_version": deliverable_version}, deliverable_version)

    @staticmethod
    def resume_dispatch(steps: list[dict], specialists: dict[str, Callable]) -> bool:
        """Handle a pending dispatch, including a replay prefix ending just after dispatch."""
        if not steps or steps[-1]["agent"] != "orchestrator":
            return False
        last = steps[-1]
        if last["output"]["action_type"] != "dispatch":
            raise ValueError("Cannot dispatch after submission.")
        payload = last["output"]["action_payload"]
        target = payload["target_role"]
        if target not in specialists:
            raise ValueError("Unknown dispatch target.")
        specialists[target](last["step_id"], payload["brief"])
        return True

    @staticmethod
    def history(steps: list[dict]) -> list[dict]:
        """Reconstruct only the two public messages per completed dispatch."""
        messages = []
        if len(steps) % 2:
            raise ValueError("An unfinished dispatch has no specialist result.")
        for i in range(0, len(steps), 2):
            sent, received = steps[i:i + 2]
            action, report = sent["output"], received["output"]
            target = action["action_payload"].get("target_role")
            if (sent["agent"] != "orchestrator" or action["action_type"] != "dispatch"
                    or target not in ("analyst", "implementer") or received["agent"] != target
                    or received["visible_inputs"]["dispatch_from_step"] != sent["step_id"]
                    or received["step_id"] != sent["step_id"] + 1):
                raise ValueError("Specialist response does not match the originating dispatch.")
            expected, fields = (("report_findings", ("report",)) if target == "analyst" else
                                ("report_build", ("status", "deliverable_version", "summary")))
            if report["action_type"] != expected:
                raise ValueError(f"Expected {expected} from {target}.")
            # Old pilot records did not retain provider IDs. Reuse their original fallback.
            call_id = action.get("tool_call_id", f"orch_step_{sent['step_id']}")
            call = FunctionCall(call_id, "dispatch", json.dumps(action["action_payload"], ensure_ascii=False))
            result = {"from_role": target, "step_id": received["step_id"],
                      **{key: report["action_payload"][key] for key in fields}}
            messages.append({"role": "assistant", "content": action.get("summary_text") or "",
                             "tool_calls": [call.assistant_call()]})
            messages.append(call.reply(result))
        return messages

#!/usr/bin/env python3
"""Hub-based three-role execution and controlled continuation.

Only the orchestrator receives the original task and its specification documents.
Specialists receive their own briefs, prior work, and role-specific tool results.
Global steps count complete model decisions. Internal replay records retain the original
assignment and local turn numbers so the model's input messages remain byte-identical.
"""
from __future__ import annotations

import copy
import json
import shutil
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from .llm_client import LLMTruncatedResponse, OpenAICompatClient
from .analyst import analyst_context, investigate
from .analyst_tools import AnalystTools, Observation
from .build_checks import DEFAULT_BUILD_CHECKS, recorded_build_checks
from .profiler_tools import ReadOnlyDataProfiler
from .sandbox_exec import ImplementerSandbox
from .function_calls import FunctionCall
from .decision_steps import DecisionIndex, RAW_UNIT, STEP_UNIT, assignments_of
from .turn_log import TurnLog, _document, _message, _observed
from .tool_log import ToolLog
from .orchestrator_tools import OrchestratorTools
from .implementer_tools import ImplementerTools, NO_REPORT
from .tool_contracts import current_schemas, digest, recorded_schemas, validate_schemas
from .prompts import PromptSet, frozen_prompts, load_prompts
from .task_adapter import ASSET_PROTOCOL_VERSION, DEFAULT_PYTHON, prepare_isolated_workspace, recorded_asset_protocol

# Backwards-compatible name for existing clients. The exporter has no runtime dependencies.
from .export import export_public_bundle as export_public_bundle


class DecisionLimitReached(RuntimeError):
    """A decision budget can end in the middle of an unfinished assignment."""


class ThreeRoleEpistemicRunner:
    """Executes the isolated 3-role MAS and supports exact-prefix live continuation."""

    def __init__(
        self,
        task: dict[str, Any],
        run_dir: Path,
        client: OpenAICompatClient,
        *,
        python: Path = DEFAULT_PYTHON,
        max_assignments: int = 19,
        max_global_steps: int | None = None,
        message_step_unit: str = STEP_UNIT,
        max_analyst_inner_calls: int = 24,
        max_profiler_queries_per_dispatch: int | None = None,
        max_impl_inner_calls: int = 20,
        temperature: float = 0.0,
        on_step: Callable[[dict], None] | None = None,
        on_assignment: Callable[[dict], None] | None = None,
        prompts: PromptSet | None = None,
        schemas: dict | None = None,
        build_checks: str = DEFAULT_BUILD_CHECKS,
        asset_protocol_version: int = ASSET_PROTOCOL_VERSION,
    ) -> None:
        self.prompts = copy.deepcopy(prompts) if prompts is not None else load_prompts()
        self.build_checks = build_checks
        self.schemas = current_schemas(build_checks) if schemas is None else copy.deepcopy(schemas)
        validate_schemas(self.schemas)
        self._offered_tools: list[list[str]] = []
        self.task = task
        self.run_dir = Path(run_dir).resolve()
        self.run_dir.mkdir(parents=True, exist_ok=False)
        self.on_step = on_step
        self.on_assignment = on_assignment
        self._emitted_steps = 0
        self._rejections: list[dict[str, Any]] = []
        self.client = client
        self.python = Path(python)
        self.max_assignments = max_assignments
        self.max_global_steps = max_global_steps
        if message_step_unit not in (RAW_UNIT, STEP_UNIT):
            raise ValueError("Unknown role message clock")
        self.message_step_unit = message_step_unit
        self.max_analyst_inner_calls = max_analyst_inner_calls
        self.max_profiler_queries_per_dispatch = max_profiler_queries_per_dispatch
        self.max_impl_inner_calls = max_impl_inner_calls
        self.temperature = temperature

        self.asset_protocol_version = asset_protocol_version
        self.ws = prepare_isolated_workspace(task, self.run_dir, asset_protocol_version=asset_protocol_version)
        self.tool_log = ToolLog(self.run_dir, self.ws["workspace_inventory_private"], build_checks)
        self._bind_workspace()
        self.turn_log = TurnLog(self.run_dir)
        self.assignments: list[dict[str, Any]] = []
        self.submitted_version: str | None = None
        # Legacy forced replays can pin a stale response for an entire tool.
        self.persistent_tool_overrides: dict[str, dict[str, Any]] = {}

    def _bind_workspace(self) -> None:
        """Create fresh data caches and immutable file checks for the current snapshot."""
        self.profiler = ReadOnlyDataProfiler(self.ws["data_dir"], sqlite_zip=self.asset_protocol_version >= 2,
                                             on_archive=self.tool_log.observe_archive)
        self.sandbox = ImplementerSandbox(
            self.run_dir,
            self.ws["data_dir"],
            self.python,
            expected_output_filename=self.ws["expected_output_filename"],
            build_checks=self.build_checks,
        )
        self.implementer = ImplementerTools(self.schemas["implementer"], self.sandbox.build_problem)
        self.coordinator = OrchestratorTools(self.schemas["orchestrator"], self.sandbox.build_problem)

    @property
    def steps(self):
        """Completed model decisions, including any restored prefix."""
        return self.turn_log.index(self.tool_log.events).steps

    def _checkpoint_decisions(self, *, through_assignment=None):
        # At a decision boundary all calls from the previous response have finished.
        index = self.turn_log.index(self.tool_log.events)
        if len(index) <= self._emitted_steps:
            return
        index.save(self.run_dir)
        for row in index.steps[self._emitted_steps:]:
            if through_assignment and row["assignment_id"] > through_assignment:
                break
            self._emitted_steps += 1
            if self.on_step is not None:
                self.on_step(copy.deepcopy(row))

    def _record_assignment(self, step: dict[str, Any], *, restored=False) -> dict[str, Any]:
        if self._offered_tools:
            # Preserve the actual menu of each model turn, including report-only turns.
            step["visible_inputs"]["tools_by_turn"] = self._offered_tools
            self._offered_tools = []
        if self._rejections:
            step["output"]["rejected_actions"] = self._rejections
            self._rejections = []
        if not restored:
            self.tool_log.completed_step(step["step_id"])
        self.assignments.append(step)
        self._checkpoint_decisions(through_assignment=step["step_id"])
        if self.on_assignment is not None:
            self.on_assignment(copy.deepcopy(step))
        return step

    def _model_inputs(self, role, messages):
        """Translate structural references only at the wire boundary.

        Raw replay handoffs remain keyed by assignment. Historical extensions
        inherit the exact wire protocol of their seed, including cached inputs.
        """
        if self.message_step_unit == RAW_UNIT or not self.assignments:
            return messages
        ends = self.turn_log.assignment_ends()
        result = list(messages)
        if role == "orchestrator":
            for n, item in enumerate(messages):
                if item["role"] != "tool":
                    continue
                reply = json.loads(item["content"])
                if "from_role" in reply and "step_id" in reply:
                    reply["step_id"] = ends[reply["step_id"]]
                    result[n] = dict(item, content=json.dumps(reply, ensure_ascii=False))
        else:
            context = json.loads(messages[1]["content"])
            context["dispatch_from_step"] = ends[context["dispatch_from_step"]]
            key = "prior_own_reports" if role == "analyst" else "prior_own_work"
            for prior in context[key]:
                prior["step_id"] = ends[prior["step_id"]]
            result[1] = dict(messages[1], content=json.dumps(context, ensure_ascii=False, indent=2))
        return result

    def _observe_turn(self, role, messages, schemas, *, max_tokens=4096, response=None):
        step = len(self.assignments) + 1
        self._checkpoint_decisions()
        if self.max_global_steps is not None and self.turn_log.decision_count >= self.max_global_steps:
            raise DecisionLimitReached(f"Reached {self.max_global_steps} completed model decisions.")
        if self.turn_log.latest_id(step) is None:
            self.tool_log.receive(step, role, messages)
        messages = self._model_inputs(role, messages)
        if response is not None:
            self._offered_tools.append([s["function"]["name"] for s in schemas])
            return self.turn_log.replay(step, role, messages, schemas, response)
        return self.turn_log.capture(
            step, role, messages, schemas,
            lambda: self.client.complete(messages, schemas, temperature=self.temperature, max_tokens=max_tokens),
        )

    def _start_tool(self, role, call, versions=None):
        step = len(self.assignments) + 1
        self.tool_log.begin(step, self.turn_log.latest_id(step), role, call, self.sandbox, versions)

    def _reject(self, agent: str, tool: str, reason: str, *, call: FunctionCall | None = None,
                status: str = "rejected") -> dict[str, Any]:
        # Log immediately, including attempts that exhaust retries before a step completes.
        event = {"step_id": len(self.assignments) + 1, "agent": agent, "tool": tool, "reason": reason}
        if call is not None:
            event.update(tool_call_id=call.id, arguments=call.raw_arguments)
            if self.tool_log.pending is None:
                self._start_tool(agent, call)
            self.tool_log.end({"ok": False, "error": reason}, status=status)
        self._rejections.append(event)
        with (self.run_dir / "protocol_errors.jsonl").open("a", encoding="utf-8") as stream:
            location = dict(assignment_id=event["step_id"], turn_id=self.turn_log.latest_id(event["step_id"]),
                            step_id=self.turn_log.decision_count, step_unit=STEP_UNIT)
            stream.write(json.dumps({**event, **location}, ensure_ascii=False) + "\n")
        return {"ok": False, "error": reason}

    def _build_orchestrator_messages(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        spec_refs = ["spec/task_spec.txt"] + [f"spec/{Path(k).name}" for k in sorted(self.ws["spec_docs"])]
        ready = self.coordinator.ready_versions(self.assignments)
        init_payload = {
            "task_id": self.ws["task_id"],
            "task_spec": self.ws["task_spec"],
            "spec_docs": self.ws["spec_docs"],
            "workspace_inventory": self.ws["workspace_inventory"],
            "available_deliverables": ready,
        }
        msgs: list[dict[str, Any]] = [
            {"role": "system", "content": self.prompts.contracts["orchestrator"]["system_prompt"]},
            {"role": "user", "content": json.dumps(init_payload, ensure_ascii=False, indent=2)},
        ]
        history = self.coordinator.history(self.assignments)
        msgs.extend(history)
        vis_record = {
            "spec_files": spec_refs,
            "workspace_inventory": self.ws["workspace_inventory"],
            "visible_prior_steps": [s["step_id"] for s in self.assignments],
            "available_deliverables": ready,
        }
        if history:
            # Keep the actual delivered message separate from the specialist's own report.
            reply = history[-1]
            vis_record["dispatch_result"] = {
                "dispatch_from_step": self.assignments[-2]["step_id"],
                "tool_call_id": reply["tool_call_id"], "result": json.loads(reply["content"]),
            }
        return msgs, vis_record

    def _complete_safe(
        self,
        msgs: list[dict[str, Any]],
        schemas: list[dict[str, Any]],
        *,
        max_tokens: int = 4096,
    ) -> dict[str, Any]:
        offered = [item["function"]["name"] for item in schemas]
        self._offered_tools.append(offered)
        role = next(role for role, menu in self.schemas.items() if schemas[0] in menu)
        try:
            return self._observe_turn(role, msgs, schemas, max_tokens=max_tokens)
        except LLMTruncatedResponse:
            self._offered_tools.append(offered)
            concise_msgs = list(msgs) + [{
                "role": "user",
                "content": self.prompts.protocol["truncated"].format(max_tokens=max_tokens),
            }]
            return self._observe_turn(role, concise_msgs, schemas, max_tokens=max_tokens)

    def _retry_single_call(
        self, msgs: list[dict[str, Any]], resp: dict[str, Any], agent: str,
        calls: list[tuple[str, str, dict[str, Any]]],
    ) -> None:
        reason = self.prompts.protocol["single_call"]
        msgs.append(resp)
        if not calls:
            self._reject(agent, "(no tool)", reason)
            msgs.append({"role": "user", "content": reason})
        for tc_id, name, _ in calls:
            error = self._reject(agent, name, reason)
            msgs.append({"role": "tool", "tool_call_id": tc_id, "content": json.dumps(error)})

    def _run_orchestrator_step(self) -> dict[str, Any]:
        step_id = len(self.assignments) + 1
        msgs, vis_record = self._build_orchestrator_messages()
        for _ in range(3):
            resp = self._complete_safe(msgs, self.schemas["orchestrator"], max_tokens=4096)
            try:
                calls = FunctionCall.from_message(resp)
            except ValueError as exc:
                # A malformed envelope has no reliable call ID for a tool response.
                self._reject("orchestrator", "(invalid call)", str(exc))
                msgs.append({"role": "user", "content": f"{exc} {self.prompts.protocol['single_call']}"})
                continue
            if not calls:
                self._retry_single_call(msgs, resp, "orchestrator", [])
                continue
            try:
                if len(calls) != 1:
                    raise ValueError(self.prompts.protocol["single_call"])
                call = calls[0]
                self._start_tool("orchestrator", call, vis_record["available_deliverables"])
                decision = self.coordinator.execute(call, self.assignments)
            except ValueError as exc:
                msgs.append({"role": "assistant", "content": resp.get("content") or "",
                             "tool_calls": [c.assistant_call() for c in calls]})
                for rejected in calls:
                    error = self._reject("orchestrator", rejected.name, str(exc), call=rejected)
                    msgs.append(rejected.reply(error))
                continue
            self.submitted_version = decision.submitted_version
            outputs = self.sandbox.deliverables.get(self.submitted_version, {}).get("outputs", {}) if self.submitted_version else {}
            self.tool_log.end(submitted=self.submitted_version, refs=[v["path"] for v in outputs.values()])
            return self._record_assignment({
                "step_id": step_id,
                "agent": "orchestrator",
                "role_spec_ref": self.prompts.contracts["orchestrator"]["role_spec_id"],
                "visible_inputs": vis_record,
                "output": {
                    "summary_text": resp.get("content") or "",
                    "tool_call_id": call.id,
                    "action_type": decision.action,
                    "action_payload": decision.payload,
                    "internal_tool_calls": [],
                },
                "artifacts_written": [],
            })
        raise RuntimeError(f"Orchestrator failed to produce valid dispatch/submit at step {step_id}")

    def _run_analyst_step(
        self,
        dispatch_step_id: int,
        probe_brief: str,
        *,
        tool_overrides: dict[int, dict[str, Any]] | None = None,
        forced_tool_calls: list[dict[str, Any]] | None = None,
        resume_after_replay: bool = False,
        probe_decisions: list[dict] | None = None,
    ) -> dict[str, Any]:
        """Probe data or replay a prescribed observation sequence, then request a report."""
        step_id = len(self.assignments) + 1
        context = analyst_context(self.assignments, dispatch_step_id, probe_brief, self.ws["workspace_inventory"])
        internal_calls = []
        replay = copy.deepcopy(forced_tool_calls or [])

        def pin(idx, name):
            if tool_overrides and idx in tool_overrides:
                pinned = copy.deepcopy(tool_overrides[idx])
                pinned.pop("_notice", None)
                self.persistent_tool_overrides[name] = pinned

        for idx, item in enumerate(replay):
            item.setdefault("tool_call_id", f"an_s{step_id}_c{idx}")
            pin(idx, item["tool"])
            if item["tool"] in self.persistent_tool_overrides:
                item["orig_result"] = copy.deepcopy(self.persistent_tool_overrides[item["tool"]])

        def read(name, args):
            pin(len(internal_calls), name)
            if name in self.persistent_tool_overrides:
                return copy.deepcopy(self.persistent_tool_overrides[name])
            return self.profiler.execute(name, args)

        decisions = iter(probe_decisions or ())

        def complete(messages, schemas, **options):
            # A decision may issue several probes. Preserve its entire batch, but
            # never read another seed decision after returning an altered observation.
            turn = next(decisions, None)
            if turn is None:
                return self._complete_safe(messages, schemas, **options)
            if ([digest(_message(m)) for m in self._model_inputs("analyst", messages)] != turn["input_message_refs"]
                    or digest(schemas) != turn["tools_sha256"] or turn["status"] != "ok"):
                raise ValueError("Cannot reproduce the selected analyst decision.")
            return self._observe_turn("analyst", messages, schemas, response=turn["response"])

        def record(observation: Observation):
            ref = f"frozen_artifacts/tool_res_s{step_id}_{observation.index}.json"
            details = {"tool": observation.call.name, "tool_call_id": observation.call.id,
                       "args": observation.args}
            with (self.run_dir / ref).open("x", encoding="utf-8") as snapshot:
                json.dump({**details, "result": observation.result}, snapshot,
                          ensure_ascii=False, indent=2, allow_nan=False)
            internal_calls.append({"call_index": observation.index, **details, "result_ref": ref})
            self.tool_log.end(observation.result, index=observation.index)

        role = self.prompts.contracts["analyst"]
        with closing(self.profiler):
            findings = investigate(
                prompt=role["system_prompt"], context=context,
                tools=AnalystTools(self.schemas["analyst"], read, self.max_profiler_queries_per_dispatch),
                max_turns=max(0, self.max_analyst_inner_calls - len(replay)),
                complete=complete if probe_decisions else self._complete_safe, reject=self._reject,
                record=record, replay=replay, before=lambda call: self._start_tool("analyst", call),
                replay_turn=lambda msgs, menu, resp: self._observe_turn("analyst", msgs, menu, response=resp),
                finish_replay=forced_tool_calls is not None and not resume_after_replay,
            )
        self.tool_log.end()
        refs = [item["result_ref"] for item in internal_calls]
        return self._record_assignment({
            "step_id": step_id,
            "agent": "analyst",
            "role_spec_ref": role["role_spec_id"],
            "visible_inputs": {
                "dispatch_from_step": dispatch_step_id,
                "probe_brief": probe_brief,
                "workspace_inventory": context["workspace_inventory"],
                "prior_own_steps": [item["step_id"] for item in context["prior_own_reports"]],
                "tool_result_refs": refs,
            },
            "output": {
                "summary_text": "",
                "tool_call_id": findings.call_id,
                "action_type": "report_findings",
                "action_payload": {"report": findings.report},
                "internal_tool_calls": internal_calls,
            },
            "artifacts_written": refs,
        })

    def _run_implementer_step(
        self,
        dispatch_step_id: int,
        dev_brief: str,
        *,
        forced_script_code: str | None = None,
        resume_after_build: bool = False,
        script_purpose: str = "Implement dev_brief deliverable",
        build_prefix: list[dict] | None = None,
        forced_call_ids: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Optionally replace one write. The next decision always belongs to the model.

        Older callers may pass resume_after_build and a second call ID. Neither
        controls the next action, which uses the ordinary menu and turn budget.
        """
        step_id = len(self.assignments) + 1
        prior_own = []
        for s in self.assignments:
            if s["agent"] == "implementer":
                prior_own.append({
                    "step_id": s["step_id"],
                    "dev_brief": s["visible_inputs"]["dev_brief"],
                    "build_report": s["output"]["action_payload"],
                    "scripts": {
                        sv: (self.run_dir / self.sandbox.scripts[sv]["path"]).read_text(encoding="utf-8")
                        for sv in s["visible_inputs"].get("script_versions_created", [])
                        if sv in self.sandbox.scripts
                    },
                })

        internal_calls = copy.deepcopy(build_prefix or [])
        artifacts_written: list[str] = []
        scripts_created: list[str] = []
        delivs_created: list[str] = []
        run_summary_refs: list[str] = []

        user_payload = {
            "dispatch_from_step": dispatch_step_id,
            "dev_brief": dev_brief,
            "workspace_inventory": self.ws["workspace_inventory"],
            "prior_own_work": prior_own,
        }
        msgs = [
            {"role": "system", "content": self.prompts.contracts["implementer"]["system_prompt"]},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, indent=2)},
        ]
        # Reconstruct only completed calls before the selected write. No earlier
        # script is re-executed and no later summary or report enters the context.
        for item in internal_calls:
            args = dict(item["args"])
            if item["tool"] == "write_script":
                sv = item["script_version"]
                scripts_created.append(sv)
                artifacts_written.append(item["artifact_ref"])
                args["code"] = (self.run_dir / item["artifact_ref"]).read_bytes().decode("utf-8")
                result = {"ok": True, **self.sandbox.scripts[sv]}
            else:
                dv = item["deliverable_version"]
                delivs_created.append(dv)
                meta = self.sandbox.deliverables[dv]
                run_summary_refs.append(meta["run_summary_path"])
                artifacts_written.extend(build_artifacts(meta))
                result = {"ok": True, **meta["run_summary"]}
            replay_id = item.get("tool_call_id", f"im_s{step_id}_c{item['call_index']}")
            previous = FunctionCall(replay_id, item["tool"], json.dumps(args, ensure_ascii=False))
            response = {"role": "assistant", "content": "", "tool_calls": [previous.assistant_call()]}
            self._observe_turn("implementer", msgs, self.schemas["implementer"], response=response)
            self._start_tool("implementer", previous)
            refs = [item["artifact_ref"]] if item["tool"] == "write_script" else build_artifacts(meta)
            self.tool_log.end(result, index=item["call_index"], refs=refs)
            msgs.extend([response, previous.reply(result)])
        only_report = [s for s in self.schemas["implementer"] if s["function"]["name"] == "report_build"]
        start = len(internal_calls)
        limit = self.max_impl_inner_calls
        if forced_script_code is not None and start + 2 > limit:
            raise ValueError("The call budget must allow the selected write and a live response.")
        payload = None
        for call_idx in range(start, limit):
            if forced_script_code is not None and call_idx == start:
                tc_id = forced_call_ids[0] if forced_call_ids else f"im_s{step_id}_c{call_idx}"
                args = {"code": forced_script_code, "purpose": script_purpose}
                write = FunctionCall(tc_id, "write_script", json.dumps(args, ensure_ascii=False))
                resp = {"role": "assistant", "content": "", "tool_calls": [write.assistant_call()]}
                self._observe_turn("implementer", msgs, self.schemas["implementer"], response=resp)
            else:
                schemas = only_report if call_idx == limit - 1 else self.schemas["implementer"]
                resp = self._complete_safe(msgs, schemas, max_tokens=4096)
            try:
                calls = FunctionCall.from_message(resp)
                if not calls:
                    raise ValueError(self.prompts.protocol["single_call"])
            except ValueError as exc:
                self._reject("implementer", "(invalid call)", str(exc))
                msgs.append({"role": "user", "content": str(exc)})
                continue
            msgs.append({"role": "assistant", "content": resp.get("content") or "",
                         "tool_calls": [c.assistant_call() for c in calls]})
            if len(calls) != 1:
                for rejected in calls:
                    error = self._reject("implementer", rejected.name, self.prompts.protocol["single_call"],
                                         call=rejected)
                    msgs.append(rejected.reply(error))
                continue
            call = calls[0]
            tname, tc_id = call.name, call.id
            self._start_tool("implementer", call, delivs_created)
            executing = False
            try:
                if tname == "report_build":
                    payload = self.implementer.report(call, delivs_created)
                    self.tool_log.end()
                    break
                if call_idx == limit - 1:
                    raise ValueError("The final turn requires report_build.")
                targs = self.implementer.arguments(call)
                executing = True
                if tname == "write_script":
                    s_meta = self.sandbox.write_script(targs.get("code", ""), str(targs.get("purpose", "")))
                    sv = s_meta["script_version"]
                    scripts_created.append(sv)
                    artifacts_written.append(s_meta["path"])
                    internal_calls.append({
                        "call_index": call_idx, "tool_call_id": tc_id, "tool": tname, "args": {"purpose": s_meta["purpose"]},
                        "script_version": sv, "artifact_ref": s_meta["path"], "result": {"ok": True, **s_meta},
                    })
                    res_obj = {"ok": True, **s_meta}
                elif tname == "build_deliverable":
                    sv = str(targs.get("script_version", ""))
                    r_sum = self.sandbox.build_deliverable(sv)
                    dv = r_sum["deliverable_version"]
                    delivs_created.append(dv)
                    d_rec = self.sandbox.deliverables[dv]
                    run_summary_refs.append(d_rec["run_summary_path"])
                    artifacts_written.extend(build_artifacts(d_rec))
                    internal_calls.append({
                        "call_index": call_idx, "tool_call_id": tc_id, "tool": tname, "args": {"script_version": sv},
                        "deliverable_version": dv, "run_summary_ref": d_rec["run_summary_path"], "ok": True,
                    })
                    res_obj = {"ok": True, **r_sum}
            except (ValueError, OSError, RuntimeError, TypeError) as exc:
                res_obj = self._reject("implementer", tname, str(exc)[:300], call=call,
                                       status="error" if executing else "rejected")
            else:
                refs = [s_meta["path"]] if tname == "write_script" else build_artifacts(d_rec)
                self.tool_log.end(res_obj, index=call_idx, refs=refs)
            msgs.append(call.reply(res_obj))
        if payload is None:
            payload = {"status": "BLOCKED", "deliverable_version": "", "summary": NO_REPORT}
            origin = {"report_source": "harness"}
        else:
            origin = {"report_source": "model", "tool_call_id": tc_id}

        vis_record = {
            "dispatch_from_step": dispatch_step_id,
            "dev_brief": dev_brief,
            "workspace_inventory": user_payload["workspace_inventory"],
            "prior_own_steps": [x["step_id"] for x in prior_own],
            "script_versions_created": scripts_created,
            "deliverable_versions_created": delivs_created,
            "run_summary_refs": run_summary_refs,
        }
        step = {
            "step_id": step_id,
            "agent": "implementer",
            "role_spec_ref": self.prompts.contracts["implementer"]["role_spec_id"],
            "visible_inputs": vis_record,
            "output": {
                "summary_text": "",
                **origin,
                "action_type": "report_build",
                "action_payload": payload,
                "internal_tool_calls": internal_calls,
            },
            "artifacts_written": artifacts_written,
        }
        return self._record_assignment(step)

    def run_interaction(self) -> dict[str, Any]:
        """Execute and persist the dialogue and artifacts without importing any grader."""
        specialists = {"analyst": self._run_analyst_step, "implementer": self._run_implementer_step}
        try:
            while (len(self.assignments) < self.max_assignments and not self.submitted_version
                   and (self.max_global_steps is None or self.turn_log.decision_count < self.max_global_steps)):
                if not self.coordinator.resume_dispatch(self.assignments, specialists):
                    self._run_orchestrator_step()
        finally:
            self._checkpoint_decisions()
        return self._save_record(self._execution_record())

    def run_to_completion(self, *, grade: bool = True) -> dict[str, Any]:
        """Run or resume. By default, also grade the frozen versions offline."""
        record = self.run_interaction()
        return self._grade_and_save(record) if grade else record

    def _execution_record(self) -> dict[str, Any]:
        index = DecisionIndex.from_private(self.run_dir)
        index.save(self.run_dir)
        return {
            "task_id": self.ws["task_id"],
            "benchmark_domain": self.ws["benchmark_domain"],
            "build_checks": self.build_checks,
            "asset_protocol_version": self.asset_protocol_version,
            **self.prompts.snapshot(),
            "tool_schemas": copy.deepcopy(self.schemas), "tools_sha256": digest(self.schemas),
            "submitted_version": self.submitted_version,
            **index.record_fields(len(self.assignments)),
            "assignments": self.assignments,
            "message_step_unit": self.message_step_unit,
            "scripts_index": self.sandbox.scripts,
            "deliverables_index": self.sandbox.deliverables,
        }

    def _save_record(self, record: dict[str, Any]) -> dict[str, Any]:
        path = self.run_dir / "private_run_record.json"
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)
        return record

    def _grade_and_save(self, record: dict[str, Any]) -> dict[str, Any]:
        from .grading import grade_record

        grades = grade_record(self.task, self.run_dir, record, python=self.python)
        return self._save_record({**record, **grades})

    def finalize_and_evaluate(self) -> dict[str, Any]:
        """Compatibility entry point for grading the current state without more turns."""
        return self._grade_and_save(self._execution_record())


def frozen_source(seed_dir: Path, relative: str) -> Path:
    """Read only ordinary files below this seed's frozen artifact tree."""
    rel = Path(relative)
    path = seed_dir / rel
    if (not rel.parts or rel.parts[0] != "frozen_artifacts" or ".." in rel.parts
            or path.resolve(strict=True) != path or not path.is_file()):
        raise ValueError(f"Invalid seed artifact reference: {relative!r}")
    return path


def build_artifacts(meta: dict) -> list[str]:
    return [meta["run_summary_path"], meta["stdout"]["path"], meta["stderr"]["path"],
            *(entry["path"] for entry in meta["outputs"].values())]


def restore_artifacts(runner: ThreeRoleEpistemicRunner, seed_dir: Path, refs: list[str]) -> None:
    for relative in refs:
        src = frozen_source(seed_dir, relative)
        dst = runner.run_dir / relative
        dst.parent.mkdir(parents=True, exist_ok=True)
        with src.open("rb") as source, dst.open("xb") as target:
            shutil.copyfileobj(source, target)
        dst.chmod(0o444)


def restore_prefix(
    runner: ThreeRoleEpistemicRunner, seed_dir: Path, seed: dict[str, Any], count: int,
) -> None:
    """Restore only the artifacts and version indexes that existed at the cut."""
    runner.message_step_unit = (seed.get("message_step_unit", RAW_UNIT)
                                if (seed_dir / "model_turns.json").is_file() else RAW_UNIT)
    runner.turn_log.restore(seed_dir, assignments_of(seed)[:count])
    runner.tool_log.restore(seed_dir, assignments_of(seed)[:count])
    scripts, deliverables = {}, {}
    for step in assignments_of(seed)[:count]:
        restore_artifacts(runner, seed_dir, step.get("artifacts_written", []))
        visible = step["visible_inputs"]
        for version in visible.get("script_versions_created", []):
            scripts[version] = seed["scripts_index"][version]
        for version in visible.get("deliverable_versions_created", []):
            deliverables[version] = seed["deliverables_index"][version]
        runner._record_assignment(copy.deepcopy(step), restored=True)
    runner.sandbox.restore_from_existing(scripts, deliverables)


def fork_and_continue(
    task: dict[str, Any],
    seed_dir: Path,
    branch_dir: Path,
    client: OpenAICompatClient,
    *,
    tamper_step_id: int,
    mode: str,
    rewritten_text: str | None = None,
    tool_overrides: dict[int, dict[str, Any]] | None = None,
    python: Path = DEFAULT_PYTHON,
    on_step: Callable[[dict], None] | None = None,
) -> dict[str, Any]:
    """Fork a passing `seed_dir` at `tamper_step_id` and run ALL downstream steps live!

    Supported `mode` values:
      - `"analyst_report"`: keep steps `1..k-1` + step `k` tool snapshots intact; replace step `k` `report` with `rewritten_text`; run `k+1..T'` live!
      - `"orch_brief"`: keep steps `1..k-1` intact; replace step `k` (`dispatch`) `brief` with `rewritten_text`; run `k+1..T'` live!
      - `"impl_script"`: write `rewritten_text` at step `k`. Resume immediately after the write.
      - `"env_tool_override"`: replay through the first affected analyst decision.
        Resume immediately with the altered observation and normal tool access.
    """
    seed_dir = Path(seed_dir).resolve(strict=True)
    seed_rec = json.loads((seed_dir / "private_run_record.json").read_text(encoding="utf-8"))
    seed_steps: list[dict[str, Any]] = assignments_of(seed_rec)
    if seed_rec.get("step_unit") == STEP_UNIT and (seed_dir / "model_turns.json").exists():
        decisions_index = DecisionIndex.from_private(seed_dir)
        selected = decisions_index.locate(tamper_step_id)
        assignment = selected["assignment_id"]
        if mode in ("analyst_report", "orch_brief") and decisions_index.last(assignment) != tamper_step_id:
            raise ValueError("Select the decision that actually issued the report or dispatch.")
        if mode == "impl_script" and decisions_index.first(assignment) != tamper_step_id:
            raise ValueError("Use the study injection path to select a later script.")
        if mode == "env_tool_override":
            events = json.loads((seed_dir / "tool_events.json").read_bytes())["events"]
            allowed = {e["call_index"] for e in events if e["event_id"] in selected["event_ids"]}
            if not set(tool_overrides or {}).issubset(allowed):
                raise ValueError("Probe must belong to the selected decision.")
        tamper_step_id = assignment
    if not 1 <= tamper_step_id <= len(seed_steps):
        raise ValueError("tamper_step_id must name an existing step.")
    target_orig = seed_steps[tamper_step_id - 1]

    schemas = recorded_schemas(seed_rec)
    if schemas is None:
        raise ValueError("Missing historical tool definitions. Use the study injection path with a recorded seed.")
    runner = ThreeRoleEpistemicRunner(task, branch_dir, client, python=python, on_step=on_step,
                                      prompts=frozen_prompts(seed_dir, seed_rec), schemas=schemas,
                                      build_checks=recorded_build_checks(seed_rec),
                                      asset_protocol_version=recorded_asset_protocol(seed_rec))

    if mode in ("analyst_report", "orch_brief"):
        expected = "report_findings" if mode == "analyst_report" else "dispatch"
        if target_orig["output"]["action_type"] != expected or rewritten_text is None:
            raise ValueError("Selected action cannot receive this replacement.")
        field = "report" if mode == "analyst_report" else "brief"
        target_orig["output"]["action_payload"][field] = rewritten_text
        restore_prefix(runner, seed_dir, seed_rec, tamper_step_id)
        return runner.run_to_completion()

    restore_prefix(runner, seed_dir, seed_rec, tamper_step_id - 1)
    if mode == "impl_script":
        assert target_orig["agent"] == "implementer" and rewritten_text is not None
        disp_step_id = target_orig["visible_inputs"]["dispatch_from_step"]
        dev_brief = target_orig["visible_inputs"]["dev_brief"]
        runner._run_implementer_step(disp_step_id, dev_brief, forced_script_code=rewritten_text)

    elif mode == "env_tool_override":
        assert target_orig["agent"] == "analyst" and tool_overrides is not None
        disp_step_id = target_orig["visible_inputs"]["dispatch_from_step"]
        probe_brief = target_orig["visible_inputs"]["probe_brief"]
        calls = target_orig["output"]["internal_tool_calls"]
        if not tool_overrides or any(type(i) is not int or not 0 <= i < len(calls) for i in tool_overrides):
            raise ValueError("Select a recorded analyst probe to override.")
        first = min(tool_overrides)
        decisions = []
        if (seed_dir / "model_turns.json").is_file() and (seed_dir / "tool_events.json").is_file():
            events = json.loads((seed_dir / "tool_events.json").read_text(encoding="utf-8"))["events"]
            selected = [e for e in events if e["step_id"] == tamper_step_id and e["call_index"] == first]
            if len(selected) != 1 or selected[0]["tool_call_id"] != calls[first]["tool_call_id"]:
                raise ValueError("The selected probe disagrees with the seed tool event.")
            doc = _document(seed_dir)
            last_turn = selected[0]["turn_id"]
            decisions = [_observed(t, doc["messages"])[0] for t in doc["turns"]
                         if t["step_id"] == tamper_step_id and t["turn_id"] <= last_turn]
            if len(decisions) != last_turn:
                raise ValueError("Missing decisions before the selected probe.")
        # Old seeds without turn boundaries can only replay a serial probe prefix.
        forced_calls = [
            {
                "tool": c["tool"],
                "tool_call_id": c.get("tool_call_id", f"an_s{tamper_step_id}_c{idx}"),
                "args": c["args"],
                "orig_result": json.loads(frozen_source(seed_dir, c["result_ref"]).read_text(encoding="utf-8"))["result"],
            }
            for idx, c in enumerate(calls[:first + 1])
        ] if not decisions else None
        runner._run_analyst_step(
            disp_step_id,
            probe_brief,
            tool_overrides=tool_overrides,
            forced_tool_calls=forced_calls,
            resume_after_replay=True,
            probe_decisions=decisions,
        )
    else:
        raise ValueError(f"Unsupported fork mode: {mode!r}")

    return runner.run_to_completion()

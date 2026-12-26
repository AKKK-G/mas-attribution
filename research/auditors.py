"""Blind, read-only auditors for the public three-role execution bundle."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from epistemic_mas.function_calls import FunctionCall
from epistemic_mas.llm_client import LLMTruncatedResponse
from epistemic_mas.decision_steps import STEP_UNIT
from epistemic_mas.public_fields import check_schema_fields, public_roles, public_steps, public_workspace
from epistemic_mas.tool_contracts import digest, validate_schemas
from epistemic_mas.tool_log import TERMINAL
from .audit_arguments import parse_arguments
from .audit_reads import ReadError
from .audit_protocol import (ALL_AT_ONCE, AUDIT_METHODS, BINARY_SEARCH_FULL_CONTEXT, BINARY_SEARCH_METHODS,
                             CONCISE_METHODS, EARLY_STOP, JUDGE_READS, LAYERS,
                             LEGACY_TRACE_GUIDE_VERSION, LOCAL_OUTPUT_TOKENS, LOCAL_READS,
                             LOCAL_RETRY_OUTPUT_TOKENS, MAX_FORMAT_RETRIES, MAX_LENGTH_RETRIES, MAX_READ_CALLS,
                             OUTPUT_TOKENS, RETRY_OUTPUT_TOKENS, SPECIALIST_READS, length_retry_prompt,
                             STEP_METHODS, TERMINAL_REPORT_METHODS, TWO_STAGE, TWO_STAGE_POLICY,
                             TWO_STAGE_STEP, TWO_STAGE_STEP_METHODS,
                             all_at_once_prompt, audit_definition, binary_choice, binary_halves,
                             binary_ranges, binary_search_prompt,
                             canonical_layer, check_candidate_origin, final_output,
                             instruction as stage_instruction, local_error_report, output_reminder,
                             recover_report, reply_hint, response_object, retry_prompt, shared_audit_text, stage_report,
                             terminal_report, two_stage_prompt,
                             trace_guide, verdict_explanation, wire_report)
from .critical import CRITERION, environment_boundary
from .events import audit_event_position, event_index, event_position, step_unit

METHODS = ("last_agent", "full_trace", "contract", *AUDIT_METHODS)
PROFILES = ("interaction", "trace", "full")

_READS = "A failed read supplies no evidence. Cite the version, file and relevant portion."

_FORMAT = final_output()

_REVIEW = """Prepare a short evidence ledger for independent review. Work in event order.
For each plausible source, cite the exact duty ID in roles, the information actually
available at that point in visible_inputs and tool results, the action and its observed
effect. Compare specification to brief, observations to report, brief to script, and
script to build result as applicable. Distinguish a wrong request from a wrong response
or a changed workspace. For each candidate test whether removing that source alone
would restore success. Separate onset, first effective harm and terminal impact.
Record counterevidence, missing observations and recovered errors.
Do not select a final origin yet."""

_RESOLVE = """Check the preliminary ledger against the original evidence. Use only the
role's stated duties as enforceable obligations. Do not blame specialists for unseen
requirements. Trace the delivered result back through handoffs, rule out repaired
anomalies and distinguish introduction from failure to catch. Recheck necessity
and the earliest qualifying step independently of the notes. Cite duty IDs when
attributing to an agent. Treat the ledger as unverified notes, never as new evidence."""


def _file(root: Path, ref: str) -> Path | None:
    """Every component must stay inside the export, including intermediate directories."""
    path = Path(ref)
    if root.is_symlink() or path.is_absolute() or ".." in path.parts or "\x00" in ref:
        return None
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            return None
    return current if current.is_file() and current.stat().st_nlink == 1 else None


def _json(root: Path, name: str) -> dict:
    path = _file(root, name)
    if path is None:
        raise ValueError(f"Missing or unsafe public file {name}")
    return json.loads(path.read_text(encoding="utf-8"))


def _legacy_artifacts(root: Path, refs: list[str]) -> dict:
    """Include complete referenced text from exports predating the versioned file index."""
    texts = {}
    for ref in dict.fromkeys(r for r in refs if isinstance(r, str) and r.startswith("frozen_artifacts/")):
        path = _file(root, ref)
        if path is None:
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue
        if "\x00" not in text:
            texts[ref] = text
    return texts


def audit_roles(root: Path) -> dict:
    """Verify the frozen role text before exposing it in an audit or a prompt preview."""
    roles = _json(root, "roles.json")
    manifest = root / "task_public.json"
    if manifest.exists() or manifest.is_symlink():
        meta = _json(root, manifest.name)
        if "roles_sha256" in meta and digest(roles) != meta["roles_sha256"]:
            raise ValueError("Public roles do not match the recorded fingerprint.")
    return public_roles(roles)


def audit_schemas(root: Path, legacy=None) -> dict | None:
    """Read the frozen definitions only. A damaged new bundle cannot fall back to old tools."""
    if root.is_symlink():
        raise ValueError("Audit directory cannot be a symlink")
    task = root / "task_public.json"
    meta = _json(root, task.name) if task.exists() or task.is_symlink() else {}
    path = root / "tools.json"
    if "tools_sha256" in meta or path.exists() or path.is_symlink():
        schemas = _json(root, path.name)
        validate_schemas(schemas)
        check_schema_fields(schemas)
        if digest(schemas) != meta.get("tools_sha256"):
            raise ValueError("Public tools do not match the recorded fingerprint.")
        return schemas
    if legacy is not None:
        validate_schemas(legacy)
        check_schema_fields(legacy)
    return legacy


def _interaction(step: dict) -> dict:
    """Keep the actual sent and received messages, without inferring a missing delivery."""
    visible = step.get("visible_inputs", {})
    output = step.get("output", {})
    if output.get("action_type") not in TERMINAL:
        output = {}
    return {
        **{k: step[k] for k in ("step_id", "assignment_id", "turn_id", "agent") if k in step},
        "visible_inputs": {k: visible[k] for k in ("dispatch_from_step", "probe_brief", "dev_brief",
                                                   "dispatch_result") if k in visible},
        "output": {k: output[k] for k in ("action_type", "action_payload", "report_source") if k in output},
    }


def _packet(root: Path, steps: list[dict], legacy=None, *, profile: str = "full", unit=None,
            window: bool = False) -> dict:
    """Project all permitted fields without clipping, up to the supplied decision boundary."""
    if profile not in PROFILES:
        raise ValueError(f"Unknown audit profile {profile!r}")
    if unit is None:
        unit = step_unit(_json(root, "trajectory.json"))
    steps = public_steps(steps)
    specs = ["spec/task_spec.txt"]
    for step in steps:
        specs.extend(step.get("visible_inputs", {}).get("spec_files", []))
    # Preserve original line endings in the frozen documents.
    packet = {"step_unit": unit, "spec": {}}
    for ref in dict.fromkeys(specs):
        if isinstance(ref, str) and ref.startswith("spec/"):
            path = _file(root, ref)
            if path is not None:
                packet["spec"][ref] = path.read_bytes().decode("utf-8")
    if profile == "interaction":
        packet["steps"] = [_interaction(step) for step in steps]
        return packet
    schemas = audit_schemas(root, legacy)
    contracts = audit_roles(root)
    artifacts = []
    events = []
    for step in steps:
        visible = dict(step.get("visible_inputs", {}))
        menus = visible.pop("tools_by_turn", None)
        output = step.get("output", {})
        for call in output.get("internal_tool_calls", []):
            artifacts.extend(call.get(k) for k in ("artifact_ref", "result_ref", "run_summary_ref"))
        if not window:
            for key in ("tool_result_refs", "run_summary_refs"):
                artifacts.extend(visible.get(key, []))
        artifacts.extend(step.get("artifacts_written", []))
        event = dict(step, visible_inputs=visible, output=output)
        if menus is not None:
            if schemas is None:
                raise ValueError("Missing definitions for recorded tool menus.")
            allowed = {item["function"]["name"] for item in schemas[step["agent"]]}
            if not isinstance(menus, list) or not all(
                    isinstance(menu, list) and menu and all(isinstance(n, str) and n in allowed for n in menu)
                    for menu in menus):
                raise ValueError("Recorded tool menu does not match the acting role.")
            event["tools_by_turn"] = menus
        events.append(event)
    packet.update(roles=contracts, tool_schemas=schemas, steps=events)
    through_step = steps[-1]["step_id"] if steps else 0
    if profile == "full":
        state = _file(root, "workspace_state.json")
        packet["workspace_state"] = None
        if state:
            observations = json.loads(state.read_text(encoding="utf-8"))
            packet["workspace_state"] = [
                row for row in public_workspace(observations) if row["after_step"] <= through_step
            ]
    tool_path = root / "tool_events.json"
    if tool_path.exists() or tool_path.is_symlink():
        if _file(root, tool_path.name) is None:
            raise ValueError("Unsafe tool evidence file")
        from epistemic_mas.tool_log import audit_tool_events
        evidence = audit_tool_events(root, include_environment=profile == "full", through_step=through_step)
        if evidence is not None:
            if step_unit(evidence) != unit:
                raise ValueError("Tool events and trajectory use different step_unit values.")
            packet["tool_events"] = evidence
    if "tool_events" not in packet:
        # Legacy exports have no authenticated event-to-file index.
        if _file(root, "task_public.json") and "tool_events_sha256" in _json(root, "task_public.json"):
            raise ValueError("Missing recorded tool events.")
        packet["frozen_artifacts"] = _legacy_artifacts(root, artifacts)
    if window:
        _restrict_window(packet)
    return packet


def _restrict_window(packet: dict) -> None:
    """Restrict a fresh cutoff projection and its read allowlists to the retained steps."""
    # audit_tool_events already suppressed deliveries and returns after the right edge.
    ids = {step["step_id"] for step in packet["steps"]}
    ledger = packet.get("tool_events", {})
    if "events" in ledger:
        ledger["events"] = [e for e in ledger["events"] if e["step_id"] in ids]
    for owner, key in ((packet, "workspace_state"), (ledger, "after_steps")):
        if owner.get(key):
            owner[key] = [s for s in owner[key] if s["after_step"] in ids]
    if "workspaces" in ledger:
        refs = {ledger["initial_workspace_ref"]}
        refs.update(e["environment_snapshot"]["workspace_ref"] for e in ledger["events"])
        refs.update(row["workspace_ref"] for row in ledger.get("after_steps", ()))
        refs.update(row.get("workspace_ref") for row in packet.get("workspace_state") or ())
        ledger["workspaces"] = {k: v for k, v in ledger["workspaces"].items() if k in refs}


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate keys")
    return obj


def _read_key(call: FunctionCall) -> tuple[str, str]:
    """Ignore call IDs and JSON serialization, never version, page or explicit defaults."""
    try:
        args = json.loads(call.raw_arguments, object_pairs_hook=_unique_object)
        key = json.dumps(args, sort_keys=True, allow_nan=False, separators=(",", ":"))
    except (ValueError, RecursionError):
        key = call.raw_arguments
    return call.name, key


def _visible_results(packet: dict):
    """Only a published analyst observation can authorize its original result file."""
    steps = {s["step_id"]: s for s in packet.get("steps", ()) if s.get("agent") == "analyst"}
    for event in packet.get("tool_events", {}).get("events", ()):
        idx = event.get("call_index")
        if (event.get("agent") != "analyst" or type(idx) is not int or idx < 0
                or not isinstance(event.get("tool_call_id"), str)
                or event.get("execution_status") not in ("success", "error")):
            continue
        # The file name retains the assignment number after projection to decision steps.
        sid = event["step_id"]
        assignment = event.get("assignment_id", sid)
        ref = f"frozen_artifacts/tool_res_s{assignment}_{idx}.json"
        step = steps.get(sid)
        if (not step or step.get("assignment_id", sid) != assignment
                or "event_ids" in step and event["event_id"] not in step["event_ids"]
                or ref not in step.get("artifacts_written", ())):
            continue
        for call in step.get("output", {}).get("internal_tool_calls", ()):
            if (call.get("result_ref") == ref and call.get("call_index") == idx
                    and call.get("tool") == event["tool_name"]
                    and call.get("tool_call_id") == event.get("tool_call_id")
                    and call.get("args") == event.get("tool_args")):
                yield ref, event
                break


def _preview_reference(root: Path, arguments: dict, packet: dict) -> dict:
    """Authenticate references already expanded in this prefix before previewing their bytes."""
    from epistemic_mas.export import _source
    from .audit_reads import WINDOW_PROPERTIES
    from .materials import preview_file

    if root.is_symlink():
        raise ReadError("unavailable")
    options = {k: v for k, v in arguments.items() if k in WINDOW_PROPERTIES}
    if "asset" in arguments:
        ref = arguments["asset"]
        text = packet.get("spec", {}).get(ref)
        if not ref.startswith("spec/") or not isinstance(text, str):
            raise ReadError("unknown_asset")
        path = _source(root.resolve(strict=True), ref, "spec")
        raw = path.read_bytes()
        if raw != text.encode("utf-8"):
            raise ReadError("unavailable")
        options["source"] = "spec"
    else:
        ref = arguments["path"]
        event = next((e for path, e in _visible_results(packet) if path == ref), None)
        if event is None:
            raise ReadError("unknown_artifact")
        path = _source(root.resolve(strict=True), ref, "frozen_artifacts")
        raw = path.read_bytes()
        expected = dict(tool=event["tool_name"], tool_call_id=event["tool_call_id"],
                        args=event["tool_args"], result=event["tool_return"])
        try:
            # Key order in args can differ in the projected event. Reject hidden fields,
            # duplicate names and type substitutions such as true in place of 1.
            if digest(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)) != digest(expected):
                raise ReadError("unavailable")
        except (ValueError, RecursionError):
            raise ReadError("unavailable") from None
        options.update(source="tool_result", event_id=event["event_id"])
    item = {"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)}
    result = preview_file(path, {"asset": ref, **options}, item)
    if "path" in arguments:
        result["path"] = result.pop("asset")
    return result


@dataclass
class _ReadAccess:
    """A stage may only draw from the allowance left for its prediction."""

    root: Path
    tools: list[dict]
    ledger: dict
    observations: list[dict] = field(default_factory=list)
    limit: int = MAX_READ_CALLS
    packet: dict = field(default_factory=dict, kw_only=True, repr=False)
    _counts: dict[tuple[str, str], int] = field(default_factory=dict, init=False)

    @property
    def remaining(self) -> int:
        return max(0, self.limit - len(self.observations))

    def execute(self, call: FunctionCall) -> dict:
        key = _read_key(call)
        prior = self._counts.get(key, 0)
        if not self.remaining:
            return call.reply({"ok": False, "error": "Read budget exhausted.",
                               "audit_metadata": {"remaining_reads": 0, "identical_call_count": prior}})
        try:
            result = self._read(call)
        except ReadError as exc:
            result = exc.result()
        except (ValueError, OSError):
            # Never pass internal exception text or host paths into the next prompt.
            result = ReadError("unavailable").result()
        self._counts[key] = prior + 1
        result = {**result, "audit_metadata": {"remaining_reads": self.remaining - 1,
                                                "identical_call_count": prior + 1}}
        self.observations.append({"call": call.assistant_call(), "result": result})
        return call.reply(result)

    def _read(self, call: FunctionCall) -> dict:
        schema = next((t["function"] for t in self.tools if t["function"]["name"] == call.name), None)
        if schema is None:
            raise ReadError("unavailable")
        arguments = parse_arguments(call.raw_arguments, schema["parameters"])
        if call.name == "read_material":
            from .materials import read_material
            assets = self.ledger.get("workspaces", {}).get(arguments["workspace_ref"])
            if assets is None:
                raise ReadError("unknown_workspace")
            if not any(item["name"] == arguments["asset"] for item in assets):
                return _preview_reference(self.root, arguments, self.packet)
            return read_material(self.root, arguments)
        if call.name == "read_artifact":
            from .artifacts import read_artifact
            if not any(item["path"] == arguments["path"] for event in self.ledger.get("events", ())
                       for item in event.get("artifacts", ())):
                return _preview_reference(self.root, arguments, self.packet)
            return read_artifact(self.root, arguments)
        raise ReadError("unavailable")


def _ask(client: Any, instruction: str, packet: dict, access: _ReadAccess, *, decode=None, hint="",
         final=False, profile="full"):
    trace = packet.get("public_trace", packet)
    shared = shared_audit_text()
    reads = bool(access.tools and access.remaining)
    sections = [audit_definition(reads=reads), shared["failure_notice"], shared["evidence_rule"],
                shared["impact_rule"], shared["safety_rule"]]
    if guide := trace_guide(profile=profile, trace=trace, version=LEGACY_TRACE_GUIDE_VERSION):
        sections.append(guide)
    if reads:
        sections.extend([_READS, shared["budget"].format(count=access.remaining)])
    if instruction:
        sections.append(instruction)
    sections.append(output_reminder(reads=reads))
    if final:
        sections.append(_FORMAT)
    return _complete(client, "\n\n".join(sections), packet, access,
                     decode=decode, hint=hint, max_tokens=OUTPUT_TOKENS)


def _complete(client: Any, system: str, packet: dict, access: _ReadAccess, *, decode, hint, max_tokens,
              method: str | None = None, recovery_tokens: int = RETRY_OUTPUT_TOKENS):
    """Use a fresh context per stage and recover a cut-off decision in place."""
    # Keep the long evidence prefix stable across reads so the provider can reuse it.
    history = [{"role": "system", "content": system},
               {"role": "user", "content": json.dumps(packet, ensure_ascii=False, separators=(",", ":"))}]
    oneapi = getattr(client, "provider", None) == "oneapi"
    allow_preface = method in TERMINAL_REPORT_METHODS
    choosing_half = method in BINARY_SEARCH_METHODS and "search" in packet
    retries = 0
    while True:
        tools = access.tools if access.remaining and not retries else []
        # A prose preface and a forced JSON-only wire format are incompatible.
        # Corrections still ask for a bare object without granting new reads.
        strict_json = oneapi and (not allow_preface or retries > 0)
        options = {"response_format": {"type": "json_object"}} if strict_json else {}
        for attempt in range(MAX_LENGTH_RETRIES + 1):
            messages = list(history)
            if attempt:
                # A partial response is neither an action nor history. Keep the
                # correction local to this retry and preserve the current read menu.
                correction = length_retry_prompt(tools_available=bool(tools))
                if choosing_half and not tools:
                    correction = "Your previous response reached the output limit. " + hint
                messages.append({"role": "user", "content": correction})
            try:
                answer = client.complete(messages=messages, tools=tools, temperature=0.0,
                                         max_tokens=recovery_tokens if attempt else max_tokens, **options)
                break
            except LLMTruncatedResponse:
                if attempt == MAX_LENGTH_RETRIES:
                    raise LLMTruncatedResponse("Audit response still truncated after length correction.") from None
        text = answer.get("content")
        calls = FunctionCall.from_message(answer)
        if not calls:
            if allow_preface:
                # A saved response without an extractable report replays as null.
                text = (terminal_report(text, binary=method in BINARY_SEARCH_METHODS,
                                        stepwise=method in TWO_STAGE_STEP_METHODS) if isinstance(text, str) else None)
            elif not isinstance(text, str) or not text.strip():
                raise ValueError("Empty auditor response")
            try:
                if text is None:
                    raise ValueError("Expected a single complete JSON object at the end")
                return text.strip() if decode is None else decode(text.strip())
            except ValueError as exc:
                if not oneapi:
                    raise
                if retries >= MAX_FORMAT_RETRIES:
                    if text is None:
                        raise
                    return decode(recover_report(text))
                # Preserve coordinates on rejected reports without replaying
                # discarded prose or granting more lookups on format retries.
                retries += 1
                history.append({"role": "assistant", "content": text or ""})
                # A split has no origin, evidence or explanation fields to correct.
                history.append({"role": "user", "content": hint if choosing_half else retry_prompt(exc, hint)})
                continue
        if not tools:
            raise ValueError("Auditor requested an unavailable tool")
        # Keep visible text once per turn, even with multiple calls. Only
        # replay public message fields in this conversation.
        assistant = {"role": "assistant", "content": text if isinstance(text, str) else None,
                     "tool_calls": [call.assistant_call() for call in calls]}
        history.append(assistant)
        history.extend(access.execute(call) for call in calls)
        if not access.remaining:
            reminder = ("End your reply with one complete JSON object." if allow_preface
                        else "Return only one JSON object. No prose or code fences.")
            history.append({"role": "user", "content": "Read budget exhausted. Complete this stage now. " + reminder})


def _decode(text: str | dict, events: dict, *, ledger: dict | None = None) -> dict:
    """Six-section audits supply their visible ledger, even when it is empty."""
    result = response_object(text)
    if "origin" not in result:
        raise ValueError("Auditor response must contain origin")
    origin = result["origin"]
    explanation = verdict_explanation(result.get("explanation"), attributed=origin is not None)
    evidence = result.get("evidence")
    if not isinstance(evidence, list) or not all(isinstance(e, str) and e.strip() for e in evidence):
        raise ValueError("Invalid auditor evidence")
    if origin is not None:
        if not isinstance(origin, dict) or not evidence:
            raise ValueError("An attribution requires an origin and evidence")
        origin = dict(origin, layer=canonical_layer(origin.get("layer")))
        if ledger is not None:
            audit_event_position(origin, events, ledger)
            coordinate = "event_id"
        else:
            event_position(origin, events)
            if origin["step"] == 0:
                raise ValueError("An initial data flaw is outside the attribution criterion")
            coordinate = "call_index"
        origin = {key: origin[key] for key in ("layer", "component", "step", coordinate)}
    elif evidence:
        raise ValueError("An abstention requires empty evidence")
    return {"origin": origin, "evidence": evidence, "explanation": explanation}


def _access(root: Path, profile: str, ledger: dict, limit: int, *, packet: dict | None = None) -> _ReadAccess:
    """Derive both the menu and the path/version allowlist from this stage's prefix."""
    if packet is not None and packet.get("tool_events", {}) != ledger:
        raise ValueError("Audit packet and read index have different visibility boundaries.")
    tools = []
    if limit and profile == "full" and any(ledger.get("workspaces", {}).values()):
        from .materials import material_tools
        tools.extend(material_tools(root))
    if limit and profile in ("trace", "full"):
        from .artifacts import artifact_tools
        # An analyst result can precede the first script or build artifact.
        if any(e.get("artifacts") for e in ledger.get("events", [])):
            tools.extend(artifact_tools(root))
        elif any(_visible_results(packet or {})):
            tools.extend(artifact_tools(root, has_visible_results=True))
    return _ReadAccess(root, tools, ledger, limit=limit, packet=packet or {})


def _ask_sections(client, stage, evidence, access, *, profile, unit, decode, search_method=None, concise=False):
    """Send one rendered system message with the read menu for this context."""
    options = dict(profile=profile, unit=unit, trace=evidence.get("public_trace", evidence),
                   remaining_reads=access.remaining,
                   tool_names=tuple(t["function"]["name"] for t in access.tools))
    local = stage in ("local", "step_local")
    if stage == ALL_AT_ONCE:
        method, system = ALL_AT_ONCE, all_at_once_prompt(**options, concise=concise)
    elif stage in ("step_local", "step_critical"):
        from .audit_variants import stepwise_prompt
        method, system = TWO_STAGE_STEP, stepwise_prompt(stage, **options, concise=concise)
    elif search_method is not None:
        method, system = search_method, binary_search_prompt(stage, method=search_method, **options)
    else:
        method, system = TWO_STAGE, two_stage_prompt(stage, **options, concise=concise)
    if stage == "split":
        hint = 'Submit only {"half":"left"} or {"half":"right"} for this range.'
    elif stage == "step_critical":
        hint = ("Use only critical (a JSON boolean), evidence (a nonempty array of facts), and explanation. "
                "Do not select or change a position.")
    elif stage == "step_local":
        hint = reply_hint("local") + f" The only permitted step is {evidence['current_step']}."
    else:
        hint = reply_hint(stage)
        if stage != "local":
            hint += " Include event_id in origin."
        if stage == "final":
            hint += f" The only permitted step is {evidence['selected_step']}."
    return _complete(client, system, evidence, access, decode=decode, hint=hint,
                     method=method,
                     max_tokens=LOCAL_OUTPUT_TOKENS if local else OUTPUT_TOKENS,
                     recovery_tokens=LOCAL_RETRY_OUTPUT_TOKENS if local else RETRY_OUTPUT_TOKENS)


def _two_stage(root, client, packet, events, profile, remaining, *, concise=False):
    """One local pass followed by a fresh, candidate-constrained causal review."""
    ledger = packet.get("tool_events", {})

    def ask(stage, evidence, access, decode):
        return _ask_sections(client, stage, evidence, access, profile=profile,
                             unit=packet["step_unit"], decode=decode, concise=concise)

    first = _access(root, profile, ledger, min(LOCAL_READS, remaining), packet=packet)
    local = ask("local", packet, first, lambda text: local_error_report(text, events, ledger))
    used = len(first.observations)
    reports = [{**local, "read_calls": used}]
    if not local["candidates"]:
        return dict(origin=None, evidence=[], explanation="初审未报告局部错误，没有可供终裁的候选。",
                    abstention_reason="no_local_candidates", stage_reports=reports,
                    final_read_calls=0, read_calls=used)

    def parse(text):
        verdict = _decode(text, events, ledger=ledger)
        check_candidate_origin(verdict["origin"], local["candidates"], policy=TWO_STAGE_POLICY)
        return verdict

    # The two stages have separate caps. Unused profiling reads do not carry over.
    final_access = _access(root, profile, ledger, min(JUDGE_READS, remaining - used), packet=packet)
    request = {"public_trace": packet, "local_error_report": wire_report(local)}
    verdict = ask("judge", request, final_access, parse)
    final_reads = len(final_access.observations)
    return dict(verdict, stage_reports=reports, final_read_calls=final_reads, read_calls=used + final_reads)


def _binary_search(root, client, method, steps, packet, events, profile, remaining, legacy):
    """Use the same evidence policy for each split and the single-step attribution."""
    unit = packet["step_unit"]
    by_id = {s["step_id"]: s for s in steps}
    ids = list(by_id)
    if ids != sorted(ids):
        raise ValueError("Binary search requires increasing global step IDs")
    reports = []
    initial_budget = remaining

    def evidence_for(current):
        if method == BINARY_SEARCH_FULL_CONTEXT or len(current) == len(by_id):
            return packet
        # Rebuild at the right boundary to hide delayed replies, then remove
        # earlier events and their file permissions. Task documents stay global.
        view = _packet(root, [by_id[sid] for sid in current], legacy,
                       profile=profile, unit=unit, window=True)
        view["spec"] = packet["spec"]
        return view

    while len(ids) > 1:
        halves = binary_halves(ids)
        bounds = binary_ranges(halves)
        view = evidence_for(ids)
        access = _access(root, profile, view.get("tool_events", {}), remaining, packet=view)
        choice = _ask_sections(client, "split", {"public_trace": view, "search": bounds}, access,
                               profile=profile, unit=unit, decode=binary_choice, search_method=method)
        reports.append({**bounds, **choice, "read_calls": len(access.observations)})
        remaining = access.remaining
        ids = halves[choice["half"]]

    selected = ids[0]
    view = evidence_for(ids)
    ledger = view.get("tool_events", {})

    def parse(text):
        verdict = _decode(text, events, ledger=ledger)
        if verdict["origin"] is not None and verdict["origin"]["step"] != selected:
            raise ValueError(f"The final attribution must use selected_step {selected}")
        return verdict

    final = _access(root, profile, ledger, remaining, packet=view)
    verdict = _ask_sections(client, "final", {"public_trace": view, "selected_step": selected},
                            final, profile=profile, unit=unit, decode=parse, search_method=method)
    return dict(verdict, selected_step=selected, search_step_ids=list(by_id), stage_reports=reports,
                final_read_calls=len(final.observations), read_calls=initial_budget - final.remaining)


def _run_stages(root, client, method, steps, packet, events, *, profile, legacy, unit, concise=False):
    """Run independent contexts with one shared allowance. Only validated reports carry over."""
    reports = []
    remaining = MAX_READ_CALLS if profile != "interaction" else 0
    if method in BINARY_SEARCH_METHODS:
        return _binary_search(root, client, method, steps, packet, events, profile, remaining, legacy)
    if method in TWO_STAGE_STEP_METHODS:
        from .stepwise import run_stepwise
        return run_stepwise(root, client, method, steps, packet, events, profile=profile, legacy=legacy,
                            unit=unit, concise=concise)
    if method == TWO_STAGE:
        return _two_stage(root, client, packet, events, profile, remaining, concise=concise)
    if method == ALL_AT_ONCE:
        ledger = packet.get("tool_events", {})
        access = _access(root, profile, ledger, remaining, packet=packet)
        verdict = _ask_sections(client, ALL_AT_ONCE, packet, access, profile=profile, unit=unit, concise=concise,
                                decode=lambda text: _decode(text, events, ledger=ledger))
        reads = len(access.observations)
        return dict(verdict, stage_reports=[], final_read_calls=reads, read_calls=reads)
    restrictions = ""
    if profile == "interaction":
        restrictions = (" Only task documents and inter-role messages are available. Do not assume unseen "
                        "duties, tool calls, files or agent knowledge. Leave call_index null.")
    elif profile == "trace":
        restrictions = " No independent input snapshots are supplied. Do not infer hidden input changes."

    def ask(stage, evidence, *, include_reports, cap=None, final=False, step=None):
        nonlocal remaining
        limit = min(remaining, cap) if cap is not None else remaining
        access = _access(root, profile, evidence.get("tool_events", {}), limit, packet=evidence)
        prompt = stage_instruction(stage) + restrictions
        request = evidence
        if include_reports and reports:
            request = {"public_trace": request, "stage_reports": [wire_report(r) for r in reports]}
        def parse(text):
            if final:
                return _decode(text, events)
            if step is None:
                return stage_report(text, events, layer=stage.removeprefix("layer_"))
            report = stage_report(text, seen, step=step, allow_early_stop=stage == EARLY_STOP)
            if "early_verdict" in report:
                report["early_verdict"] = _decode(report["early_verdict"], seen)
            return report
        result = _ask(client, prompt, request, access, decode=parse, hint=reply_hint(stage, step),
                      final=final, profile=profile)
        used = len(access.observations)
        remaining -= used
        return result, used

    def finish(result, final_reads, *, stop_step=None):
        if method in STEP_METHODS:
            result.update(stopped_early=stop_step is not None, stop_step=stop_step, reviewed_steps=len(reports))
        return dict(result, stage_reports=reports, final_read_calls=final_reads,
                    read_calls=final_reads + sum(report["read_calls"] for report in reports))

    if method in STEP_METHODS:
        # Project again at every cutoff. Slicing a final ledger would expose
        # dispatch returns and material versions that only appear later.
        seen = {}
        for n, decision in enumerate(steps, 1):
            sid = decision["step_id"]
            seen[sid] = events[sid]
            prefix = packet if n == len(steps) else _packet(
                root, steps[:n], legacy, profile=profile, unit=unit)
            # On reaching the last decision both methods use the same closing review.
            can_stop = method == EARLY_STOP and n < len(steps)
            report, reads = ask(EARLY_STOP if can_stop else "step_by_step", prefix, include_reports=True, step=sid)
            verdict = report.pop("early_verdict", None)
            reports.append({**report, "read_calls": reads})
            if verdict is not None:
                # The stopping decision already paid for its reads. Validate its
                # attribution against visible coordinates, without asking a judge.
                return finish(verdict, 0, stop_step=sid)
    elif method == "layer_wise":
        # Each specialist sees the same execution evidence in a new context.
        # Earlier reports, file previews and unused allowances stay private.
        for layer in LAYERS:
            report, reads = ask(f"layer_{layer}", packet, include_reports=False, cap=SPECIALIST_READS)
            reports.append({**report, "read_calls": reads})
    else:
        raise ValueError("Unsupported audit protocol")

    result, reads = ask("judge", packet, include_reports=True, final=True)
    return finish(result, reads)


def predict(audit_dir: Path, method: str, client=None, *, legacy=None, profile: str = "full",
            concise: bool = False) -> dict:
    """Predict one origin or abstain. Invalid inputs and model failures raise, never score as abstentions."""
    if method not in METHODS:
        raise ValueError(f"Unknown audit method {method!r}")
    if concise and method not in CONCISE_METHODS:
        raise ValueError(f"--concise-prompt does not support {method!r}. Choose from {', '.join(CONCISE_METHODS)}")
    if profile not in PROFILES:
        raise ValueError(f"Unknown audit profile {profile!r}")
    root = Path(audit_dir)
    if root.is_symlink():
        raise ValueError("Audit directory cannot be a symlink")
    trajectory = _json(root, "trajectory.json")
    unit = step_unit(trajectory)
    metadata = {"step_unit": unit, "criterion": CRITERION}
    if concise:
        metadata["prompt_style"] = "concise"
    if method == "last_agent":
        metadata["baseline"] = method
    steps = trajectory.get("steps")
    if steps == []:
        if method in AUDIT_METHODS:
            metadata.update(read_calls=0, final_read_calls=0, stage_reports=[])
        if method in BINARY_SEARCH_METHODS:
            metadata.update(selected_step=None, search_step_ids=[])
        if method in STEP_METHODS or method in TWO_STAGE_STEP_METHODS:
            metadata.update(stopped_early=False, stop_step=None, reviewed_steps=0)
        if method in TWO_STAGE_STEP_METHODS:
            metadata.update(critical_reports=[], abstention_reason="no_steps")
        return {**metadata, "origin": None, "evidence": [], "explanation": "没有可供审计的执行步骤。"}
    # An interaction-only auditor cannot cite a hidden internal tool invocation.
    visible = [_interaction(step) for step in public_steps(steps)] if profile == "interaction" else steps
    if method == "last_agent":
        event_index(visible, unit=unit)
        last = steps[-1]
        calls = last.get("output", {}).get("internal_tool_calls") if unit == STEP_UNIT else None
        index = calls[-1]["call_index"] if calls and profile != "interaction" else None
        return {
            **metadata,
            "origin": {"layer": "agent", "component": last["agent"], "step": last["step_id"], "call_index": index},
            "evidence": [f"step {last['step_id']} · {last['agent']}"],
            "explanation": "位置基线，固定选择最后一个全局步骤的执行者，包含提交动作。未检验反事实条件。",
        }
    if client is None:
        raise ValueError(f"{method} requires a configured LLM client")
    packet = _packet(root, steps, legacy, profile=profile, unit=unit)
    events = event_index(visible, unit=unit, ledger=packet.get("tool_events"))
    ledger = packet.get("tool_events", {})
    if method in AUDIT_METHODS:
        result = _run_stages(root, client, method, steps, packet, events,
                             profile=profile, legacy=legacy, unit=unit, concise=concise)
    else:
        access = _access(root, profile, ledger, MAX_READ_CALLS, packet=packet)
        result = _legacy_prediction(client, method, profile, packet, events, access)
        result["read_calls"] = len(access.observations)
    _validate_environment(root, profile, ledger, result)
    return {**metadata, **result}


def _validate_environment(root, profile, ledger, result):
    origin = result["origin"]
    if profile == "full" and origin and origin["layer"] == "environment" and ledger.get("workspaces"):
        # Validate against the authenticated ledger through the selected decision only.
        from epistemic_mas.tool_log import audit_tool_events
        public = audit_tool_events(root, through_step=origin["step"])
        boundary = environment_boundary(public, origin["component"], origin["step"]) if public else None
        if boundary is None:
            raise ValueError("No observed change to the named asset by the predicted step")
        result["changed_at_step"] = boundary


def _legacy_prediction(client, method, profile, packet, events, access):
    if method == "contract":
        review = _REVIEW
        if profile == "interaction":
            review = ("Review only the supplied specification, dispatches, reports and submission. Compare "
                      "sent and received messages. Note missing evidence. You cannot observe private role "
                      "instructions, internal calls or files. Do not select a final origin yet.")
        notes = _ask(client, review, packet, access, profile=profile)
        packet = {"public_trace": packet, "preliminary_notes": notes}
        if access.observations:
            packet["read_observations"] = list(access.observations)
        resolve = _RESOLVE
        if profile == "interaction":
            resolve = ("Check the preliminary notes against the recorded messages. Do not infer unseen "
                       "instructions, internal calls or files. Do not treat preliminary notes as evidence.")
        instruction = resolve
    else:
        instruction = "Directly evaluate the supplied evidence."
    if profile == "interaction":
        instruction += "\nOnly inter-role messages and task documents are available. Leave call_index null."
    return _decode(_ask(client, instruction, packet, access, final=True, profile=profile), events)

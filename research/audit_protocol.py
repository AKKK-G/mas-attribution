"""Shared settings, prompts and intermediate reports for the blind auditors."""
from __future__ import annotations

import json
import re
from pathlib import Path

from epistemic_mas.decision_steps import STEP_UNIT
from .critical import CRITERION
from .events import ENVIRONMENT_INDEX_ERROR, audit_event_position, event_position


ALL_AT_ONCE = "all_at_once"
EARLY_STOP = "step_by_step_early_stop"
STEP_METHODS = ("step_by_step", EARLY_STOP)
TWO_STAGE = "two_stage"
TWO_STAGE_STEP = "two_stage_step_by_step"
TWO_STAGE_STEP_EARLY = "two_stage_step_by_step_early_stop"
TWO_STAGE_STEP_METHODS = (TWO_STAGE_STEP, TWO_STAGE_STEP_EARLY)
TWO_STAGE_STEP_POLICY = "prefix_then_target_v2"
LEGACY_TWO_STAGE_STEP_POLICY = "prefix_then_candidate_v1"
CONCISE_METHODS = (ALL_AT_ONCE, TWO_STAGE, *TWO_STAGE_STEP_METHODS)
BINARY_SEARCH = "binary_search"
BINARY_SEARCH_FULL_CONTEXT = "binary_search_full_context"
BINARY_SEARCH_POLICIES = {BINARY_SEARCH: "window_v1", BINARY_SEARCH_FULL_CONTEXT: "full_context_v1"}
BINARY_SEARCH_METHODS = tuple(BINARY_SEARCH_POLICIES)
GROUPED_TWO_STAGE_POLICY = "grouped_occurrences_v3"
TWO_STAGE_POLICY = "flat_events_v6"
SIX_SECTION_LAYOUT = "six_sections_v1"
SIX_SECTION_PROMPT_VERSION = "v16"
SIX_SECTION_VERSIONS = ("v13", "v14", "v15", "v16")
SIX_SECTION_BASELINE = f"all_at_once_{SIX_SECTION_PROMPT_VERSION}_r3"
TWO_STAGE_BASELINE = f"two_stage_{SIX_SECTION_PROMPT_VERSION}_r3"
# Select the temporary higher allowance only for the two stepwise V16 methods.
# Switch to the unsuffixed R3 snapshot to restore 60 reads per pass.
TWO_STAGE_STEP_BASELINE = "two_stage_step_by_step_v16_r3_120x2"
STEPWISE_BASELINES = {
    LEGACY_TWO_STAGE_STEP_POLICY: {"two_stage_step_by_step_v16": (60, 60)},
    TWO_STAGE_STEP_POLICY: {
        "two_stage_step_by_step_v16_r2": (60, 60),
        "two_stage_step_by_step_v16_r2_120x2": (120, 120),
        "two_stage_step_by_step_v16_r3": (60, 60),
        "two_stage_step_by_step_v16_r3_120x2": (120, 120),
    },
}
STEP_LOCAL_READS, STEP_JUDGE_READS = STEPWISE_BASELINES[TWO_STAGE_STEP_POLICY][TWO_STAGE_STEP_BASELINE]
STEP_MAX_READ_CALLS = STEP_LOCAL_READS + STEP_JUDGE_READS
BINARY_SEARCH_BASELINES = {name: f"{name}_{SIX_SECTION_PROMPT_VERSION}" for name in BINARY_SEARCH_METHODS}
TWO_STAGE_PROMPT_VERSION = SIX_SECTION_PROMPT_VERSION
TWO_STAGE_PROMPT_LAYOUT = SIX_SECTION_LAYOUT
TERMINAL_REPORT_METHODS = (*CONCISE_METHODS, *BINARY_SEARCH_METHODS)
TERMINAL_REPORT_POLICY = "terminal_json_v2"
AUDIT_METHODS = (ALL_AT_ONCE, *STEP_METHODS, "layer_wise", TWO_STAGE, *TWO_STAGE_STEP_METHODS,
                 *BINARY_SEARCH_METHODS)
LAYERS = ("agent", "harness", "environment")
MAX_READ_CALLS = 120
MAX_FORMAT_RETRIES = 2
OUTPUT_TOKENS = 4096
RETRY_OUTPUT_TOKENS = OUTPUT_TOKENS
LOCAL_RETRY_OUTPUT_TOKENS = 8192
MAX_LENGTH_RETRIES = 1
TRACE_ENCODING = "inline"
LEGACY_TRACE_GUIDE_VERSION = "trace_fields_v2"
TRACE_GUIDE_VERSION = "trace_fields_v3"
OUTPUT_LIMIT_POLICY = "bounded_length_recovery_v1"
AUDIT_PROMPT_VERSION = "v9"
AUDIT_PROMPT_LAYOUT = "concise_v1"
AUDIT_READ_POLICY = "versioned_previews_v6"
AUDIT_TOOL_HISTORY_POLICY = "verbatim_content_v1"
AUDIT_VERDICT_POLICY = "optional_attribution_explanation_v1"
DEFINITION_VERSION = AUDIT_PROMPT_VERSION
SPECIALIST_READS = MAX_READ_CALLS // (len(LAYERS) + 1)
LOCAL_READS = MAX_READ_CALLS // 2
JUDGE_READS = MAX_READ_CALLS - LOCAL_READS
LOCAL_OUTPUT_TOKENS = OUTPUT_TOKENS
_PROMPTS = Path(__file__).resolve().parents[1] / "prompts" / "audit"
_SIX_SECTION_DIR = _PROMPTS / SIX_SECTION_PROMPT_VERSION


def audit_definition(lang: str = "en", *, reads: bool = True, version: str = DEFINITION_VERSION) -> str:
    """Load the definition shared by the auditors of one prompt version."""
    if lang not in ("en", "zh"):
        raise ValueError("Unsupported audit language")
    # V12 changes the output coordinates and keeps the V11 error definitions.
    if version == "v12":
        version = "v11"
    elif version == "v15":
        # V15 changes only the audit duties and reuses the V14 definitions.
        version = "v14"
    if version not in (DEFINITION_VERSION, "v11", *SIX_SECTION_VERSIONS):
        raise ValueError("Unsupported audit definition version")
    text = (_PROMPTS / version / f"definition.{lang}.md").read_text(encoding="utf-8").strip()
    if not reads and version not in SIX_SECTION_VERSIONS:
        # Replace only the closing autonomy note under Audit Capabilities.
        return text.rsplit("\n\n", 1)[0] + "\n\n" + shared_audit_text(lang)["no_reads"]
    return text


def shared_audit_text(lang: str = "en", *, version: str = AUDIT_PROMPT_VERSION) -> dict:
    """The V9 methods keep their original evidence and interaction rules."""
    if lang not in ("en", "zh") or version not in (AUDIT_PROMPT_VERSION, *SIX_SECTION_VERSIONS):
        raise ValueError("Unsupported audit language or prompt version")
    # Keep the V13 trace guide, scopes and common event rules for all six-section versions.
    directory = _PROMPTS / ("v13" if version in SIX_SECTION_VERSIONS else TWO_STAGE)
    shared = json.loads((directory / f"shared.{lang}.json").read_text(encoding="utf-8"))
    if version == "v16":
        shared.update(json.loads((_PROMPTS / version / f"shared.{lang}.json").read_text(encoding="utf-8")))
    return shared


def _position_fields(lang, stage, shared):
    if stage == "judge":
        return shared["judge_position"]
    template = (_SIX_SECTION_DIR / f"position.{lang}.md").read_text(encoding="utf-8").strip()
    # A whole-decision intervention changes the counterfactual, not the request coordinate.
    note = "\n\n  " + shared["model_removal_note"] if stage == ALL_AT_ONCE else ""
    return template.replace("{step_rule}", shared[f"{stage}_step"]).replace("{model_removal_note}", note)


def six_section_output(lang: str = "en", *, judge: bool = False) -> str:
    """Final stages share the same JSON. Only the source of the position differs."""
    shared = shared_audit_text(lang, version=SIX_SECTION_PROMPT_VERSION)
    position = _position_fields(lang, "judge" if judge else ALL_AT_ONCE, shared)
    template = (_SIX_SECTION_DIR / f"final_output.{lang}.md").read_text(encoding="utf-8").strip()
    return template.replace("{position_fields}", position)


def trace_guide(lang: str = "en", *, profile: str = "full", unit: str = STEP_UNIT,
                trace: dict | None = None, version: str = TRACE_GUIDE_VERSION) -> str:
    """Describe only the projected public fields at this cutoff. No trace means a schema preview."""
    if lang not in ("en", "zh") or profile not in ("full", "trace", "interaction"):
        raise ValueError("Unknown trace guide language or profile")
    preview = trace is None
    trace = trace or {}
    steps = trace.get("steps", ())
    if not preview and not steps:
        return ""
    decision = trace.get("step_unit", unit) == STEP_UNIT
    ledger = trace.get("tool_events", {})
    events = ledger.get("events", ())
    step_keys = {key for step in steps for key in step}
    event_keys = {key for event in events for key in event}
    if version == TRACE_GUIDE_VERSION:
        fields = shared_audit_text(lang, version=SIX_SECTION_PROMPT_VERSION)["guide"]
    elif version == LEGACY_TRACE_GUIDE_VERSION:
        fields = json.loads((_PROMPTS / f"trace_fields.{lang}.json").read_text(encoding="utf-8"))
    else:
        raise ValueError("Unknown trace guide version")
    lines = []

    def add(text):
        if text:
            if text.endswith("，"):
                text = text[:-1] + "。"
            lines.append(f"{len(lines) + 1}. " + text.replace("\n", "\n   "))

    def paragraph(**parts):
        add("\n".join(fields[key] for key, present in parts.items() if present))

    if version == TRACE_GUIDE_VERSION:
        # Preserve field visibility for restricted profiles and older evidence.
        gap = " " if lang == "en" else ""
        first = fields["decisions" if decision else "steps"]
        if decision and (preview or {"assignment_id", "turn_id"} <= step_keys):
            first += gap + fields["turns"]
        add(first)
        if profile == "interaction":
            paragraph(messages=preview or {"visible_inputs", "output"} <= step_keys)
        else:
            inputs = fields["inputs"] if preview or "visible_inputs" in step_keys else ""
            menus = fields["menus"] if preview or "tools_by_turn" in step_keys else ""
            output = fields["output"] if preview or "output" in step_keys else ""
            contents = "\n".join(filter(None, (inputs, gap.join(filter(None, (menus, output))))))
            add(contents)
            if preview or "events" in ledger:
                linked = decision and (preview or {"event_id", "step_id"} <= event_keys)
                paragraph(links=linked, events=not linked, batch=decision)
            paragraph(observed=preview or "return_observed_at_step" in event_keys)
            if profile == "full":
                paragraph(workspace=preview or any("workspace_ref" in e.get("environment_snapshot", {}) for e in events),
                          state=preview or trace.get("workspace_state"),
                          versions=preview or "workspaces" in ledger,
                          initial=preview or "initial_workspace_ref" in ledger)
        return fields["title"] + "\n\n" + "\n\n".join(lines)

    paragraph(decisions=decision, steps=not decision,
              turns=decision and (preview or {"assignment_id", "turn_id"} <= step_keys))
    if profile == "interaction":
        paragraph(messages=preview or {"visible_inputs", "output"} <= step_keys)
    else:
        paragraph(inputs=preview or "visible_inputs" in step_keys, output=preview or "output" in step_keys)
        paragraph(schemas=preview or trace.get("tool_schemas"), menus=preview or "tools_by_turn" in step_keys)
        paragraph(events=preview or "events" in ledger,
                  links=preview or ("event_ids" in step_keys and "event_id" in event_keys),
                  arguments=preview or {"tool_args", "tool_return"} <= event_keys,
                  status=preview or "execution_status" in event_keys)
        paragraph(delivery=preview or "delivery" in event_keys,
                  observed=preview or "return_observed_at_step" in event_keys)
        if profile == "full":
            paragraph(initial=preview or "initial_workspace_ref" in ledger,
                      workspace=preview or any("workspace_ref" in e.get("environment_snapshot", {}) for e in events),
                      state=preview or trace.get("workspace_state"),
                      versions=preview or "workspaces" in ledger)
        paragraph(artifacts=preview or any(e.get("artifacts") for e in events))
    return fields["title"] + "\n\n" + "\n\n".join(lines)


def two_stage_prompt(stage: str, lang: str = "en", *, profile: str = "full",
                     tool_names: tuple[str, ...] | None = None, remaining_reads: int | None = None,
                     unit: str = STEP_UNIT, trace: dict | None = None, concise: bool = False) -> str:
    """Render the full system message. Only offline previews infer an initial tool menu."""
    if stage not in ("local", "judge") or lang not in ("en", "zh"):
        raise ValueError("Unknown two-stage prompt or language")
    path = _PROMPTS / TWO_STAGE / f"{stage}.{lang}.md"
    return _six_sections(path, stage, lang, profile, tool_names, remaining_reads, unit, trace, concise=concise)


def all_at_once_prompt(lang: str = "en", *, profile: str = "full",
                       tool_names: tuple[str, ...] | None = None, remaining_reads: int | None = None,
                       unit: str = STEP_UNIT, trace: dict | None = None, concise: bool = False) -> str:
    """Render a single attribution task with the flat error taxonomy."""
    if lang not in ("en", "zh"):
        raise ValueError("Unsupported audit language")
    path = _PROMPTS / ("all_at_once.md" if lang == "en" else "all_at_once.zh.md")
    return _six_sections(path, ALL_AT_ONCE, lang, profile, tool_names, remaining_reads, unit, trace, concise=concise)


def binary_search_prompt(stage: str, lang: str = "en", *, method: str = BINARY_SEARCH, profile: str = "full",
                         tool_names: tuple[str, ...] | None = None, remaining_reads: int | None = None,
                         unit: str = STEP_UNIT, trace: dict | None = None) -> str:
    """Render a choice between two ranges or the final, step-constrained audit."""
    if method not in BINARY_SEARCH_METHODS or stage not in ("split", "final") or lang not in ("en", "zh"):
        raise ValueError("Unknown binary search method, stage or language")
    path = _PROMPTS / BINARY_SEARCH / f"{stage}.{lang}.md"
    return _six_sections(path, stage, lang, profile, tool_names, remaining_reads, unit, trace,
                         search_method=method)


def _six_sections(path: Path, stage: str, lang: str, profile: str, tool_names: tuple[str, ...] | None,
                  remaining_reads: int | None, unit: str, trace: dict | None, *, search_method=None,
                  overrides: dict | None = None, concise: bool = False, stage_limit: int | None = None) -> str:
    """Render the same definitions and rules wherever the stages have the same duties."""
    template = path.read_text(encoding="utf-8").strip()
    shared = shared_audit_text(lang, version=SIX_SECTION_PROMPT_VERSION)
    if profile not in shared["scope"]:
        raise ValueError("Unknown audit profile")
    limit = {"local": LOCAL_READS, "judge": JUDGE_READS}.get(stage, MAX_READ_CALLS)
    if stage_limit is not None:
        limit = stage_limit
    if remaining_reads is not None:
        if type(remaining_reads) is not int or remaining_reads < 0:
            raise ValueError("Invalid audit read allowance")
        limit = min(limit, remaining_reads)
    allowed = {"full": ("read_material", "read_artifact"),
               "trace": ("read_artifact",), "interaction": ()}[profile]
    can_read = limit and any(tool_names is None or name in tool_names for name in allowed)
    guide = trace_guide(lang, profile=profile, unit=unit, trace=trace)
    scope = shared["judge_scope" if stage == "judge" else "scope"][profile]
    full_menu = profile == "full" and (tool_names is None or all(name in tool_names for name in allowed))
    allowance = shared["full_budget" if full_menu else "budget"]
    if search_method is not None:
        search = json.loads((path.parent / f"shared.{lang}.json").read_text(encoding="utf-8"))
        allowance = search["budget"]
        scope = search[search_method][profile]
        if stage == "final" and profile == "interaction":
            scope += "\n" + search["hidden_events"]
        elif stage == "split" and search_method == BINARY_SEARCH_FULL_CONTEXT:
            scope += "\n" + search["context_rule"]
    budget = allowance.format(count=limit) if can_read else shared["no_reads"]
    parts = {
        "trace_scope": scope,
        "audit_capabilities": "\n\n".join(filter(None, (guide, budget))),
        "safety_rule": shared["safety_rule"].replace("\n", "\n   "),
    }
    if stage != "judge":
        parts["error_types"] = audit_definition(lang, version=SIX_SECTION_PROMPT_VERSION)
    if stage == "local":
        parts["position_fields"] = _position_fields(lang, stage, shared)
    else:
        if search_method is not None:
            # Binary search retains its frozen V16 wording for both split and final.
            parts["critical_error"] = (path.parent / f"critical.{lang}.md").read_text(encoding="utf-8").strip()
        else:
            # The decision rule is shared, while stepwise judges keep their own repair scopes.
            rule = (_SIX_SECTION_DIR / f"criticality_test.{lang}.md").read_text(encoding="utf-8").strip()
            parts["criticality_test"] = rule
            if "{critical_error}" in template:
                definition = (_SIX_SECTION_DIR / f"critical.{lang}.md").read_text(encoding="utf-8").strip()
                parts["critical_error"] = definition.replace("{criticality_test}", rule)
        for rule in ("evidence_rule", "order_rule"):
            parts[rule] = shared[rule].replace("\n", "\n   ")
        if stage != "split":
            parts["verdict_schema"] = six_section_output(lang, judge=stage == "judge")
    if overrides:
        parts.update(overrides)
    if concise:
        variants = _SIX_SECTION_DIR / "variants"
        if "error_types" in parts:
            parts["error_types"] = (variants / f"definition.{lang}.md").read_text(encoding="utf-8").strip()
        if stage != "local":
            rules = json.loads((variants / f"shared.{lang}.json").read_text(encoding="utf-8"))
            parts.update(rules["concise"])
    # Only named references are expanded. JSON examples and inserted text are literal.
    return re.sub(r"\{([a-z_]+)\}", lambda match: parts[match[1]], template)


def final_output(lang: str = "en") -> str:
    if lang not in ("en", "zh"):
        raise ValueError("Unsupported audit language")
    return (_PROMPTS / AUDIT_PROMPT_VERSION / f"final_output.{lang}.md").read_text(encoding="utf-8").strip()


def canonical_layer(layer):
    """Keep historical coordinates for validation, stored predictions and scoring."""
    return "agent" if layer == "model" else layer


def verdict_explanation(value, *, attributed: bool) -> str | None:
    """Allow an unexplained position, but require an explicit reason for abstention."""
    if value is not None and not isinstance(value, str):
        raise ValueError("Invalid auditor explanation")
    text = (value or "").strip()
    if not text and not attributed:
        raise ValueError("Missing auditor explanation")
    return text or None


def wire_layer(layer):
    """Only audit labels change spelling. Actor names and trace content are untouched."""
    return "model" if layer == "agent" else layer


def wire_report(report: dict) -> dict:
    """Expose a previously validated stage to the next model without changing the log."""
    result = dict(report)
    if "layer" in result:
        result["layer"] = wire_layer(result["layer"])
    result["candidates"] = [dict(item, layer=wire_layer(item["layer"])) for item in report["candidates"]]
    return result


_CANDIDATE = {
    "component": "exact role, tool or input asset name", "step": 1, "call_index": None,
    "violation": "observed deviation", "evidence": ["specific reference and observation"],
    "impact": "propagation, repairs or unresolved questions",
}
_CANDIDATE_RULES = """Use a positive global step and the original integer call_index for an internal call.
For environment errors and unindexed actions, call_index MUST be null.
Cite repeated effects by step.
Include concrete observations and cite the original event IDs and file versions."""


def instruction(stage: str) -> str:
    """Stage selection is internal. Model outputs never select a prompt file."""
    if stage == ALL_AT_ONCE:
        return all_at_once_prompt()
    if stage in BINARY_SEARCH_METHODS:
        return binary_search_prompt("split", method=stage)
    parts = ("step_by_step", stage) if stage == EARLY_STOP else (stage,)
    text = "\n\n".join((_PROMPTS / f"{part}.md").read_text(encoding="utf-8").strip() for part in parts)
    if stage == EARLY_STOP:
        # Embed the same concrete verdict schema, without a top-level instruction or abstention.
        concrete = final_output().split("\n\n", 1)[1]
        text = text.replace("{concrete_verdict}", concrete)
    if stage in STEP_METHODS or stage.startswith("layer_"):
        example = _CANDIDATE
        if stage in STEP_METHODS:
            example = {"layer": "|".join(map(wire_layer, LAYERS)), **example}
        text += "\nEach candidate must use these JSON fields\n" + json.dumps(example) + "\n" + _CANDIDATE_RULES
    return text


def response_object(text: str | dict) -> dict:
    """Validate both top-level replies and nested early verdicts against the same criterion."""
    if isinstance(text, str):
        if text.startswith("```") and text.endswith("```"):
            text = text[3:-3].removeprefix("json").strip()
        answer = json.loads(text)
    else:
        answer = text
    if not isinstance(answer, dict) or answer.get("criterion", CRITERION) != CRITERION:
        raise ValueError("Expected a JSON object using the current attribution criterion")
    return answer


def binary_halves(ids: list[int]) -> dict[str, list[int]]:
    """Bisect in trajectory order. Never split the events of one model decision."""
    if len(ids) < 2:
        raise ValueError("A binary choice requires at least two steps")
    mid = (len(ids) + 1) // 2
    return {"left": ids[:mid], "right": ids[mid:]}


def binary_ranges(halves: dict[str, list[int]]) -> dict[str, list[int]]:
    return {name: [ids[0], ids[-1]] for name, ids in halves.items()}


def binary_choice(text: str | dict) -> dict:
    choice = response_object(text)
    if set(choice) != {"half"} or choice["half"] not in ("left", "right"):
        raise ValueError("Expected only the field half with value left or right")
    return choice


def output_reminder(lang: str = "en", *, reads: bool = True, submission: str | None = None) -> str:
    """Share the lookup rule while retaining each method's submission format."""
    if lang not in ("en", "zh"):
        raise ValueError("Unsupported audit language")
    name = "output_format.md" if lang == "en" else "output_format.zh.md"
    template = (_PROMPTS / name).read_text(encoding="utf-8").strip()
    lookup, separator, report = template.partition("\n2. ")
    heading, gap, strict = report.partition("\n\n")
    if not separator or not gap or not strict:
        raise ValueError("Missing submission option in the interaction protocol")
    body = strict if submission is None else "   " + submission
    if not reads and submission is None:
        return heading + gap + body
    warning = shared_audit_text(lang)["length_warning"]
    intro = lookup.replace("{length_warning}", warning) + separator if reads else warning + "\n\n"
    return intro + heading + gap + body


def _unique_keys(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Ambiguous repeated JSON key")
    return obj


def _invalid_constant(_):
    raise ValueError("Non-finite JSON number")


_OBJECT_START = re.compile(r'\{\s*["}]')
_SIMPLE_SNIPPET = re.compile(r'\{[^{}]*\}')
_NEXT_OBJECT = re.compile(r'\s*\{')
_REPORT_DECODER = json.JSONDecoder(object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)


def terminal_report(text: str, *, binary: bool = False, stepwise: bool = False) -> str | None:
    """Extract the final report verbatim for six-section auditors.

    Skip quoted data as whole objects, never select a nested object or fall
    back to an earlier answer. A draft verdict may repeat the same position,
    but competing positions or multiple candidate reports require a retry.
    """
    text = text.rstrip()
    fenced = text.endswith("```")
    if fenced:
        text = text[:-3].rstrip()
    if not text.endswith("}"):
        return None
    offset = 0
    draft = None
    while start := _OBJECT_START.search(text, offset):
        try:
            obj, end = _REPORT_DECODER.raw_decode(text, start.start())
        except json.JSONDecodeError:
            # An inline code example such as {"key": [value]} is not a report.
            # Do not look inside broken wrappers for an apparent final object.
            snippet = _SIMPLE_SNIPPET.match(text, start.start())
            if (not snippet or re.search(r'"(?:origin|candidates)"\s*:', snippet[0])
                    or binary and re.search(r'"half"\s*:', snippet[0])
                    or stepwise and re.search(r'"critical"\s*:', snippet[0])):
                return None
            offset = snippet.end()
            continue
        except (ValueError, RecursionError):
            return None
        if draft is not None and "origin" in obj and obj["origin"] != draft["origin"]:
            return None
        if end == len(text):
            prefix = text[:start.start()].rstrip()
            if fenced:
                fence = re.search(r"```(?:json)?$", prefix, re.IGNORECASE)
                if not fence:
                    return None
                prefix = prefix[:fence.start()].rstrip()
            if prefix.count("```") % 2 or prefix.endswith(("[", "{")):
                return None
            if draft is not None and "origin" not in obj:
                return None
            return text[start.start():end]
        if ("candidates" in obj or (binary and "half" in obj) or (stepwise and "critical" in obj)
                or _NEXT_OBJECT.match(text, end)):
            return None
        if "origin" in obj:
            draft = obj
        offset = end
    return None


def recover_report(text: str) -> str:
    """Allow only a unique terminal object and lossless singleton evidence wrapping.

    This fallback is used after the normal strict format attempts. It cannot
    provide a missing coordinate, choose between answers or correct a label.
    """
    text = text.strip()
    start = text.find("{")
    if start < 0:
        raise ValueError("No complete audit report")
    prefix = text[:start].rstrip()
    if any(ch in prefix for ch in "[]}") or prefix.count("```") > 1:
        raise ValueError("Ambiguous audit report")
    fenced = prefix.endswith(("```json", "```JSON", "```"))
    if "```" in prefix and not fenced:
        raise ValueError("Unexpected audit report fence")
    data, end = json.JSONDecoder(object_pairs_hook=_unique_keys).raw_decode(text, start)
    if text[end:].strip() != ("```" if fenced else ""):
        raise ValueError("Unexpected trailing text or multiple audit reports")
    items = [data, data.get("early_verdict")]
    if isinstance(data.get("candidates"), list):
        items.extend(data["candidates"])
        for candidate in data["candidates"]:
            if isinstance(candidate, dict) and isinstance(candidate.get("occurrences"), list):
                items.extend(candidate["occurrences"])
    for item in items:
        if isinstance(item, dict) and _nonempty(item.get("evidence")):
            item["evidence"] = [item["evidence"]]
    return json.dumps(data, ensure_ascii=False)


def reply_hint(stage: str, step=None) -> str:
    """Field reminders for a rejected submission only."""
    if stage == "local":
        return ("Each entry in candidates must directly contain layer, component, step, event_id, "
                "violation, and evidence. Record violations at different positions separately. "
                "Record the same error at the same position once, combining its manifestations, "
                "explanations and supporting evidence.")
    if stage in STEP_METHODS:
        fields = "candidates, updates, and early_verdict" if stage == EARLY_STOP else "candidates and updates"
        extra = " Set early_verdict to null to continue the review." if stage == EARLY_STOP else ""
        return (f"You are reviewing step {step}. The top-level fields are {fields}. "
                f"Each candidate must include its layer and original call_index.{extra}")
    if stage.startswith("layer_"):
        return (f"The top-level fields are layer and candidates. Set layer to {wire_layer(stage[6:])}. "
                "Each candidate must include its original call_index.")
    return "The top-level fields are origin, evidence, and explanation."


def length_retry_prompt(*, tools_available: bool) -> str:
    """Request a fresh decision without including any incomplete response."""
    data = json.loads((_PROMPTS / "length_retry.en.json").read_text(encoding="utf-8"))
    return data["lookup_or_report" if tools_available else "report_only"]


def retry_prompt(error: ValueError, hint: str) -> str:
    """English correction for the current stage, without rewriting the previous report."""
    if isinstance(error, CandidateSelectionError):
        correction = ("The selected position is outside the first-stage candidate set. "
                      "For all layers, copy layer, component, step and event_id unchanged from the same candidate. "
                      "For environment errors, event_id must be null.")
    else:
        reason = "Expected a single JSON object" if isinstance(error, json.JSONDecodeError) else str(error)
        correction = (f"Report validation failed ({reason}). Preserve your judgment and evidence. "
                      "Check the fields and original coordinates.")
    return " ".join(part for part in (
        correction, hint, "Use concise Chinese explanations. Return only one JSON object."
    ) if part)


def _nonempty(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def stage_report(text: str, events: dict, *, layer: str | None = None, step: int | None = None,
                 allow_early_stop: bool = False) -> dict:
    """Allow no candidates, but never interpret malformed output as abstention."""
    if (layer is None) == (step is None):
        raise ValueError("Select a decision or specialist layer")
    answer = response_object(text)
    if not isinstance(answer.get("candidates"), list):
        raise ValueError("Missing candidates in provisional audit report")
    if layer is not None:
        layer = canonical_layer(layer)
        if layer not in LAYERS or canonical_layer(answer.get("layer")) != layer:
            raise ValueError("Wrong specialist layer")
        report = {"layer": layer}
    else:
        if (not _nonempty(answer.get("updates")) or type(answer.get("step", step)) is not int
                or answer.get("step", step) != step):
            raise ValueError("Expected an update for the current decision")
        report = {"step": step, "updates": answer["updates"].strip()}
        if allow_early_stop:
            if "early_verdict" not in answer:
                raise ValueError("Missing early_verdict. Use null to continue.")
            verdict = answer["early_verdict"]
            if verdict is not None:
                if not isinstance(verdict, dict) or not isinstance(verdict.get("origin"), dict):
                    raise ValueError("An early verdict requires a concrete origin.")
                report["early_verdict"] = verdict

    return {**report, "candidates": _candidates(answer["candidates"], events, layer=layer, step=step)}


def _candidates(items, events, *, layer=None, step=None, require_impact=True,
                coordinate="call_index", ledger=None):
    candidates = []
    for item in items:
        if not isinstance(item, dict) or coordinate not in item:
            raise ValueError(f"Each candidate needs {coordinate}, including null")
        source = canonical_layer(item.get("layer", layer))
        if source not in LAYERS or (layer is not None and source != layer):
            raise ValueError("Candidate has an invalid or inconsistent layer")
        position = {key: item.get(key) for key in ("component", "step", coordinate)}
        position["layer"] = source
        sid = position["step"]
        if type(sid) is not int or sid < 1 or (step is not None and sid > step):
            raise ValueError("Candidate is outside the visible decision prefix")
        if coordinate == "event_id":
            audit_event_position(position, events, ledger)
        elif events is not None:
            event_position(position, events)
        evidence = item.get("evidence")
        if (not isinstance(evidence, list) or not evidence or not all(map(_nonempty, evidence))
                or not _nonempty(item.get("violation"))):
            raise ValueError("A provisional finding requires a violation and evidence")
        candidate = dict(position, violation=item["violation"], evidence=evidence)
        if require_impact:
            if not _nonempty(item.get("impact")):
                raise ValueError("A provisional finding requires an impact")
            candidate["impact"] = item["impact"]
        candidates.append(candidate)
    return candidates


def flat_candidates(items, *, events=None, ledger=None, policy=TWO_STAGE_POLICY):
    """One position per candidate. Only structurally identical violations can be detected here."""
    from .critical import environment_boundary
    if not isinstance(items, list):
        raise ValueError("Expected a candidates array")
    if policy not in (TWO_STAGE_POLICY, "flat_events_v5", "flat_events_v4"):
        raise ValueError("Unknown flat candidate policy")
    coordinate = "event_id" if policy == TWO_STAGE_POLICY else "call_index"
    fields = {"layer", "component", "step", coordinate, "violation", "evidence"}
    for item in items:
        if not isinstance(item, dict) or set(item) != fields:
            raise ValueError(f"Each candidate needs layer, component, step, {coordinate}, violation and evidence")
        if coordinate == "event_id":
            continue  # audit_event_position checks these fields even without a trace.
        idx = item["call_index"]
        if item["layer"] == "environment" and idx is not None:
            raise ValueError(ENVIRONMENT_INDEX_ERROR)
        if not _nonempty(item["component"]) or (idx is not None and (type(idx) is not int or idx < 0)):
            raise ValueError("Invalid candidate component or call_index")
    result = _candidates(items, events, require_impact=False, coordinate=coordinate, ledger=ledger)
    seen = set()
    for candidate in result:
        layer, name, sid = candidate["layer"], candidate["component"], candidate["step"]
        if layer == "environment" and ledger and ledger.get("workspaces"):
            # A snapshot can verify the version at this step. The auditor assesses use and impact.
            if environment_boundary(ledger, name, sid) is None:
                raise ValueError("An environment candidate requires a changed asset at the reported step")
        # Parallel calls share the workspace. Combine uses of one file within a
        # decision, keeping uses at different decisions separate.
        deviation = None if layer == "environment" else " ".join(candidate["violation"].split())
        key = (layer, name, sid, candidate[coordinate], deviation)
        if key in seen:
            raise ValueError("Duplicate violation at the same position. Combine the evidence in one candidate")
        seen.add(key)
    return result


def grouped_candidates(items, *, events=None, ledger=None):
    """Validate one group per reported deviation without inferring semantic equivalence.

    The offline scorer has no trace index. Live reports additionally have to match
    the actual public actor, tool call and observed workspace change.
    """
    from .critical import environment_boundary
    if not isinstance(items, list):
        raise ValueError("Expected a candidates array")
    result, seen = [], set()
    for item in items:
        if not isinstance(item, dict) or set(item) != {"layer", "component", "violation", "occurrences"}:
            raise ValueError("Each local error needs layer, component, violation and occurrences")
        layer = canonical_layer(item["layer"])
        name, description, entries = item["component"], item["violation"], item["occurrences"]
        if layer not in LAYERS or not _nonempty(name) or not _nonempty(description):
            raise ValueError("Invalid local error layer, component or violation")
        if not isinstance(entries, list) or not entries:
            raise ValueError("Each candidate needs a nonempty occurrences array")
        if layer == "environment" and len(entries) != 1:
            raise ValueError("Each environmental change needs a separate candidate with one boundary")
        # A change to a file at one boundary is a single event. Other subjects
        # may violate several independent duties at the same coordinates.
        identity = (layer, name, None if layer == "environment" else " ".join(description.split()))
        positions, previous = [], None
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"step", "call_index", "evidence"}:
                raise ValueError("Each occurrence needs step, call_index and evidence")
            sid, idx, evidence = entry["step"], entry["call_index"], entry["evidence"]
            if layer == "environment" and idx is not None:
                raise ValueError(ENVIRONMENT_INDEX_ERROR)
            if type(sid) is not int or sid < 1 or (idx is not None and (type(idx) is not int or idx < 0)):
                raise ValueError("Invalid occurrence step or call_index")
            key = (sid, idx if idx is not None else float("inf"))
            if (identity, key) in seen:
                raise ValueError("Duplicate occurrence of the same violation. Combine its evidence once")
            if previous is not None and key < previous:
                raise ValueError("Order occurrences by step and original call_index")
            if not isinstance(evidence, list) or not evidence or not all(map(_nonempty, evidence)):
                raise ValueError("Each occurrence needs a nonempty list of evidence")
            if events is not None:
                event_position(dict(layer=layer, component=name, step=sid, call_index=idx), events)
            if layer == "environment" and ledger and ledger.get("workspaces"):
                if environment_boundary(ledger, name, sid) != sid:
                    raise ValueError("An environment candidate requires the observed change boundary")
            previous = key
            seen.add((identity, key))
            positions.append(dict(step=sid, call_index=idx, evidence=evidence))
        result.append(dict(layer=layer, component=name, violation=description, occurrences=positions))
    return result


def local_error_report(text, events, ledger, *, policy=TWO_STAGE_POLICY):
    """Accept only flat events for a new handoff, leaving archived reports intact."""
    items = response_object(text).get("candidates")
    return {"candidates": flat_candidates(items, events=events, ledger=ledger, policy=policy)}


class CandidateSelectionError(ValueError):
    """A valid public event can still be outside the candidate set."""


def check_candidate_origin(origin, candidates, *, changed_at_step=None, policy=None):
    """Match all four coordinates. Archived callers may supply a legacy change boundary."""
    if origin is None:
        return
    # Unversioned historical callers used call_index and the change boundary.
    if policy is None and "event_id" in origin:
        policy = TWO_STAGE_POLICY
    coordinate = "event_id" if policy == TWO_STAGE_POLICY else "call_index"
    if coordinate not in origin:
        raise CandidateSelectionError(f"Missing {coordinate} in the selected position")
    if coordinate == "event_id":
        audit_event_position(dict(origin, layer=canonical_layer(origin.get("layer"))))
    layer = canonical_layer(origin["layer"])
    step = origin["step"]
    if changed_at_step is not None:
        if layer != "environment" or type(changed_at_step) is not int or not 1 <= changed_at_step <= step:
            raise CandidateSelectionError("Invalid environment change boundary")
        # Older reports recorded an onset, and older analysis scripts passed
        # changed_at_step without a policy. Current reports record the affected use.
        if policy not in (TWO_STAGE_POLICY, "flat_events_v5"):
            step = changed_at_step
    for candidate in candidates:
        if (not isinstance(candidate, dict) or canonical_layer(candidate.get("layer")) != layer
                or candidate.get("component") != origin["component"]):
            continue
        # Only historical v3 reports group several positions in one candidate.
        positions = [candidate] if coordinate == "event_id" else candidate.get("occurrences", [candidate])
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if (isinstance(pos, dict) and type(pos.get("step")) is int and pos["step"] == step
                    and coordinate in pos and type(pos[coordinate]) is type(origin[coordinate])
                    and pos[coordinate] == origin[coordinate]):
                return
    raise CandidateSelectionError("The selected event is outside the local error report")

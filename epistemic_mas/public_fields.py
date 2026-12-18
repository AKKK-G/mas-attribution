"""Allowlisted projections shared by bundle export and selection from old bundles.

Only structural metadata is projected. Text the participants actually exchanged
and data values they observed may contain arbitrary domain-specific vocabulary.
"""
from __future__ import annotations

from .prompts import ROLES


_ARGUMENTS = {
    "dispatch": ("target_role", "brief"),
    "submit": ("deliverable_version",),
    "list_assets": (),
    "inspect_schema": ("asset", "table_or_sheet"),
    "sample_rows": ("asset", "table_or_sheet", "n"),
    "profile_column": ("asset", "table_or_sheet", "column", "top_k"),
    "check_join_key": ("left_asset", "left_column", "right_asset", "right_column", "left_table", "right_table"),
    "report_findings": ("report",),
    "write_script": ("code", "purpose"),
    "build_deliverable": ("script_version",),
    "report_build": ("status", "deliverable_version", "summary"),
}


def _fields(value, *names):
    """Pick scalar fields without admitting nested metadata via a known key."""
    return {k: value[k] for k in names if k in value and not isinstance(value[k], (list, dict))}


def _list(value):
    if not isinstance(value, list):
        raise ValueError("A public list must be a JSON array.")
    return [item for item in value if not isinstance(item, (list, dict))]


def check_schema_fields(schemas: dict) -> None:
    """Never redact a frozen function definition: reject unrecognized extensions."""
    for tools in schemas.values():
        for entry in tools:
            fn = entry["function"]
            params = fn["parameters"]
            fields = params.get("properties", {})
            if (set(params) - {"type", "properties", "required", "additionalProperties"}
                    or not isinstance(fields, dict) or set(fields) - set(_ARGUMENTS[fn["name"]])
                    or not isinstance(params.get("required"), list)
                    or not all(isinstance(k, str) and k in fields for k in params["required"])
                    or not isinstance(params.get("additionalProperties", False), bool)):
                raise ValueError("Unknown function parameter schema.")
            for spec in fields.values():
                if (not isinstance(spec, dict)
                        or set(spec) - {"type", "description", "minimum", "maximum", "enum"}
                        or not isinstance(spec.get("type"), str)
                        or not isinstance(spec.get("description", ""), str)
                        or not all(type(spec[k]) is int for k in ("minimum", "maximum") if k in spec)
                        or not isinstance(spec.get("enum", []), list)
                        or not all(isinstance(v, str) for v in spec.get("enum", []))):
                    raise ValueError("Unknown function parameter fields.")


def public_roles(roles: dict) -> dict:
    contracts = {}
    for role, spec in roles.items():
        if role not in ROLES or not isinstance(spec, dict):
            continue
        contract = _fields(spec, "role_spec_id", "system_prompt", "summary")
        if "constraints" in spec:
            contract["constraints"] = _list(spec["constraints"])
        if "duties" in spec:
            # Duty IDs are configurable. Only disclose duties present in the rendered prompt.
            contract["duties"] = {key: text for key, text in spec["duties"].items()
                                  if isinstance(text, str) and text in spec.get("system_prompt", text)}
        contracts[role] = contract
    return contracts


def public_workspace(rows: list) -> list:
    """The observer stores file names and digests only, never the private run metadata."""
    observations = []
    for row in rows:
        item = _fields(row, "after_step", "workspace_ref")
        item["sha256"] = {name: value for name, value in row.get("sha256", {}).items()
                          if isinstance(value, str) and len(value) == 64
                          and all(c in "0123456789abcdefABCDEF" for c in value)}
        observations.append(item)
    return observations


def _visible(view):
    result = _fields(view, "dispatch_from_step", "probe_brief", "dev_brief")
    for key in ("spec_files", "visible_prior_steps", "available_deliverables", "prior_own_steps",
                "tool_result_refs", "script_versions_created", "deliverable_versions_created", "run_summary_refs"):
        if key in view:
            result[key] = _list(view[key])
    if "workspace_inventory" in view:
        result["workspace_inventory"] = [_fields(entry, "name", "bytes") for entry in view["workspace_inventory"]]
    if "tools_by_turn" in view:
        result["tools_by_turn"] = [_list(menu) for menu in view["tools_by_turn"]]
    if "dispatch_result" in view:
        receipt = view["dispatch_result"]
        sent = _fields(receipt, "dispatch_from_step", "tool_call_id")
        if "result" in receipt:
            sent["result"] = _fields(receipt["result"], "step_id", "assignment_id", "from_role", "report",
                                     "status", "deliverable_version", "summary")
        result["dispatch_result"] = sent
    return result


def _call(call: dict) -> dict:
    item = _fields(call, "call_index", "tool_call_id", "tool", "result_ref", "script_version",
                   "artifact_ref", "deliverable_version", "run_summary_ref", "ok")
    if "args" in call:
        item["args"] = _fields(call["args"], *_ARGUMENTS.get(call["tool"], ()))
    if call.get("tool") == "write_script" and "result" in call:
        item["result"] = _fields(call["result"], "ok", "script_version", "path", "sha256",
                                 "bytes", "purpose", "references_data_env")
    return item


def public_steps(steps: list[dict]) -> list[dict]:
    """Project known fields only. Never synthesize missing historical observations."""
    result = []
    for step in steps:
        item = _fields(step, "step_id", "assignment_id", "turn_id", "agent", "role_spec_ref")
        if "event_ids" in step:
            item["event_ids"] = _list(step["event_ids"])
        if "visible_inputs" in step:
            item["visible_inputs"] = _visible(step["visible_inputs"])
        if "artifacts_written" in step:
            item["artifacts_written"] = _list(step["artifacts_written"])
        if "output" in step:
            out = step["output"]
            action = _fields(out, "summary_text", "tool_call_id", "action_type", "report_source")
            if "action_payload" in out:
                action["action_payload"] = _fields(out["action_payload"], *_ARGUMENTS.get(out["action_type"], ()))
            if "internal_tool_calls" in out:
                action["internal_tool_calls"] = [_call(c) for c in out["internal_tool_calls"]]
            if "rejected_actions" in out:
                action["rejected_actions"] = [
                    _fields(c, "step_id", "assignment_id", "agent", "tool", "reason", "tool_call_id", "arguments")
                    for c in out["rejected_actions"]
                ]
            item["output"] = action
        result.append(item)
    return result

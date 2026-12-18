"""Shared tool contracts and their DeepSeek rendering, with no executor dependencies."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path

from .build_checks import DEFAULT_BUILD_CHECKS

DEFAULT_CONTRACTS = Path(__file__).resolve().parents[1] / "configs" / "tools.json"

# Only these actions have implementations in the three-role runtime.
ANALYST_PROBES = frozenset(("list_assets", "inspect_schema", "sample_rows", "profile_column",
                             "check_join_key"))
_ACTIONS = {
    "orchestrator": {"dispatch", "submit"},
    "analyst": ANALYST_PROBES | {"report_findings"},
    "implementer": {"write_script", "build_deliverable", "report_build"},
}
_TEXT = ("name", "description", "returns", "errors", "side_effects")


def validate_contracts(contracts: dict) -> None:
    """Reject missing, duplicated or misassigned actions and malformed tool definitions."""
    if not isinstance(contracts, dict) or contracts.keys() != _ACTIONS.keys():
        raise ValueError("Expected tool contracts for all three roles.")
    for role, actions in _ACTIONS.items():
        entries = contracts[role]
        if not isinstance(entries, list) or len(entries) != len(actions):
            raise ValueError(f"Expected {len(actions)} tools for {role}.")
        seen = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {*_TEXT, "parameters"}:
                raise ValueError(f"Invalid tool contract fields for {role}.")
            if any(not isinstance(entry[k], str) or not entry[k].strip() for k in _TEXT):
                raise ValueError(f"Expected non-empty descriptions for {role} tools.")
            name = entry["name"]
            if name not in actions or name in seen:
                raise ValueError(f"Unexpected or duplicate {role} tool: {name}.")
            seen.add(name)
            params = entry["parameters"]
            if not isinstance(params, dict) or params.get("type") != "object":
                raise ValueError(f"Expected object parameters for {name}.")
            properties, required = params.get("properties"), params.get("required")
            if (not isinstance(properties, dict) or not isinstance(required, list)
                    or not all(isinstance(k, str) and k in properties for k in required)
                    or len(set(required)) != len(required)
                    or not all(isinstance(k, str) and k and isinstance(p, dict)
                               and isinstance(p.get("type"), str) and p["type"]
                               for k, p in properties.items())):
                raise ValueError(f"Invalid properties or required parameters for {name}.")


def load_contracts(path: Path = DEFAULT_CONTRACTS) -> dict:
    contracts = json.loads(Path(path).read_text(encoding="utf-8"))
    validate_contracts(contracts)
    return contracts


def digest(contracts: dict) -> str:
    payload = json.dumps(contracts, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def tool_schemas(contracts: dict, role: str) -> list[dict]:
    """Render a role's definitions using only fields accepted by function calling."""
    validate_contracts(contracts)
    if role not in contracts:
        raise ValueError(f"Unknown tool role: {role}.")
    schemas = []
    for tool in contracts[role]:
        description = "\n".join((
            tool["description"],
            "Returns: " + tool["returns"],
            "Errors: " + tool["errors"],
            "Side effects: " + tool["side_effects"],
        ))
        schemas.append({"type": "function", "function": {
            "name": tool["name"],
            "description": description,
            "parameters": deepcopy(tool["parameters"]),
        }})
    return schemas


def current_schemas(build_checks: str = DEFAULT_BUILD_CHECKS) -> dict:
    """Resolve the full registry once, before an execution starts."""
    contracts = load_contracts()
    if build_checks == "strict":
        path = DEFAULT_CONTRACTS.with_name("build_checks.strict.json")
        overrides = json.loads(path.read_text(encoding="utf-8"))
        for tool in contracts["implementer"]:
            if tool["name"] == "report_build":
                tool["errors"] = overrides["report_build"]["errors"]
    elif build_checks != "advisory":
        raise ValueError("Unknown build check policy.")
    return {role: tool_schemas(contracts, role) for role in contracts}


def validate_schemas(schemas: dict) -> None:
    """Validate a recorded registry without consulting today's config."""
    if not isinstance(schemas, dict) or schemas.keys() != _ACTIONS.keys():
        raise ValueError("Expected tool schemas for all three roles.")
    for role, actions in _ACTIONS.items():
        entries = schemas[role]
        if not isinstance(entries, list) or len(entries) != len(actions):
            raise ValueError(f"Invalid recorded tool count for {role}.")
        names = set()
        for item in entries:
            if not isinstance(item, dict) or set(item) != {"type", "function"} or item["type"] != "function":
                raise ValueError("Invalid recorded tool type.")
            fn = item["function"]
            if (not isinstance(fn, dict) or set(fn) != {"name", "description", "parameters"}
                    or not isinstance(fn["name"], str) or fn["name"] not in actions
                    or not isinstance(fn["description"], str) or not fn["description"].strip()
                    or not isinstance(fn["parameters"], dict) or fn["parameters"].get("type") != "object"):
                raise ValueError(f"Invalid recorded tool for {role}.")
            names.add(fn["name"])
        if names != actions:
            raise ValueError(f"Duplicate or missing tools for {role}.")


def recorded_schemas(record: dict) -> dict | None:
    """Never replace missing historical evidence with the current definitions."""
    if "tool_schemas" not in record and "tools_sha256" not in record:
        return None
    schemas = record.get("tool_schemas")
    validate_schemas(schemas)
    if digest(schemas) != record.get("tools_sha256"):
        raise ValueError("Recorded tools do not match their fingerprint.")
    return schemas

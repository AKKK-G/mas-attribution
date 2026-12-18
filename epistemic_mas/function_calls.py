"""Function-call envelopes shared by the DeepSeek adapter and orchestration tools."""
from __future__ import annotations

import json
from dataclasses import dataclass


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate function argument.")
        result[key] = value
    return result


@dataclass(frozen=True)
class FunctionCall:
    id: str
    name: str
    raw_arguments: str

    @classmethod
    def from_message(cls, message: dict) -> list[FunctionCall]:
        """Reject broken envelopes before adding them to another API request."""
        calls = message.get("tool_calls")
        if calls is None:
            return []
        if not isinstance(calls, list):
            raise ValueError("Expected a list of function calls.")
        result, ids = [], set()
        for item in calls:
            if not isinstance(item, dict) or item.get("type") != "function":
                raise ValueError("Expected a function call.")
            call_id, fn = item.get("id"), item.get("function")
            if not isinstance(call_id, str) or not call_id.strip() or call_id in ids:
                raise ValueError("Missing or duplicate function call ID.")
            if not isinstance(fn, dict) or not isinstance(fn.get("name"), str) or not fn["name"].strip():
                raise ValueError("Missing function name.")
            raw = fn.get("arguments")
            if isinstance(raw, dict):
                raw = json.dumps(raw, ensure_ascii=False, allow_nan=False)
            if not isinstance(raw, str):
                raise ValueError("Expected serialized function arguments.")
            ids.add(call_id)
            result.append(cls(call_id, fn["name"], raw))
        return result

    def arguments(self, parameters: dict) -> dict:
        """Validate the flat argument types supported by this project's tool registry."""
        try:
            args = json.loads(self.raw_arguments, object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Expected a JSON object with unique argument names.") from exc
        if not isinstance(args, dict):
            raise ValueError("Function arguments must be a JSON object.")
        properties = parameters["properties"]
        missing = set(parameters["required"]) - args.keys()
        if missing:
            raise ValueError(f"Missing required arguments: {', '.join(sorted(missing))}.")
        if args.keys() - properties.keys():
            raise ValueError(f"Unexpected arguments. Allowed: {', '.join(properties)}.")
        for key, value in args.items():
            spec = properties[key]
            if type(value) is not {"string": str, "integer": int}.get(spec["type"]):
                raise ValueError(f"Expected {key} to be a {spec['type']}.")
            if "enum" in spec and value not in spec["enum"]:
                raise ValueError(f"Invalid {key}. Choose from {spec['enum']}.")
            if type(value) is int:
                if value < spec.get("minimum", value) or value > spec.get("maximum", value):
                    raise ValueError(f"{key} is outside its declared range.")
            if isinstance(value, str):
                try:
                    value.encode("utf-8")
                except UnicodeEncodeError as exc:
                    raise ValueError(f"Invalid Unicode in {key}.") from exc
        return args

    def assistant_call(self) -> dict:
        return {"type": "function", "id": self.id,
                "function": {"name": self.name, "arguments": self.raw_arguments}}

    def reply(self, result: dict) -> dict:
        return {"role": "tool", "tool_call_id": self.id, "content": json.dumps(result, ensure_ascii=False)}

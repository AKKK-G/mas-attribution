"""Audit-only diagnostics. Never pass a file value or a parser exception to the caller."""
from __future__ import annotations

import json

from .audit_reads import PREVIEW_CHARS, TABLE_MODES, ReadError
from .audit_stats import as_number


class InvalidArguments(ReadError):
    """One charged call can have multiple independent violations."""

    def __init__(self, errors: list[dict]):
        super().__init__("invalid_arguments")
        self.errors = errors

    def result(self) -> dict:
        result = {"ok": False, "error_code": self.code, "errors": []}
        # An arbitrary number of unexpected keys must still fit the tool response.
        remaining = PREVIEW_CHARS - 128
        for issue in self.errors:
            remaining -= len(json.dumps(issue, ensure_ascii=False)) + 2
            if remaining < 0:
                result["errors_truncated"] = True
                break
            result["errors"].append(issue)
        return result


class _Object(dict):
    """Track duplicate keys without choosing a value for validation."""

    def __init__(self, pairs):
        super().__init__()
        self.duplicates = set()
        for key, value in pairs:
            if key in self:
                self.duplicates.add(key)
            else:
                self[key] = value


def _reject_constant(_):
    raise ValueError("Non-JSON number")


def parse_arguments(raw: str, parameters: dict) -> dict:
    try:
        args = json.loads(raw, object_pairs_hook=_Object, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise InvalidArguments([dict(code="invalid_json")]) from None
    validate_arguments(args, parameters)
    return dict(args)


def _type(value) -> str:
    if isinstance(value, dict):
        return "object"
    return {str: "string", int: "integer", float: "number", bool: "boolean",
            list: "array", type(None): "null"}.get(type(value), "unknown")


def _key(key) -> str:
    # Reflect only short printable identifiers. Never echo an arbitrary key as a path or text block.
    if isinstance(key, str) and 0 < len(key) <= 64 and all(c.isalnum() or c in " _-." for c in key):
        return key
    return "<invalid key>"


def _field_error(key, value, spec):
    actual = _type(value)
    if actual != spec["type"]:
        return dict(code="invalid_argument_type", argument=key, expected_type=spec["type"], received_type=actual)
    if actual == "string":
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return dict(code="invalid_argument_value", argument=key, constraint="valid_unicode")
    if "enum" in spec and value not in spec["enum"]:
        issue = dict(code="invalid_argument_value", argument=key, allowed_values=spec["enum"])
        if len(value) <= 64 and value.isprintable():
            issue["received"] = value
        return issue
    if actual == "integer" and not spec.get("minimum", value) <= value <= spec.get("maximum", value):
        issue = dict(code="argument_out_of_range", argument=key, minimum=spec["minimum"], maximum=spec["maximum"])
        if value.bit_length() <= 256:
            issue["received"] = value
        return issue


def validate_arguments(args, parameters: dict) -> None:
    """Check declared types first. Only apply rules whose controlling fields are valid."""
    if not isinstance(args, dict):
        raise InvalidArguments([dict(code="invalid_argument_type", argument="$",
                                     expected_type="object", received_type=_type(args))])
    props = parameters["properties"]
    errors = [dict(code="missing_required_argument", argument=k) for k in parameters["required"] if k not in args]
    invalid = set()
    duplicates = args.duplicates if isinstance(args, _Object) else set()
    # A difference in JSON key order must not make identical errors look like new evidence.
    for key, spec in props.items():
        if key not in args:
            continue
        if key in duplicates:
            issue = dict(code="duplicate_argument", argument=key)
        else:
            issue = _field_error(key, args[key], spec)
        if issue:
            invalid.add(key)
            errors.append(issue)
    if "mode" not in invalid:
        errors.extend(_mode_errors(args, invalid))
    for key in sorted(args.keys() - props.keys(), key=_key):
        errors.append(dict(code="duplicate_argument" if key in duplicates else "unexpected_argument", argument=_key(key)))
    if errors:
        raise InvalidArguments(errors)


def _mode_errors(args, invalid):
    mode = args.get("mode", "page")
    selectors = ["column", "column_index"]
    constraints = {
        "offset": ["page", "filter"], "cell_offset": ["page"],
        "column_offset": ["page", "tail", "schema", "sample", "filter"],
        "seed": ["sample"], "column": ["profile", "filter"], "column_index": ["profile", "filter"],
        "op": ["filter"], "value": ["filter"],
    }
    for key, modes in constraints.items():
        if key not in args or key in invalid or mode in modes:
            continue
        if key in ("offset", "column_offset") and args[key] == 0:
            continue
        yield dict(code="argument_not_applicable", argument=key, allowed_modes=modes)
    if mode in ("profile", "filter"):
        count = sum(k in args for k in selectors)
        if count != 1:
            yield dict(code="conflicting_arguments" if count else "missing_required_argument",
                       arguments=selectors, constraint="exactly_one")
    if mode != "filter" or "op" in invalid:
        return
    if "op" not in args:
        yield dict(code="missing_required_argument", argument="op")
    elif args["op"] in ("is_null", "not_null"):
        if "value" in args and "value" not in invalid:
            yield dict(code="argument_not_applicable", argument="value", constraint="omit_for_null_tests")
    elif "value" not in args:
        yield dict(code="missing_required_argument", argument="value")
    elif args["op"] in ("lt", "lte", "gt", "gte") and "value" not in invalid and as_number(args["value"]) is None:
        yield dict(code="invalid_argument_value", argument="value", constraint="finite_numeric_string")


def validate_file_options(args: dict, *, database: bool) -> None:
    """Only called after the file has been authorized and its signature inspected."""
    fmt = args["format"]
    named = database or fmt in ("xls", "xlsx")
    binary = named or fmt in ("parquet", "png", "docx")
    errors = []
    if binary:
        for key in ("view", "encoding"):
            if key in args:
                errors.append(dict(code="argument_not_applicable", argument=key, constraint="text_files_only"))
    if not named and "table_or_sheet" in args:
        errors.append(dict(code="argument_not_applicable", argument="table_or_sheet",
                           constraint="sqlite_or_excel_only"))
    needs_table = args.get("mode") in TABLE_MODES
    offsets = [key for key in ("column_offset", "cell_offset")
               if key in args and (key == "cell_offset" or args[key] != 0)]
    if named:
        if "table_or_sheet" not in args and (needs_table or offsets):
            errors.append(dict(code="missing_required_argument", argument="table_or_sheet"))
    elif fmt != "parquet" and (binary or args.get("view", fmt) not in ("csv", "tsv")):
        if needs_table:
            errors.append(dict(code="argument_not_applicable", argument="mode", allowed_values=["page", "count", "tail"]))
        for key in offsets:
            errors.append(dict(code="argument_not_applicable", argument=key, constraint="table_only"))
    if errors:
        raise InvalidArguments(errors)

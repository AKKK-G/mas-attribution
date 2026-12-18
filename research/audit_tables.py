"""Read-only table operations over an authorized stream of frozen records.

The same operations apply to inputs and artifacts. The execution-side analyst
and its tool implementations are intentionally not dependencies.
"""
from __future__ import annotations

from itertools import islice
import json
import operator
from random import Random

from .audit_arguments import InvalidArguments
from .audit_reads import INFERENCE_ROWS, MAX_COLUMNS, PREVIEW_CHARS, ReadError
from .audit_stats import as_number, infer_types, is_missing, profile


def _target(result, columns):
    if "column" in result:
        matches = [i for i, name in enumerate(columns) if name is not None and str(name) == result["column"]]
        if len(matches) != 1:
            code = "ambiguous_column" if matches else "unknown_column"
            raise InvalidArguments([dict(code=code, argument="column")])
        result["column_index"] = matches[0]
    index = result["column_index"]
    if index >= len(columns):
        raise InvalidArguments([dict(code="column_index_out_of_range", argument="column_index", received=index)])
    return index


def schema(result, columns, rows, declared=None):
    """Show a window of fields. Only untyped files need a bounded inference pass."""
    start = result.get("column_offset", 0)
    stop = min(len(columns), start + MAX_COLUMNS)
    result.update(column_offset=start, total_columns=len(columns), fields=[],
                  type_source="declared" if declared is not None else "inferred")
    if declared is None:
        result["inferred_from_rows"] = 0

        def window():
            for row in islice(rows, INFERENCE_ROWS):
                result["inferred_from_rows"] += 1
                yield row[start:stop]

        types = infer_types(window(), max(0, stop - start)) if start < stop else []
    for index in range(start, stop):
        name = columns[index]
        field = dict(column_index=index, name=None if name is None else str(name))
        field.update(declared[index] if declared is not None else {"type": types[index - start]})
        # A single very long header must not prevent access by column_index.
        for key in ("name", "type"):
            if field[key] and len(field[key]) > 256:
                field[key] = field[key][:255] + "…"
                field[key + "_clipped"] = True
                result["truncated"] = True
        result["fields"].append(field)
        if len(json.dumps(result, ensure_ascii=False, allow_nan=False)) > PREVIEW_CHARS - 24:
            result["fields"].pop()
            if not result["fields"]:
                raise ReadError("invalid_window")
            break
    following = start + len(result["fields"])
    if following < len(columns):
        result.update(next_column_offset=following, truncated=True)
    return result


def _cell(row, index):
    return row[index] if index < len(row) else None


def profile_column(result, columns, rows):
    index = _target(result, columns)
    result["profile"] = profile(_cell(row, index) for row in rows)
    return result


_NUMERIC = {"lt": operator.lt, "lte": operator.le, "gt": operator.gt, "gte": operator.ge}


def _predicate(op, value):
    if op == "is_null":
        return is_missing
    if op == "not_null":
        return lambda cell: not is_missing(cell)
    if op in _NUMERIC:
        target = as_number(value)
        # validate_arguments already checked the filter literal before opening the file.
        assert target is not None
        compare = _NUMERIC[op]
        return lambda cell: (n := as_number(cell)) is not None and compare(n, target)
    # Keep IDs such as "001" literal. Never evaluate expressions or match on a BLOB preview.
    compare = {"eq": operator.eq, "ne": operator.ne, "contains": operator.contains}[op]
    return lambda cell: not is_missing(cell) and not isinstance(cell, bytes) and compare(str(cell), value)


def selected_rows(result, columns, rows):
    """Yield (absolute position, record) before clipping or projecting display columns."""
    if result["mode"] == "filter":
        index = _target(result, columns)
        matches = _predicate(result["op"], result.get("value"))
        first = result["offset"]
        for position, row in enumerate(islice(rows, first, None), first):
            if matches(_cell(row, index)):
                yield position, row
        return

    # Uniform reservoir sampling. Its local generator never changes the MAS random state.
    seed = result.setdefault("seed", 0)
    rng = Random(seed)
    limit = result["limit"]
    sample = []
    total = 0
    for total, row in enumerate(rows, 1):
        if total <= limit:
            sample.append((total - 1, row))
        else:
            slot = rng.randrange(total)
            if slot < limit:
                sample[slot] = (total - 1, row)
    result["total_rows"] = total
    # Give every record equal chance to fit in a short character-limited preview.
    rng.shuffle(sample)
    yield from sample

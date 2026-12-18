"""Single-pass type inference and field summaries for the audit readers."""
from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from datetime import date, datetime
from decimal import Context, Decimal, InvalidOperation, MAX_EMAX, MIN_EMIN, localcontext
from itertools import islice


def is_missing(value) -> bool:
    """Keep literal 'NA', whitespace, zero, and false as observed values."""
    return value is None or isinstance(value, str) and value == ""


def as_number(value) -> Decimal | None:
    """Parse finite decimal values without coercing identifiers through binary64."""
    if type(value) is int:
        return Decimal(value)
    if type(value) is float:
        return Decimal(str(value)) if math.isfinite(value) else None
    if isinstance(value, str):
        value = value.strip()
        # Decimal permits underscores in arbitrary positions, even '1__2'.
        if not value or value[0] not in "0123456789+-." or "_" in value:
            return None
        try:
            value = Decimal(value)
        except InvalidOperation:
            return None
    # Leave room for a sum over a signed 64-bit number of records. Magnitudes
    # at Decimal's internal exponent limit could otherwise overflow on addition.
    if isinstance(value, Decimal) and value.is_finite() and value.adjusted() <= MAX_EMAX - 20:
        return value
    return None


def _type(value) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, datetime):
        return "datetime"
    if isinstance(value, date):
        return "date"
    if isinstance(value, bytes):
        return "binary"
    if type(value) is int:
        return "integer"
    if isinstance(value, str):
        value = value.strip()
        digits = value[1:] if value.startswith(("+", "-")) else value
        if digits.isascii() and digits.isdigit():
            return "integer"
        if value.lower() in ("true", "false"):
            return "boolean"
        if len(value) >= 10 and value[4] == value[7] == "-":
            try:
                if len(value) == 10:
                    date.fromisoformat(value)
                    return "date"
                if value[10] in (" ", "T"):
                    datetime.fromisoformat(value)
                    return "datetime"
            except ValueError:
                pass
    return "number" if as_number(value) is not None else "text"


def infer_types(rows: Iterable, width: int) -> list[str]:
    """Summarize observed types in a projection, ignoring blank or missing cells."""
    types = ["unknown"] * width
    for row in rows:
        for i, value in enumerate(islice(row, width)):
            current = types[i]
            if current == "mixed" or is_missing(value):
                continue
            kind = _type(value)
            if current == "unknown":
                types[i] = kind
            elif current != kind:
                types[i] = "number" if {current, kind} == {"integer", "number"} else "mixed"
    return types


def _json_number(number: Decimal | None):
    """Keep integral IDs exact and avoid Infinity or underflow in JSON."""
    if number is None:
        return None
    if number.is_zero():
        return 0
    if number.adjusted() < 309 and number == number.to_integral_value():
        return int(number)
    approx = float(number)
    if math.isfinite(approx) and approx != 0:
        return approx
    return format(number, ".17e")


def profile(values: Iterable) -> dict:
    """Count raw nonblank values. Numeric summaries cover the numeric subset only."""
    total = missing = numeric = 0
    low = high = None
    subtotal = Decimal(0)
    # A blank database name gives this invocation a private, automatically
    # deleted SQLite store. Only its small page cache must stay in memory.
    # Decimal precision spans the full range of finite binary64 inputs.
    context = Context(prec=700, Emin=MIN_EMIN, Emax=MAX_EMAX)
    with closing(sqlite3.connect("")) as db, localcontext(context):
        db.execute("PRAGMA cache_size=-2048")
        db.execute("CREATE TABLE seen(kind, value, PRIMARY KEY(kind, value)) WITHOUT ROWID")
        insert = db.cursor()
        for total, value in enumerate(values, 1):
            if is_missing(value):
                missing += 1
                continue
            # Use native text/blob keys, retaining type and leading zeros.
            raw = value if isinstance(value, (str, bytes)) else repr(value)
            insert.execute("INSERT OR IGNORE INTO seen VALUES (?, ?)", (type(value).__name__, raw))
            number = as_number(value)
            if number is None:
                continue
            numeric += 1
            subtotal += number
            if low is None or number < low:
                low = number
            if high is None or number > high:
                high = number
        return {
            "total_rows": total, "non_null_count": total - missing, "null_count": missing,
            "distinct_count": db.total_changes, "numeric_count": numeric,
            "min": _json_number(low), "max": _json_number(high),
            "mean": _json_number(subtotal / numeric) if numeric else None,
        }

"""Read bounded previews of files frozen at the time of a tool call."""
from __future__ import annotations

import csv
import json
import math
import sqlite3
import time
from collections import deque
from contextlib import closing
from itertools import islice
from pathlib import Path
from zipfile import ZipFile

from epistemic_mas.export import verified_material, workspace_versions
from epistemic_mas.sqlite_archive import open_sqlite_archive
from .audit_arguments import InvalidArguments, validate_arguments, validate_file_options
from .audit_reads import (MATERIAL_DESCRIPTION, MATERIAL_PARAMETERS, MAX_COLUMNS, MAX_OFFSET, PREVIEW_CHARS,
                          TABLE_MODES, WINDOW_PROPERTIES, ReadError)
from .audit_tables import profile_column, schema, selected_rows

# Only verified references can supply these two internal fields. They are never model parameters.
_PREVIEW_PARAMETERS = {
    "properties": {**MATERIAL_PARAMETERS["properties"], "source": {"type": "string"}, "event_id": {"type": "integer"}},
    "required": ["asset"],
}


def material_tools(root: Path) -> list[dict]:
    versions = Path(root) / "workspace_versions"
    if versions.is_symlink():
        raise ValueError("Unsafe material directory.")
    if not versions.is_dir() or not any(workspace_versions(Path(root)).values()):
        return []
    return [{"type": "function", "function": {
        "name": "read_material",
        "description": MATERIAL_DESCRIPTION,
        "parameters": MATERIAL_PARAMETERS,
    }}]


def _value(result, value, *, clip=True):
    if value is None or type(value) in (int, bool) or isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, bytes):
        result["truncated"] = True
        return f"<{len(value)} bytes>"
    text = str(value)
    if clip and len(text) > 256:
        result["truncated"] = True
        return text[:255] + "…"
    return text


def _cell_page(result, columns, rows):
    """One addressed scalar. Use a separate cursor so clipping never loses a character."""
    start = result["cell_offset"]
    result.update(columns=[], rows=[], limit=1, next_cell_offset=None)
    if columns:
        result["columns"] = [_value(result, columns[0])]
    row = next(iter(rows), ())
    if row:
        value = _value(result, row[0], clip=False)
        if isinstance(value, str) and not isinstance(row[0], bytes):
            text = value
            value = text[start:start + 1024]
            # A JSON escape can expand one character into six.
            result["rows"] = [[value]]
            while value and _size(result) > PREVIEW_CHARS - 16:
                value = value[:len(value) // 2]
                result["rows"] = [[value]]
            if start + len(value) < len(text):
                if not value or start + len(value) > WINDOW_PROPERTIES["cell_offset"]["maximum"]:
                    raise ReadError("invalid_window")
                result.update(truncated=True, next_cell_offset=start + len(value))
        elif start:
            raise InvalidArguments([dict(code="argument_not_applicable", argument="cell_offset",
                                         constraint="nonzero_requires_text_cell")])
        result["rows"] = [[value]]
    return result


def _size(result):
    return len(json.dumps(result, ensure_ascii=False, allow_nan=False))


def _page(result, columns, rows, *, tabular=True, projected=False, positioned=False, declared=None):
    """Page logical records. SQL may push offsets and counts down into the database."""
    limit, offset = result["limit"], result["offset"]
    mode = result.get("mode", "page")
    start = result.get("column_offset", 0)
    result.update(columns=[], rows=[], next_offset=None, next_column_offset=None, truncated=False)
    if mode == "schema":
        return schema(result, columns, rows, declared)
    if mode == "profile":
        return profile_column(result, columns, rows)
    if mode == "count":
        if "total_rows" not in result:
            result["total_rows"] = sum(1 for _ in rows)
        return result
    if mode == "page" and not positioned:
        rows = islice(rows, offset, None)
    if tabular:
        result["column_offset"] = start
    selected = mode in ("sample", "filter")
    if selected:
        # Select against the full source before projecting a display window.
        result["row_offsets"] = []
        rows = selected_rows(result, columns, rows)
    # Some readers can push the column window down into the parser.
    if not projected:
        columns = columns[start:start + MAX_COLUMNS + 1]
        if not selected:
            rows = (row[start:start + MAX_COLUMNS + 1] for row in rows)
    if "cell_offset" in result:
        return _cell_page(result, columns, rows)

    if mode == "tail":
        # Keep only the requested suffix. Fit from the end so even a very wide
        # table returns its final row, then restore the original record order.
        tail = deque(maxlen=limit)
        count = 0
        for count, row in enumerate(rows, 1):
            tail.append(row)
        offset = result.setdefault("total_rows", count)
        result["offset"] = offset  # reserve enough space for the final coordinate
        rows = reversed(tail)

    width = MAX_COLUMNS
    for column in columns:
        result["columns"].append(_value(result, column))
        if len(result["columns"]) > MAX_COLUMNS or _size(result["columns"]) > PREVIEW_CHARS // 3:
            result["columns"].pop()
            width = len(result["columns"])
            break
    more_columns = len(columns) > width
    for row in rows:
        count = len(result["rows"])
        if selected:
            position, row = row
            row = row[start:start + MAX_COLUMNS + 1]
        else:
            position = offset + count
        if count == limit:
            result["next_offset"] = position
            break
        if selected:
            result["row_offsets"].append(position)
        clipped = result["truncated"]
        values = [_value(result, v) for v in row[:width]]
        result["rows"].append(values)
        if _size(result) > PREVIEW_CHARS - 16:
            if count:
                result["rows"].pop()
                if selected:
                    result["row_offsets"].pop()
                if mode == "sample":
                    result["truncated"] = True
                else:
                    result.update(next_offset=position, truncated=clipped)
                break
            # A single wide row must still advance the column cursor.
            while values and _size(result) > PREVIEW_CHARS - 16:
                values.pop()
            if not values:
                raise ReadError("invalid_window")
            width = len(values)
            del result["columns"][width:]
        more_columns |= len(row) > width
    if mode == "tail":
        result["rows"].reverse()
        result["offset"] = offset - len(result["rows"])
        result["next_offset"] = None
        if len(result["rows"]) < min(limit, offset):
            result["truncated"] = True
    if more_columns:
        result["truncated"] = True
        if width and start + width <= MAX_OFFSET:
            result["next_column_offset"] = start + width
    if result["next_offset"] is not None and result["next_offset"] > MAX_OFFSET:
        result.update(next_offset=None, truncated=True)
    return result


def _sqlite(path, result, table):
    if result["format"] == "zip" and "database_format" not in result:
        connection, member = open_sqlite_archive(path)
        result.update(member)
    else:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
    with closing(connection) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8 * 1024 * 1024)
        deadline = time.monotonic() + 5
        db.set_progress_handler(lambda: time.monotonic() > deadline, 5000)
        # A view has no root page. Keep the root-page check for physical tables
        # so the addition of views does not also expose virtual tables.
        objects = (" FROM sqlite_master WHERE (type='view' OR (type='table' AND rootpage>0)) "
                   "AND name NOT GLOB 'sqlite_*'")
        names = "SELECT name" + objects
        if table is not None:
            match = db.execute("SELECT type" + objects + " AND name=?", (table,)).fetchone()
            if not match:
                raise ReadError("unknown_name")
            result["object_type"] = match[0]
        if result.get("object_type") == "view":
            # Apply the same visibility boundary to indirect and nested reads.
            visible = {name for name, in db.execute(names)}

            def authorize(action, name, column, database, source):
                if action == sqlite3.SQLITE_READ:
                    # SQLite may report no database for a count(*) read of a
                    # view with no selected columns. Still check its exact name.
                    count_read = database is None and column == ""
                    if name not in visible or (database != "main" and not count_read):
                        return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(authorize)
        if table is None:
            source, query = objects, names + " ORDER BY name"
        else:
            source = ' FROM "' + table.replace('"', '""') + '"'
            query = "SELECT *" + source
        if result.get("mode") in TABLE_MODES:
            # Resolve the object through the same authorization checks as a page,
            # even when inspecting only its schema. Never execute model-supplied SQL.
            structure = result["mode"] == "schema"
            rows = db.execute(query + (" LIMIT 0" if structure else ""))
            columns = [c[0] for c in rows.description]
            declared = None
            if structure:
                declared = [
                    {"type": col[2] or "unknown", "not_null": bool(col[3]),
                     "primary_key_position": col[5] or None}
                    for col in db.execute('PRAGMA table_xinfo("' + table.replace('"', '""') + '")')
                    if col[6] != 1
                ]
                if len(declared) != len(columns):
                    raise ReadError("database_error")
            return _page(result, columns, rows, declared=declared)
        if result.get("mode") in ("count", "tail"):
            result["total_rows"] = db.execute("SELECT count(*)" + source).fetchone()[0]
            if result["mode"] == "count":
                return _page(result, [], [], tabular=table is not None)
            result["offset"] = max(0, result["total_rows"] - result["limit"])
        rows = db.execute(query + " LIMIT ? OFFSET ?", (result["limit"] + 1, result["offset"]))
        columns = ["table"] if table is None else [c[0] for c in rows.description]
        return _page(result, columns, rows, tabular=table is not None, positioned=True)


def _xlsx(path, result, sheet):
    from openpyxl import load_workbook
    with ZipFile(path) as archive:
        if sum(f.file_size for f in archive.infolist()) > 128 * 1024 * 1024:
            raise ValueError("Workbook exceeds the preview budget.")
    with path.open("rb") as stream, closing(load_workbook(
            stream, read_only=True, data_only=True, keep_links=False)) as book:
        if sheet is None:
            return _sheets(result, book.sheetnames)
        if sheet not in book.sheetnames:
            raise ReadError("unknown_name")
        ws = book[sheet]
        if ws.max_column is None or result.get("mode") in TABLE_MODES:
            # Without declared dimensions, a forced max_col creates phantom
            # blank columns. Let the reader return each actual row width.
            rows = ws.iter_rows(values_only=True)
            return _page(result, next(rows, ()), rows)
        start = result.get("column_offset", 0)
        end = min(ws.max_column, start + MAX_COLUMNS + 1)
        if start >= end:
            return _page(result, [], [])
        rows = ws.iter_rows(values_only=True, min_col=start + 1, max_col=end)
        return _page(result, next(rows, ()), rows, projected=True)


def _sheets(result, names):
    return _page(result, ["sheet"], ([s] for s in names), tabular=False)


def _xls(path, result, sheet):
    """Legacy binary Excel only. Never pass host paths or execute workbook code."""
    from python_calamine import CalamineWorkbook
    if result["bytes"] > 32 * 1024 * 1024:
        raise ReadError("workbook_error")
    with path.open("rb") as stream, CalamineWorkbook.from_filelike(stream) as book:
        if sheet is None:
            return _sheets(result, book.sheet_names)
        if sheet not in book.sheet_names:
            raise ReadError("unknown_name")
        ws = book.get_sheet_by_name(sheet)
        if not ws.height or not ws.width:
            return _page(result, [], [])
        # Calamine includes leading blank rows but starts each row at the
        # first populated column. Keep offsets relative to column A.
        padding = [""] * ws.start[1]
        rows = (padding + row for row in ws.iter_rows())
        return _page(result, next(rows, ()), rows)


def _csv_records(stream, delimiter):
    # Bound one logical record, not the distance from the beginning of the file.
    def lines():
        nonlocal size
        while line := stream.readline(512 * 1024 + 1):
            size += len(line)
            if size > 32 * 1024 * 1024 or len(line) > 512 * 1024:
                raise ReadError("delimited_error")
            yield line

    size = 0
    for record in csv.reader(lines(), delimiter=delimiter):
        size = 0
        yield record


def _text(path, result):
    encoding = result.get("encoding", "utf-8-sig")
    fmt = result["format"]
    view = result.get("view", fmt if fmt in ("csv", "tsv") else "text")
    with path.open("r", encoding=encoding, newline="") as stream:
        if view == "text":
            lines = iter(lambda: stream.readline(256), "")
            return _page(result, ["text"], ([s.rstrip("\r\n")] for s in lines),
                         tabular=False)
        if view == "csv" and "view" not in result:
            # A .csv suffix may label a tab-separated file. Keep the on-disk
            # format and expose the parsing choice. An explicit view wins.
            header = stream.readline(512 * 1024 + 1)
            stream.seek(0)
            if "\t" in header and "," not in header and '"' not in header:
                view = "tsv"
        result["view"] = view
        rows = _csv_records(stream, delimiter="," if view == "csv" else "\t")
        return _page(result, next(rows, ()), rows)


def _docx(path, result):
    """Only main-body text. No extraction to disk or traversal of relationships."""
    from xml.etree import ElementTree as ET

    class BodyReader(ET.TreeBuilder):
        def doctype(self, name, pubid, system):
            raise ReadError("unsupported_file")

    with ZipFile(path) as book:
        entries = [entry for entry in book.infolist() if entry.filename == "word/document.xml"]
        if len(entries) != 1 or entries[0].file_size > 8 * 1024 * 1024:
            raise ReadError("unsupported_file")
        root = ET.fromstring(book.read(entries[0]), parser=ET.XMLParser(target=BodyReader()))
    w = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    body = root.find(w + "body")
    if body is None:
        raise ReadError("unsupported_file")

    def lines():
        for paragraph in body.iter(w + "p"):
            text = "".join(node.text or "" for node in paragraph.iter(w + "t"))
            for i in range(0, len(text), 256):
                yield [text[i:i + 256]]

    result["view"] = "body_text"
    return _page(result, ["text"], lines(), tabular=False)


def _render(path, result):
    fmt = result["format"]
    table = result.get("table_or_sheet")
    with path.open("rb") as stream:
        signature = stream.read(16)
    sqlite = signature == b"SQLite format 3\x00"
    database = sqlite or fmt in ("sqlite", "sqlite3", "db", "zip")
    validate_file_options(result, database=database)
    if database:
        if sqlite and fmt not in ("sqlite", "sqlite3", "db"):
            result["database_format"] = "sqlite"
        try:
            return _sqlite(path, result, table)
        except sqlite3.Error:
            raise ReadError("database_error") from None
    if fmt in ("xlsx", "xls"):
        # Excel files in historical snapshots can have the wrong suffix.
        binary = signature.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        result["workbook_format"] = "xls" if binary else "xlsx"
        try:
            return (_xls if binary else _xlsx)(path, result, table)
        except ReadError:
            raise
        except Exception:
            raise ReadError("workbook_error") from None
    if fmt == "parquet":
        import pyarrow.parquet as pq
        with path.open("rb") as stream:
            data = pq.ParquetFile(stream)
            if result.get("mode") in TABLE_MODES:
                declared = [{"type": str(f.type), "not_null": not f.nullable} for f in data.schema_arrow]
                batches = data.iter_batches(batch_size=256, use_threads=False)
                # Read columns by index to preserve duplicate field names.
                rows = (row for batch in batches for row in zip(*(c.to_pylist() for c in batch.columns)))
                return _page(result, data.schema_arrow.names, rows, declared=declared)
            if result.get("mode") == "count":
                result["total_rows"] = data.metadata.num_rows
                return _page(result, [], [])
            start = result.get("column_offset", 0)
            columns = data.schema_arrow.names[start:start + MAX_COLUMNS + 1]
            if not columns:
                return _page(result, [], [])
            batches = data.iter_batches(batch_size=result["limit"] + 1, columns=columns, use_threads=False)
            rows = ([row[k] for k in columns] for b in batches for row in b.to_pylist())
            return _page(result, columns, rows, projected=True)
    if fmt == "docx":
        return _docx(path, result)
    if fmt == "png":
        from PIL import Image
        with Image.open(path, formats=["PNG"]) as image:
            result["view"] = "metadata_only"
            return _page(result, ["width", "height", "mode"],
                         [[image.width, image.height, image.mode]], tabular=False)
    if b"\0" in signature and result.get("encoding") != "utf-16":
        raise ReadError("unsupported_file")
    try:
        return _text(path, result)
    except UnicodeError:
        raise ReadError("decode_error") from None
    except csv.Error:
        raise ReadError("delimited_error") from None


def preview_file(path: Path, arguments: dict, item: dict) -> dict:
    """Render an already verified file. Caller must authorize the path and verify its hash."""
    validate_arguments(arguments, _PREVIEW_PARAMETERS)
    fmt = Path(arguments["asset"]).suffix.lower().lstrip(".")
    result = _render(path, {"offset": 0, "limit": 10, **arguments, "sha256": item["sha256"],
                            "bytes": item["bytes"], "format": fmt})
    if _size(result) > PREVIEW_CHARS:
        raise ReadError("invalid_window")
    return result


def read_material(root: Path, arguments: dict) -> dict:
    """Never search the live workspace or resolve a caller-provided path."""
    validate_arguments(arguments, MATERIAL_PARAMETERS)
    root = Path(root)
    try:
        manifest = workspace_versions(root)[arguments["workspace_ref"]]
        item = next(row for row in manifest if row["name"] == arguments["asset"])
        return preview_file(verified_material(root, item), arguments, item)
    except ReadError:
        raise
    except Exception:
        # Backend exceptions may contain absolute host paths or unrelated parser details.
        raise ValueError("Unavailable material, invalid request or unsupported format.") from None

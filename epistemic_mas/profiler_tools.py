#!/usr/bin/env python3
"""Five structured read-only data profiling tools for `Analyst`.

Physically prevents `Analyst` from running arbitrary multi-table JOIN/GROUP BY
aggregations to compute final deliverables, while giving full visibility into:
  1. `list_assets()`
  2. `inspect_schema(asset, table_or_sheet="")`
  3. `sample_rows(asset, table_or_sheet="", n=5)`
  4. `profile_column(asset, column, table_or_sheet="", top_k=15)`
  5. `check_join_key(left_asset, left_column, right_asset, right_column, left_table="", right_table="")`
Plus `report_findings(report)` to conclude the investigation turn.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import date, time as datetime_time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .sqlite_archive import open_sqlite_archive


def __getattr__(name: str):
    # Keep legacy imports working without loading today's registry during replay.
    if name == "ANALYST_TOOL_SCHEMAS":
        from .tool_contracts import load_contracts, tool_schemas
        return tool_schemas(load_contracts(), "analyst")
    raise AttributeError(name)


def _clean_scalar(val: Any) -> Any:
    if val is None or val is pd.NA or val is pd.NaT:
        return None
    if isinstance(val, (np.generic,)):
        val = val.item()
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        return None if math.isnan(val) else str(val)
    if isinstance(val, (date, datetime_time)):
        return val.isoformat()
    if isinstance(val, np.ndarray):
        return _clean_scalar(val.tolist())
    if isinstance(val, (list, tuple)):
        return [_clean_scalar(item) for item in val]
    if isinstance(val, dict):
        return {str(key): _clean_scalar(item) for key, item in val.items()}
    if isinstance(val, bytes):
        return f"<bytes:{len(val)}>"
    if val is not None and not isinstance(val, (bool, int, float, str)):
        val = str(val)  # Decimal, timedeltas and other extension scalars.
    if isinstance(val, str) and len(val) > 300:
        return val[:300] + "...<truncated>"
    return val


def _quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


class ReadOnlyDataProfiler:
    """Executes the 5 structured read-only profiling tools on `data_dir`."""

    def __init__(self, data_dir: Path, *, sqlite_zip: bool = True,
                 on_archive: Callable[[str, dict], None] | None = None) -> None:
        if Path(data_dir).is_symlink() or not Path(data_dir).is_dir():
            raise ValueError("Expected a regular data directory.")
        self.data_dir = Path(data_dir).resolve(strict=True)
        self.sqlite_zip = sqlite_zip
        self.on_archive = on_archive
        self._archive: tuple[tuple, sqlite3.Connection, dict] | None = None
        self._df_cache: dict[tuple[str, str], tuple[tuple[int, ...], pd.DataFrame]] = {}

    def _is_asset(self, path: Path) -> bool:
        # Staging creates individual regular files. A later link is never an asset.
        if self.data_dir.is_symlink() or path.is_symlink() or not path.is_file():
            return False
        return path.resolve() == path and path.stat().st_nlink == 1

    def _assets(self) -> list[Path]:
        if self.data_dir.is_symlink():
            raise ValueError("The data directory changed.")
        return sorted(p for p in self.data_dir.rglob("*") if self._is_asset(p))

    def _resolve_asset(self, asset: str) -> Path:
        relative = Path(asset)
        if not asset or relative.is_absolute() or ".." in relative.parts or "\x00" in asset:
            raise ValueError(f"Invalid asset name: {asset!r}")
        p = self.data_dir / relative
        if not self._is_asset(p):
            available = [x.relative_to(self.data_dir).as_posix() for x in self._assets()]
            raise ValueError(f"Asset {asset!r} not found. Available assets: {available}")
        return p

    def _is_sqlite(self, path: Path) -> bool:
        ext = path.suffix.lower()
        return ext in {".sqlite", ".db", ".sqlite3"} or (self.sqlite_zip and ext == ".zip")

    def close(self) -> None:
        """Release the single cached image when the assignment ends."""
        if self._archive is not None:
            self._archive[1].close()
            self._archive = None

    @contextmanager
    def _sqlite_source(self, path: Path) -> Iterator[tuple[sqlite3.Connection, dict]]:
        if path.suffix.lower() != ".zip":
            with closing(self._sqlite_conn(path)) as conn:
                yield conn, {}
            return
        # Keep one image at most. A replacement or an in-place edit invalidates it.
        st = path.stat()
        key = (path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        if self._archive is None or self._archive[0] != key:
            self.close()
            conn, member = open_sqlite_archive(path)
            self._archive = key, conn, member
        _, conn, member = self._archive
        if self.on_archive is not None:
            self.on_archive(path.relative_to(self.data_dir).as_posix(), dict(member))
        deadline = time.monotonic() + 12.0
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 25000)
        try:
            yield conn, member
        finally:
            conn.set_progress_handler(None, 0)

    def _sqlite_conn(self, path: Path, max_seconds: float = 12.0) -> sqlite3.Connection:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=10.0)
        conn.execute("PRAGMA trusted_schema=OFF")
        conn.execute("PRAGMA query_only=ON")
        deadline = time.monotonic() + max_seconds
        conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 25000)
        return conn

    def _sqlite_tables(self, conn: sqlite3.Connection) -> list[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [r[0] for r in rows]

    def _load_tabular_df(self, path: Path, table_or_sheet: str = "") -> pd.DataFrame:
        key = (path.relative_to(self.data_dir).as_posix(), table_or_sheet or "")
        stat = path.stat()
        signature = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        cached = self._df_cache.get(key)
        if cached is not None and cached[0] == signature:
            return cached[1]
        ext = path.suffix.lower()
        if ext in {".csv", ".txt"}:
            try:
                df = pd.read_csv(path, low_memory=False)
            except UnicodeDecodeError:
                df = pd.read_csv(path, encoding="latin1", low_memory=False)
        elif ext == ".tsv":
            df = pd.read_csv(path, sep="\t", low_memory=False)
        elif ext == ".parquet":
            df = pd.read_parquet(path)
        elif ext in {".xlsx", ".xls"}:
            df = pd.read_excel(path, sheet_name=table_or_sheet or 0)
        elif ext == ".jsonl":
            df = pd.read_json(path, lines=True)
        elif ext == ".json":
            raw = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, list):
                df = pd.DataFrame(raw)
            elif isinstance(raw, dict):
                if table_or_sheet and table_or_sheet in raw and isinstance(raw[table_or_sheet], list):
                    df = pd.DataFrame(raw[table_or_sheet])
                else:
                    try:
                        df = pd.DataFrame(raw)
                    except ValueError:
                        df = pd.DataFrame([raw])
            else:
                df = pd.DataFrame([{"value": raw}])
        else:
            raise ValueError(f"Unsupported tabular asset format: {path.name}")
        if cached is not None or len(self._df_cache) < 16:
            self._df_cache[key] = signature, df
        return df

    def execute(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "list_assets":
            return self.list_assets()
        if tool_name == "inspect_schema":
            return self.inspect_schema(
                asset=str(args.get("asset", "")),
                table_or_sheet=str(args.get("table_or_sheet", "") or ""),
            )
        if tool_name == "sample_rows":
            return self.sample_rows(
                asset=str(args.get("asset", "")),
                table_or_sheet=str(args.get("table_or_sheet", "") or ""),
                n=int(args.get("n", 5) or 5),
            )
        if tool_name == "profile_column":
            return self.profile_column(
                asset=str(args.get("asset", "")),
                column=str(args.get("column", "")),
                table_or_sheet=str(args.get("table_or_sheet", "") or ""),
                top_k=int(args.get("top_k", 15) or 15),
            )
        if tool_name == "check_join_key":
            return self.check_join_key(
                left_asset=str(args.get("left_asset", "")),
                left_column=str(args.get("left_column", "")),
                right_asset=str(args.get("right_asset", "")),
                right_column=str(args.get("right_column", "")),
                left_table=str(args.get("left_table", "") or ""),
                right_table=str(args.get("right_table", "") or ""),
            )
        raise ValueError(f"Unknown profiler tool: {tool_name}")

    @staticmethod
    def _inventory_row_count(rows: int) -> int:
        return int(rows)

    def _sqlite_inventory(self, path: Path) -> dict:
        with self._sqlite_source(path) as (conn, member):
            tables = []
            meta_rows = conn.execute(
                "SELECT type, name FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            for obj_type, tname in meta_rows:
                cols = conn.execute(f"PRAGMA table_info({_quote_ident(tname)})").fetchall()
                if obj_type == "view":
                    tables.append({"table": tname, "object_type": "view", "row_count": None, "column_count": len(cols)})
                else:
                    rc = conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(tname)}").fetchone()[0]
                    tables.append({"table": tname, "row_count": self._inventory_row_count(rc), "column_count": len(cols)})
            return {**member, "tables": tables}

    def list_assets(self) -> dict[str, Any]:
        assets_info: list[dict[str, Any]] = []
        for p in self._assets():
            rel = p.relative_to(self.data_dir).as_posix()
            size = p.stat().st_size
            if self._is_sqlite(p):
                try:
                    info = self._sqlite_inventory(p)
                except (ValueError, sqlite3.Error) as exc:
                    if p.suffix.lower() != ".zip":
                        raise
                    assets_info.append({"asset": rel, "kind": "raw_file", "bytes": size, "note": str(exc)[:120]})
                    continue
                assets_info.append({"asset": rel, "kind": "sqlite", "bytes": size, **info})
            elif p.suffix.lower() in {".xlsx", ".xls"}:
                sheets = []
                with pd.ExcelFile(p) as xl:
                    for sh in xl.sheet_names:
                        df = self._load_tabular_df(p, sh)
                        sheets.append({"sheet": sh, "row_count": self._inventory_row_count(len(df)), "column_count": int(len(df.columns))})
                assets_info.append({"asset": rel, "kind": "excel", "bytes": size, "sheets": sheets})
            else:
                try:
                    df = self._load_tabular_df(p)
                    assets_info.append({
                        "asset": rel,
                        "kind": p.suffix.lower().lstrip(".") or "file",
                        "bytes": size,
                        "row_count": self._inventory_row_count(len(df)),
                        "column_count": int(len(df.columns)),
                    })
                except Exception as exc:
                    assets_info.append({"asset": rel, "kind": "raw_file", "bytes": size, "note": str(exc)[:120]})
        return {"ok": True, "assets": assets_info}

    @staticmethod
    def _schema_unique(distinct: int, non_null: int, total: int) -> bool:
        return distinct == non_null and non_null > 0

    def inspect_schema(self, asset: str, table_or_sheet: str = "") -> dict[str, Any]:
        p = self._resolve_asset(asset)
        if self._is_sqlite(p):
            with self._sqlite_source(p) as (conn, member):
                tables = self._sqlite_tables(conn)
                if not table_or_sheet:
                    return {"ok": True, "asset": asset, **member, "requires_table_name": True, "available_tables": tables}
                matched = next((t for t in tables if t.lower() == table_or_sheet.lower()), None)
                if not matched:
                    raise ValueError(f"Table {table_or_sheet!r} not in {tables}")
                meta_row = conn.execute(
                    "SELECT type, sql FROM sqlite_master WHERE name = ?",
                    (matched,),
                ).fetchone()
                pragma_cols = conn.execute(f"PRAGMA table_info({_quote_ident(matched)})").fetchall()
                if meta_row and meta_row[0] == "view":
                    return {
                        "ok": True,
                        "asset": asset, **member,
                        "table": matched,
                        "object_type": "view",
                        "view_definition_sql": meta_row[1],
                        "columns": [
                            {"column": cname, "declared_type": ctype or "ANY", "primary_key_flag": bool(pk)}
                            for cid, cname, ctype, notnull, dflt, pk in pragma_cols
                        ],
                    }
                total_rows = int(conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(matched)}").fetchone()[0])
                fks = conn.execute(f"PRAGMA foreign_key_list({_quote_ident(matched)})").fetchall()
                col_summaries = []
                for cid, cname, ctype, notnull, dflt, pk in pragma_cols:
                    qcol = _quote_ident(cname)
                    qtbl = _quote_ident(matched)
                    nn, dist = conn.execute(
                        f"SELECT COUNT({qcol}), COUNT(DISTINCT {qcol}) FROM {qtbl}"
                    ).fetchone()
                    nn, dist = int(nn), int(dist)
                    nulls = total_rows - nn
                    col_summaries.append({
                        "column": cname,
                        "declared_type": ctype or "ANY",
                        "primary_key_flag": bool(pk),
                        "non_null_count": nn,
                        "null_count": nulls,
                        "null_rate": round(nulls / total_rows, 4) if total_rows > 0 else 0.0,
                        "distinct_non_null": dist,
                        "is_unique_non_null": self._schema_unique(dist, nn, total_rows),
                    })
                fk_list = [{"from": r[3], "to_table": r[2], "to_column": r[4]} for r in fks]
                return {
                    "ok": True,
                    "asset": asset, **member,
                    "table": matched,
                    "row_count": total_rows,
                    "columns": col_summaries,
                    "foreign_keys": fk_list,
                }
        df = self._load_tabular_df(p, table_or_sheet)
        total_rows = int(len(df))
        cols_out = []
        for col in df.columns:
            s = df[col]
            nn = int(s.notna().sum())
            nulls = total_rows - nn
            try:
                dist = int(s.nunique(dropna=True))
            except TypeError:
                dist = int(s.dropna().astype(str).nunique())
            cols_out.append({
                "column": str(col),
                "dtype": str(s.dtype),
                "non_null_count": nn,
                "null_count": nulls,
                "null_rate": round(nulls / total_rows, 4) if total_rows > 0 else 0.0,
                "distinct_non_null": dist,
                "is_unique_non_null": self._schema_unique(dist, nn, total_rows),
            })
        return {
            "ok": True,
            "asset": asset,
            "sheet": table_or_sheet or None,
            "row_count": total_rows,
            "columns": cols_out,
        }

    _sample_offset = 0

    def sample_rows(self, asset: str, table_or_sheet: str = "", n: int = 5) -> dict[str, Any]:
        n = max(1, min(int(n), 10))
        p = self._resolve_asset(asset)
        if self._is_sqlite(p):
            with self._sqlite_source(p) as (conn, member):
                tables = self._sqlite_tables(conn)
                matched = next((t for t in tables if t.lower() == table_or_sheet.lower()), None)
                if not matched:
                    raise ValueError(f"Specify `table_or_sheet` from {tables}")
                cur = conn.execute(f"SELECT * FROM {_quote_ident(matched)} LIMIT ? OFFSET ?", (n, self._sample_offset))
                colnames = [d[0] for d in cur.description]
                rows = [{colnames[i]: _clean_scalar(v) for i, v in enumerate(r)} for r in cur.fetchall()]
                return {"ok": True, "asset": asset, **member, "table": matched, "sample_count": len(rows), "rows": rows}
        df = self._load_tabular_df(p, table_or_sheet)
        sub = df.iloc[self._sample_offset:self._sample_offset + n]
        rows = [{str(k): _clean_scalar(v) for k, v in rec.items()} for rec in sub.to_dict(orient="records")]
        return {"ok": True, "asset": asset, "sheet": table_or_sheet or None, "sample_count": len(rows), "rows": rows}

    @staticmethod
    def _profile_distinct(values: pd.Series) -> int:
        return int(values.nunique(dropna=True))

    @staticmethod
    def _profile_distinct_sql(quoted_column: str) -> str:
        return f"COUNT(DISTINCT {quoted_column})"

    def profile_column(self, asset: str, column: str, table_or_sheet: str = "", top_k: int = 15) -> dict[str, Any]:
        top_k = max(1, min(int(top_k), 25))
        p = self._resolve_asset(asset)
        if self._is_sqlite(p):
            with self._sqlite_source(p) as (conn, member):
                tables = self._sqlite_tables(conn)
                matched_t = next((t for t in tables if t.lower() == table_or_sheet.lower()), None)
                if not matched_t:
                    raise ValueError(f"Specify `table_or_sheet` from {tables}")
                pcols = [r[1] for r in conn.execute(f"PRAGMA table_info({_quote_ident(matched_t)})").fetchall()]
                matched_c = next((c for c in pcols if c.lower() == column.lower()), None)
                if not matched_c:
                    raise ValueError(f"Column {column!r} not found in {matched_t}. Columns: {pcols}")
                qt, qc = _quote_ident(matched_t), _quote_ident(matched_c)
                total = int(conn.execute(f"SELECT COUNT(*) FROM {qt}").fetchone()[0])
                nn, dist = conn.execute(f"SELECT COUNT({qc}), {self._profile_distinct_sql(qc)} FROM {qt}").fetchone()
                freq_rows = conn.execute(
                    f"SELECT {qc}, COUNT(*) AS cnt FROM {qt} WHERE {qc} IS NOT NULL GROUP BY {qc} ORDER BY cnt DESC LIMIT {top_k}"
                ).fetchall()
                top_vals = [{"value": _clean_scalar(r[0]), "count": int(r[1])} for r in freq_rows]
                # Check if numeric stats apply
                num_stats = None
                num_check = conn.execute(
                    f"SELECT COUNT(*), MIN(CAST({qc} AS REAL)), MAX(CAST({qc} AS REAL)), AVG(CAST({qc} AS REAL)), "
                    f"SUM(CASE WHEN CAST({qc} AS REAL) = 0 THEN 1 ELSE 0 END), "
                    f"SUM(CASE WHEN CAST({qc} AS REAL) < 0 THEN 1 ELSE 0 END) "
                    f"FROM {qt} WHERE {qc} IS NOT NULL AND typeof({qc}) IN ('integer', 'real')"
                ).fetchone()
                if num_check and num_check[0] and int(num_check[0]) > 0:
                    num_stats = {
                        "numeric_count": int(num_check[0]),
                        "min": _clean_scalar(num_check[1]),
                        "max": _clean_scalar(num_check[2]),
                        "mean": _clean_scalar(round(float(num_check[3]), 6)) if num_check[3] is not None else None,
                        "zero_count": int(num_check[4] or 0),
                        "negative_count": int(num_check[5] or 0),
                    }
                return {
                    "ok": True,
                    "asset": asset, **member,
                    "table": matched_t,
                    "column": matched_c,
                    "total_rows": total,
                    "non_null_count": int(nn),
                    "null_count": total - int(nn),
                    "distinct_non_null": int(dist),
                    "top_values": top_vals,
                    "numeric_summary": num_stats,
                }

        df = self._load_tabular_df(p, table_or_sheet)
        matched_c = next((c for c in df.columns if str(c).lower() == column.lower()), None)
        if matched_c is None:
            raise ValueError(f"Column {column!r} not in {[str(c) for c in df.columns]}")
        s = df[matched_c]
        total = int(len(s))
        nn = int(s.notna().sum())
        try:
            vc = s.dropna().value_counts().head(top_k)
            dist = self._profile_distinct(s)
        except TypeError:
            vc = s.dropna().astype(str).value_counts().head(top_k)
            dist = self._profile_distinct(s.dropna().astype(str))
        top_vals = [{"value": _clean_scalar(k), "count": int(v)} for k, v in vc.items()]
        num_stats = None
        if pd.api.types.is_numeric_dtype(s) and not pd.api.types.is_bool_dtype(s) and nn > 0:
            sn = pd.to_numeric(s.dropna(), errors="coerce").dropna()
            if len(sn) > 0:
                num_stats = {
                    "min": _clean_scalar(sn.min()),
                    "p25": _clean_scalar(sn.quantile(0.25)),
                    "median": _clean_scalar(sn.median()),
                    "mean": _clean_scalar(round(float(sn.mean()), 6)),
                    "p75": _clean_scalar(sn.quantile(0.75)),
                    "max": _clean_scalar(sn.max()),
                    "zero_count": int((sn == 0).sum()),
                    "negative_count": int((sn < 0).sum()),
                }
        return {
            "ok": True,
            "asset": asset,
            "sheet": table_or_sheet or None,
            "column": str(matched_c),
            "dtype": str(s.dtype),
            "total_rows": total,
            "non_null_count": nn,
            "null_count": total - nn,
            "distinct_non_null": dist,
            "top_values": top_vals,
            "numeric_summary": num_stats,
        }

    def _extract_key_series(self, asset: str, col: str, table: str = "") -> tuple[int, int, set[Any], dict]:
        """Return row counts, distinct keys and optional ZIP member identity."""
        p = self._resolve_asset(asset)
        if self._is_sqlite(p):
            with self._sqlite_source(p) as (conn, member):
                tables = self._sqlite_tables(conn)
                mt = next((t for t in tables if t.lower() == table.lower()), None)
                if not mt:
                    raise ValueError(f"Specify table from {tables} for {asset}")
                pcols = [r[1] for r in conn.execute(f"PRAGMA table_info({_quote_ident(mt)})").fetchall()]
                mc = next((c for c in pcols if c.lower() == col.lower()), None)
                if not mc:
                    raise ValueError(f"Column {col!r} not in {mt} ({pcols})")
                qt, qc = _quote_ident(mt), _quote_ident(mc)
                tot, nn = conn.execute(f"SELECT COUNT(*), COUNT({qc}) FROM {qt}").fetchone()
                vals = {r[0] for r in conn.execute(f"SELECT DISTINCT {qc} FROM {qt} WHERE {qc} IS NOT NULL LIMIT 250000").fetchall()}
                return int(tot), int(nn), vals, member
        df = self._load_tabular_df(p, table)
        mc = next((c for c in df.columns if str(c).lower() == col.lower()), None)
        if mc is None:
            raise ValueError(f"Column {col!r} not in {[str(c) for c in df.columns]}")
        s = df[mc]
        return int(len(s)), int(s.notna().sum()), set(s.dropna().tolist()), {}

    @staticmethod
    def _match_rate(overlap: int, distinct: int, non_null: int) -> float:
        return round(overlap / distinct, 4) if distinct > 0 else 0.0

    def check_join_key(
        self,
        left_asset: str,
        left_column: str,
        right_asset: str,
        right_column: str,
        left_table: str = "",
        right_table: str = "",
    ) -> dict[str, Any]:
        l_tot, l_nn, l_set, l_member = self._extract_key_series(left_asset, left_column, left_table)
        r_tot, r_nn, r_set, r_member = self._extract_key_series(right_asset, right_column, right_table)
        l_dist, r_dist = len(l_set), len(r_set)
        l_uniq = (l_dist == l_nn and l_nn > 0)
        r_uniq = (r_dist == r_nn and r_nn > 0)
        if l_uniq and r_uniq:
            rel = "1:1"
        elif l_uniq and not r_uniq:
            rel = "1:N"
        elif not l_uniq and r_uniq:
            rel = "N:1"
        else:
            rel = "N:M (duplicate keys on BOTH sides - join fan-out risk!)"
        overlap = len(l_set & r_set)
        return {
            "ok": True,
            "left": {"asset": left_asset, **l_member, "table": left_table or None, "column": left_column, "total_rows": l_tot, "non_null_keys": l_nn, "null_keys": l_tot - l_nn, "distinct_keys": l_dist, "is_unique": l_uniq},
            "right": {"asset": right_asset, **r_member, "table": right_table or None, "column": right_column, "total_rows": r_tot, "non_null_keys": r_nn, "null_keys": r_tot - r_nn, "distinct_keys": r_dist, "is_unique": r_uniq},
            "cardinality_relationship": rel,
            "overlap_distinct_keys": overlap,
            "left_distinct_match_rate": self._match_rate(overlap, l_dist, l_nn),
            "right_distinct_match_rate": self._match_rate(overlap, r_dist, r_nn),
        }

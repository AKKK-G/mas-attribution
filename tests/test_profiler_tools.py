"""Read-only analyst probes against independent, temporary public data."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pandas as pd

from epistemic_mas.profiler_tools import ReadOnlyDataProfiler
from epistemic_mas.sqlite_archive import open_sqlite_archive


class ProfilerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir()
        self.csv = self.data / "orders.csv"
        self.csv.write_text("customer,amount\n1,20\n1,5\n2,\n")
        self.db = self.data / "customers #1?.sqlite"
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("""
                CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT);
                INSERT INTO customers VALUES (1, 'Alex'), (2, 'Chris'), (3, NULL);
                CREATE VIEW names AS SELECT name FROM customers;
            """)
        self.profiler = ReadOnlyDataProfiler(self.data)
        self.addCleanup(self.profiler.close)

    def probe(self, tool, **args):
        result = self.profiler.execute(tool, args)
        self.assertTrue(result["ok"])
        json.dumps(result, allow_nan=False)
        return result

    def test_all_five_tools_on_csv_and_sqlite(self):
        before = {p.name: p.read_bytes() for p in self.data.iterdir()}
        assets = self.probe("list_assets")["assets"]
        self.assertEqual({a["asset"] for a in assets}, set(before))
        tables = self.probe("inspect_schema", asset=self.db.name)["available_tables"]
        self.assertEqual(tables, ["customers", "names"])
        customers = dict(asset=self.db.name, table_or_sheet="customers")
        self.assertEqual(self.probe("inspect_schema", **customers)["row_count"], 3)
        self.assertEqual(self.probe("inspect_schema", asset=self.csv.name)["columns"][1]["null_count"], 1)
        self.assertEqual(self.probe("sample_rows", **customers, n=1)["rows"], [{"id": 1, "name": "Alex"}])
        self.assertEqual(self.probe("sample_rows", asset=self.csv.name)["rows"][-1]["amount"], None)
        self.assertEqual(self.probe("profile_column", **customers, column="id")["numeric_summary"]["mean"], 2)
        self.assertEqual(self.probe("profile_column", asset=self.csv.name, column="amount")["numeric_summary"]["mean"], 12.5)
        join = self.probe("check_join_key", left_asset=self.csv.name, left_column="customer",
                          right_asset=self.db.name, right_table="customers", right_column="id")
        self.assertEqual(join["cardinality_relationship"], "N:1")
        self.assertEqual(join["overlap_distinct_keys"], 2)
        self.assertEqual({p.name: p.read_bytes() for p in self.data.iterdir()}, before)
        with closing(self.profiler._sqlite_conn(self.db)) as conn, self.assertRaises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE unexpected (id INT)")

    def test_zip_all_probes_share_one_verified_image_until_replaced(self):
        path = self.data / "bundle.zip"
        with ZipFile(path, "w") as z:
            z.write(self.db, "folder/customers.sqlite")
        original = path.read_bytes()
        expected = dict(archive_member="folder/customers.sqlite", member_bytes=self.db.stat().st_size,
                        member_sha256=hashlib.sha256(self.db.read_bytes()).hexdigest())
        with patch("epistemic_mas.profiler_tools.open_sqlite_archive", wraps=open_sqlite_archive) as opens:
            entry = next(a for a in self.probe("list_assets")["assets"] if a["asset"] == path.name)
            self.assertEqual(entry["kind"], "sqlite")
            self.assertEqual(entry["bytes"], len(original))
            args = dict(asset=path.name, table_or_sheet="customers")
            schema = self.probe("inspect_schema", **args)
            self.assertEqual(schema["row_count"], 3)
            view = self.probe("inspect_schema", asset=path.name, table_or_sheet="names")
            self.assertEqual(view["object_type"], "view")
            rows = self.probe("sample_rows", **args, n=1)
            self.assertEqual(rows["rows"][0]["name"], "Alex")
            profile = self.probe("profile_column", **args, column="id")
            self.assertEqual(profile["distinct_non_null"], 3)
            join = self.probe("check_join_key", left_asset=self.csv.name, left_column="customer",
                              right_asset=path.name, right_table="customers", right_column="id")
            self.assertEqual(join["overlap_distinct_keys"], 2)
            self.assertNotIn("archive_member", join["left"])
            for item in (entry, schema, view, rows, profile, join["right"]):
                self.assertEqual(item["asset"], path.name)
                self.assertEqual({k: item[k] for k in expected}, expected)
            opens.assert_called_once_with(path)
            self.assertEqual(path.read_bytes(), original)
            with closing(sqlite3.connect(self.db)) as c:
                c.executescript("UPDATE customers SET name='Changed' WHERE id=1;")
            with ZipFile(path, "w") as z:
                z.write(self.db, "replacement.db")
            changed = self.probe("sample_rows", **args, n=1)
            self.assertEqual(changed["rows"][0]["name"], "Changed")
            self.assertNotEqual(changed["member_sha256"], expected["member_sha256"])
            self.assertEqual(opens.call_count, 2)
        self.assertFalse((self.data / "folder").exists())

    def test_unsupported_zip_does_not_break_inventory_or_legacy_reads(self):
        path = self.data / "multi.zip"
        with ZipFile(path, "w") as z:
            z.write(self.db, "a.sqlite")
            z.write(self.db, "b.db")
        items = {a["asset"]: a for a in self.probe("list_assets")["assets"]}
        self.assertEqual(items[path.name]["kind"], "raw_file")
        self.assertEqual(items[self.csv.name]["row_count"], 3)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.profiler.inspect_schema(path.name)
        with ZipFile(path, "w") as z:
            z.write(self.db, "a.sqlite")
        legacy = ReadOnlyDataProfiler(self.data, sqlite_zip=False)
        with self.assertRaisesRegex(ValueError, "Unsupported tabular asset format"):
            legacy.inspect_schema(path.name)
        self.assertIn("customers", self.profiler.inspect_schema(path.name)["available_tables"])

    def test_no_access_to_links_or_paths_outside_staging(self):
        private = self.root / "private"
        private.mkdir()
        sensitive = private / "hidden.csv"
        sensitive.write_text("hidden\nNEVER_READ\n")
        (self.data / "file.csv").symlink_to(sensitive)
        (self.data / "internal.csv").symlink_to(self.csv)
        (self.data / "nested").symlink_to(private, target_is_directory=True)
        os.link(sensitive, self.data / "hard.csv")
        self.assertEqual({x["asset"] for x in self.probe("list_assets")["assets"]}, {self.csv.name, self.db.name})
        for asset in ("file.csv", "internal.csv", "nested/hidden.csv", "hard.csv",
                      "../private/hidden.csv", str(sensitive), str(self.csv)):
            with self.subTest(asset=asset), self.assertRaises(ValueError):
                self.profiler.execute("sample_rows", {"asset": asset})
        with self.assertRaises(ValueError):
            self.profiler.execute("run_sql", {"query": "SELECT 1"})

    def test_current_data_after_update_or_replacement(self):
        def first():
            return self.probe("sample_rows", asset=self.csv.name, n=1)["rows"][0]["amount"]
        self.assertEqual(first(), 20)
        self.csv.write_text(self.csv.read_text().replace("20", "99"))
        self.assertEqual(first(), 99)
        replacement = self.root / "replacement.csv"
        replacement.write_text(self.csv.read_text().replace("99", "11"))
        replacement.replace(self.csv)
        self.assertEqual(first(), 11)

    def test_parquet_observations_are_strict_json(self):
        path = self.data / "events.parquet"
        pd.DataFrame({"ts": [pd.Timestamp("2024-01-02"), pd.NaT],
                      "day": [date(2024, 1, 2), None], "price": [Decimal("8.08"), None],
                      "tags": [["a", "b"], []]}).to_parquet(path)
        rows = self.probe("sample_rows", asset=path.name)["rows"]
        self.assertIsNone(rows[1]["ts"])
        self.assertEqual(rows[0]["price"], "8.08")
        self.assertEqual(rows[0]["day"], "2024-01-02")
        self.assertEqual(rows[0]["tags"], ["a", "b"])
        self.probe("profile_column", asset=path.name, column="price")

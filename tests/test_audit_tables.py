"""Cross-format behavior of the four structured, read-only audit modes."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from zipfile import ZipFile

from research.audit_reads import PREVIEW_CHARS, ReadError
from research.materials import preview_file


class AuditTableTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.csv = self.root / "input.csv"
        self.csv.write_text('id,amount,label\n001,2,A\n2,,AB\n3,10,"C\nD"\n4,7,a\n5,10,A\n')

    def read(self, path, mode, **kwargs):
        raw = path.read_bytes()
        result = preview_file(path, dict(asset=path.name, mode=mode, **kwargs),
                              dict(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest()))
        self.assertLessEqual(len(json.dumps(result, allow_nan=False, ensure_ascii=False)), PREVIEW_CHARS)
        return result

    def test_filter_uses_source_coordinates_and_exact_comparisons(self):
        def offsets(name, op, **kwargs):
            return self.read(self.csv, "filter", column=name, op=op, **kwargs)["row_offsets"]

        self.assertEqual(offsets("id", "eq", value="001"), [0])
        self.assertEqual(offsets("id", "eq", value="1"), [])
        self.assertEqual(offsets("label", "contains", value="A"), [0, 1, 4])
        self.assertEqual(offsets("label", "ne", value="A"), [1, 2, 3])
        self.assertEqual(offsets("amount", "gt", value="7"), [2, 4])
        self.assertEqual(offsets("amount", "lt", value="10"), [0, 3])
        self.assertEqual(offsets("amount", "lte", value="2"), [0])
        self.assertEqual(offsets("amount", "not_null"), [0, 2, 3, 4])
        self.assertEqual(offsets("amount", "is_null"), [1])
        args = dict(column="amount", op="gte", value="7", limit=2, column_offset=2)
        first = self.read(self.csv, "filter", **args)
        self.assertEqual(first["rows"], [["C\nD"], ["a"]])
        self.assertEqual(first["row_offsets"], [2, 3])
        self.assertEqual(first["next_offset"], 4)
        last = self.read(self.csv, "filter", **args, offset=first["next_offset"])
        self.assertEqual(last["rows"], [["A"]])
        self.assertEqual(last["row_offsets"], [4])
        self.assertIsNone(last["next_offset"])

    def test_bounded_inference_and_whole_column_profile(self):
        self.csv.write_text('n,tag\n' + '1,x\n' * 1000 + '5,123\nNA,\n')
        schema = self.read(self.csv, "schema")
        self.assertEqual(schema["type_source"], "inferred")
        self.assertEqual(schema["inferred_from_rows"], 1000)
        self.assertEqual([f["type"] for f in schema["fields"]], ["integer", "text"])
        profile = self.read(self.csv, "profile", column="n", limit=1)["profile"]
        self.assertEqual(profile["total_rows"], 1002)
        self.assertEqual(profile["numeric_count"], 1001)
        self.assertEqual(profile["distinct_count"], 3)
        self.assertEqual(profile["max"], 5)
        self.assertEqual(profile["null_count"], 0)
        self.assertAlmostEqual(profile["mean"], 1005 / 1001)
        draw = self.read(self.csv, "sample", limit=8)
        self.assertEqual(draw["total_rows"], 1002)
        self.assertEqual(draw, self.read(self.csv, "sample", limit=8))
        self.assertNotEqual(draw["row_offsets"], self.read(self.csv, "sample", limit=8, seed=1)["row_offsets"])

    def test_wide_filter_and_sample_can_select_outside_the_preview(self):
        headers = [f"c{i}" for i in range(55)]
        self.csv.write_text(",".join(headers) + "\n" + "".join(
            ",".join([str(i)] + ["x" * 300] * 53 + [f"match{i}"]) + "\n" for i in range(25)))
        schema = self.read(self.csv, "schema")
        self.assertEqual(schema["next_column_offset"], 24)
        last = self.read(self.csv, "schema", column_offset=48)
        self.assertEqual(last["fields"][-1]["column_index"], 54)
        self.assertIsNone(last["next_column_offset"])
        draw = self.read(self.csv, "sample", seed=123, limit=25)
        self.assertTrue(draw["truncated"])
        self.assertEqual([int(row[0]) for row in draw["rows"]], draw["row_offsets"])
        final = self.read(self.csv, "sample", seed=123, limit=25, column_offset=54)
        self.assertEqual(final["row_offsets"][:len(draw["rows"])], draw["row_offsets"])
        self.assertEqual([row[0] for row in final["rows"]], [f"match{i}" for i in final["row_offsets"]])
        seen, offset = [], 0
        while offset is not None:
            page = self.read(self.csv, "filter", column="c54", op="contains", value="match",
                             offset=offset, limit=50)
            self.assertEqual([int(row[0]) for row in page["rows"]], page["row_offsets"])
            seen.extend(page["row_offsets"])
            offset = page["next_offset"]
            self.assertLessEqual(len(seen), 25)
        self.assertEqual(seen, list(range(25)))

    def test_formats_and_sqlite_object_boundaries(self):
        import openpyxl
        import pyarrow as pa
        import pyarrow.parquet as pq
        db = self.root / "data.db"
        con = sqlite3.connect(db)
        try:
            con.executescript("""
                CREATE TABLE "price""list" (id INTEGER PRIMARY KEY, amount REAL NOT NULL);
                INSERT INTO "price""list" VALUES (1, 2), (2, 4);
                CREATE VIEW valid AS SELECT * FROM "price""list";
                CREATE VIEW hidden AS SELECT name FROM sqlite_master;
            """)
        finally:
            con.close()
        archive = self.root / "input.zip"
        with ZipFile(archive, "w") as z:
            z.write(db, "nested/data.db")
        excel = self.root / "data.xlsx"
        book = openpyxl.Workbook()
        for row in [["id", "amount"], [1, 2], [2, 4]]:
            book.active.append(row)
        book.save(excel)
        book.close()
        parquet = self.root / "data.parquet"
        pq.write_table(pa.table({"id": [1, 2], "amount": [2, 4]}), parquet)
        tsv = self.root / "data.tsv"
        tsv.write_text("id\tamount\n1\t2\n2\t4\n")
        for path, table in ((db, 'price"list'), (db, "valid"), (archive, "valid"),
                            (excel, "Sheet"), (parquet, None), (tsv, None)):
            with self.subTest(path=path.name, table=table):
                opts = {"table_or_sheet": table} if table else {}
                original = path.read_bytes()
                schema = self.read(path, "schema", **opts)
                self.assertEqual([f["name"] for f in schema["fields"]], ["id", "amount"])
                if table == 'price"list':
                    self.assertEqual(schema["fields"][0]["primary_key_position"], 1)
                    self.assertTrue(schema["fields"][1]["not_null"])
                if path == parquet:
                    self.assertEqual(schema["fields"][0]["type"], "int64")
                if path == archive:
                    self.assertEqual(schema["archive_member"], "nested/data.db")
                self.assertEqual(self.read(path, "profile", column_index=1, **opts)["profile"]["mean"], 3)
                self.assertEqual(sorted(self.read(path, "sample", **opts)["row_offsets"]), [0, 1])
                self.assertEqual(self.read(path, "filter", column="amount", op="gt", value="3",
                                           **opts)["row_offsets"], [1])
                self.assertEqual(path.read_bytes(), original)
        for mode, opts in (("schema", {}), ("sample", {}), ("profile", dict(column_index=0)),
                           ("filter", dict(column_index=0, op="not_null"))):
            for sheet in (None, "hidden", 'valid"; DROP TABLE x; --'):
                with self.subTest(mode=mode, table=sheet), self.assertRaises(ReadError):
                    self.read(db, mode, **opts, **({"table_or_sheet": sheet} if sheet else {}))
        legacy = Path(__file__).parent / "fixtures/legacy.xls"
        opts = dict(table_or_sheet="Sheet 1")
        self.assertEqual(len(self.read(legacy, "schema", **opts)["fields"]), 3)
        self.assertTrue(self.read(legacy, "profile", column_index=0, **opts)["profile"]["total_rows"])
        self.assertTrue(self.read(legacy, "sample", **opts)["rows"])
        self.assertTrue(self.read(legacy, "filter", column_index=1, op="not_null", **opts)["rows"])

    def test_columns_and_container_arguments_have_specific_diagnostics(self):
        self.csv.write_text("first,first,private_column\n1,2,3\n")
        for args, code in ((dict(column="first"), "ambiguous_column"), (dict(column="other"), "unknown_column"),
                           (dict(column_index=3), "column_index_out_of_range")):
            with self.assertRaises(ReadError) as caught:
                self.read(self.csv, "profile", **args)
            result = caught.exception.result()
            self.assertEqual(result["errors"][0]["code"], code)
            self.assertNotIn("private_column", json.dumps(result))
        for ext in ("xls", "xlsx", "sqlite", "zip"):
            path = self.root / f"data.{ext}"
            path.write_bytes(b"")
            with self.assertRaises(ReadError) as caught:
                self.read(path, "sample", view="text", encoding="latin1")
            self.assertEqual(caught.exception.result()["errors"], [
                dict(code="argument_not_applicable", argument="view", constraint="text_files_only"),
                dict(code="argument_not_applicable", argument="encoding", constraint="text_files_only"),
                dict(code="missing_required_argument", argument="table_or_sheet")])

    def test_malformed_inputs_ambiguous_columns_and_non_tables(self):
        self.csv.write_text("id,id,tag\n1,5,test\n2,6\n")
        self.assertEqual(self.read(self.csv, "profile", column_index=1)["profile"]["min"], 5)
        self.assertEqual(self.read(self.csv, "filter", column="tag", op="is_null")["row_offsets"], [1])
        for mode, opts in (
                ("page", dict(column="tag")), ("schema", dict(negative=True)), ("count", dict(seed=1)),
                ("sample", dict(offset=1)), ("sample", dict(seed=-1)), ("sample", dict(seed=True)),
                ("schema", dict(view="text")), ("profile", {}), ("profile", dict(column="id")),
                ("profile", dict(column_index=4)), ("profile", dict(column="tag", column_index=2)),
                ("filter", dict(column="tag", op="eq")), ("filter", dict(column_index=1, op="gt", value="NA")),
                ("filter", dict(column="tag", op="is_null", value="")), ("filter", dict(column="tag", op="sql")),
                ("sample", dict(cell_offset=0)), ("aggregate", {}), ("diff", {})):
            with self.subTest(mode=mode, opts=opts), self.assertRaises(ReadError):
                self.read(self.csv, mode, **opts)

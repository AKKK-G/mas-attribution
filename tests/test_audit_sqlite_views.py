"""Read-only SQLite view access, including archive-backed audit previews."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from zipfile import ZipFile

from research.audit_reads import ReadError
from research.materials import preview_file


class AuditSQLiteViewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name).resolve() / "example.db"
        with closing(sqlite3.connect(self.db)) as conn:
            conn.executescript("""
                CREATE TABLE scores (id INTEGER PRIMARY KEY, value INTEGER);
                INSERT INTO scores VALUES (1, 10), (2, 20), (3, 30);
                CREATE VIEW "scored""rows" AS SELECT id, value*2 AS twice FROM scores;
                CREATE VIEW subset AS SELECT * FROM "scored""rows" WHERE id>1 ORDER BY id;
            """)

    def read(self, path, **options):
        data = path.read_bytes()
        item = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        return preview_file(path, {"asset": path.name, **options}, item)

    def test_views_support_the_same_discovery_and_paging_as_tables(self):
        archive = self.db.with_suffix(".zip")
        with ZipFile(archive, "w") as z:
            z.write(self.db, "nested/test.db")
        for path in (self.db, archive):
            with self.subTest(path=path):
                original = path.read_bytes()
                names = self.read(path, limit=2)
                self.assertEqual(names["rows"], [['scored"rows'], ["scores"]])
                tail = self.read(path, offset=names["next_offset"])
                self.assertEqual(tail["rows"], [["subset"]])
                self.assertEqual(self.read(path, table_or_sheet="scores")["object_type"], "table")
                self.assertEqual(self.read(path, mode="count")["total_rows"], 3)
                self.assertEqual(self.read(path, mode="tail", limit=1)["rows"], [["subset"]])
                self.assertEqual(self.read(path, table_or_sheet="subset", mode="count")["total_rows"], 2)
                tail = self.read(path, table_or_sheet="subset", mode="tail", limit=1)
                self.assertEqual((tail["total_rows"], tail["offset"], tail["rows"]), (2, 1, [[3, 60]]))
                quoted = self.read(path, table_or_sheet='scored"rows', offset=1, limit=1)
                self.assertEqual(quoted["object_type"], "view")
                self.assertEqual(quoted["columns"], ["id", "twice"])
                self.assertEqual(quoted["rows"], [[2, 40]])
                first = self.read(path, table_or_sheet="subset", limit=1)
                self.assertEqual(first["rows"], [[2, 40]])
                last = self.read(path, table_or_sheet="subset", offset=first["next_offset"],
                                 column_offset=1, cell_offset=0)
                self.assertEqual(last["rows"], [[60]])
                if path == archive:
                    self.assertEqual(first["archive_member"], "nested/test.db")
                self.assertEqual(path.read_bytes(), original)

    def test_view_cannot_expose_internal_schema(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE VIEW schema_names AS SELECT name FROM sqlite_master")
        original = self.db.read_bytes()
        for name in ("sqlite_master", "SELECT * FROM scores", "Subset"):
            with self.subTest(name=name), self.assertRaises(ReadError) as error:
                self.read(self.db, table_or_sheet=name)
            self.assertEqual(error.exception.code, "unknown_name")
        for mode in ("page", "count", "tail"):
            with self.assertRaises(ReadError) as error:
                self.read(self.db, table_or_sheet="schema_names", mode=mode)
            self.assertEqual(error.exception.code, "database_error")
        self.assertEqual(self.db.read_bytes(), original)

    def test_broken_view_is_distinct_from_an_unknown_name(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("CREATE VIEW broken AS SELECT nonexistent FROM scores")
        self.assertIn(["broken"], self.read(self.db)["rows"])
        with self.assertRaises(ReadError) as error:
            self.read(self.db, table_or_sheet="broken")
        self.assertEqual(error.exception.code, "database_error")
        self.assertEqual(self.read(self.db, table_or_sheet="subset")["rows"], [[2, 40], [3, 60]])

    def test_virtual_table_stays_unavailable_even_through_a_view(self):
        with closing(sqlite3.connect(self.db)) as conn:
            if not conn.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
                self.skipTest("SQLite lacks FTS5")
            conn.execute("CREATE VIRTUAL TABLE search USING fts5(content)")
            conn.execute("CREATE VIEW search_result AS SELECT content FROM search")
        self.assertNotIn(["search"], self.read(self.db, limit=50)["rows"])
        with self.assertRaises(ReadError) as error:
            self.read(self.db, table_or_sheet="search")
        self.assertEqual(error.exception.code, "unknown_name")
        with self.assertRaises(ReadError) as error:
            self.read(self.db, table_or_sheet="search_result")
        self.assertEqual(error.exception.code, "database_error")

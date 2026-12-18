"""Offline checks for the shared in-memory SQLite ZIP reader."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from epistemic_mas.sqlite_archive import open_sqlite_archive


class SQLiteArchiveTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / ("f" * 64)
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("CREATE TABLE teams(name TEXT); INSERT INTO teams VALUES ('Red');")
            self.image = db.serialize()

    def write_zip(self, *files):
        with ZipFile(self.path, "w", compression=ZIP_DEFLATED) as z:
            for name, data in files:
                z.writestr(name, data)

    def test_single_member_metadata_and_read_only_access_without_extraction(self):
        for suffix in ("sqlite", "SQLITE3", "db"):
            name = f"data/teams.{suffix}"
            with self.subTest(name=name):
                self.write_zip(("readme.txt", b"guide"), ("data/", b""), (name, self.image))
                before = self.path.read_bytes()
                db, meta = open_sqlite_archive(self.path)
                with closing(db):
                    self.assertEqual(meta, {"archive_member": name, "member_bytes": len(self.image),
                                            "member_sha256": hashlib.sha256(self.image).hexdigest()})
                    self.assertEqual(db.execute("SELECT name FROM teams").fetchall(), [("Red",)])
                    self.assertEqual(db.execute("PRAGMA trusted_schema").fetchone(), (0,))
                    self.assertEqual(db.execute("PRAGMA query_only").fetchone(), (1,))
                    with self.assertRaises(sqlite3.OperationalError):
                        db.execute("DELETE FROM teams")
                    self.assertEqual(list(self.root.iterdir()), [self.path])
                self.assertEqual(self.path.read_bytes(), before)

    def test_does_not_guess_or_open_an_oversized_image(self):
        for files in ((("data.txt", b"not a database"),),
                      (("a.db", self.image), ("b.sqlite", self.image))):
            with self.subTest(names=[f[0] for f in files]):
                self.write_zip(*files)
                with self.assertRaisesRegex(ValueError, "exactly one"):
                    open_sqlite_archive(self.path)
        self.write_zip(("a.sqlite", self.image))
        with patch("epistemic_mas.sqlite_archive.MAX_MEMBER_BYTES", len(self.image) - 1), \
                patch.object(ZipFile, "open", side_effect=AssertionError), \
                self.assertRaisesRegex(ValueError, "limit"):
            open_sqlite_archive(self.path)

    def test_reject_bad_paths_links_and_encryption(self):
        for name in ("../a.db", "a/../b.db", "/a.db", "foo//a.db", "C:/a.db", r"dir\a.db"):
            with self.subTest(name=name):
                self.write_zip((name, self.image))
                with self.assertRaisesRegex(ValueError, "path"):
                    open_sqlite_archive(self.path)
        link = ZipInfo("file.db")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.write_zip((link, b"../outside"))
        with self.assertRaisesRegex(ValueError, "links"):
            open_sqlite_archive(self.path)
        self.write_zip(("a.sqlite", self.image))
        archive = bytearray(self.path.read_bytes())
        archive[6] |= 1
        archive[archive.index(b"PK\x01\x02") + 8] |= 1
        self.path.write_bytes(archive)
        with self.assertRaisesRegex(ValueError, "Encrypted"):
            open_sqlite_archive(self.path)

    def test_damaged_archive_bad_crc_and_invalid_sqlite(self):
        self.path.write_bytes(b"invalid")
        with self.assertRaises(ValueError):
            open_sqlite_archive(self.path)
        self.write_zip(("data.db", self.image))
        content = bytearray(self.path.read_bytes())
        content[content.index(b"PK\x01\x02") + 16] ^= 1
        self.path.write_bytes(content)
        with self.assertRaises(ValueError):
            open_sqlite_archive(self.path)
        for data in (b"invalid", self.image[:16], self.image[:-100], self.image + b"junk"):
            with self.subTest(size=len(data)):
                self.write_zip(("data.db", data))
                with self.assertRaises(ValueError):
                    open_sqlite_archive(self.path)

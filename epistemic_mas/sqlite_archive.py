"""Read a single SQLite image from an already authorized ZIP without extraction."""
from __future__ import annotations

import hashlib
import lzma
import sqlite3
import stat
import zlib
from pathlib import Path, PureWindowsPath
from zipfile import BadZipFile, ZipFile, ZipInfo

MAX_MEMBER_BYTES = 384 * 1024 * 1024
_MAGIC = b"SQLite format 3\x00"


def _database_member(archive: ZipFile) -> ZipInfo:
    candidates = []
    for item in archive.infolist():
        name = item.filename
        parts = name.removesuffix("/").split("/")
        if (item.orig_filename != name or "\\" in name or PureWindowsPath(name).drive
                or any(p in ("", ".", "..") for p in parts)
                or any(ord(c) < 32 for c in name)):
            raise ValueError("Unsafe ZIP member path.")
        kind = stat.S_IFMT(item.external_attr >> 16)
        if kind and kind != (stat.S_IFDIR if item.is_dir() else stat.S_IFREG):
            raise ValueError("ZIP links and special files are unsupported.")
        if item.flag_bits & (1 | 0x40):
            raise ValueError("Encrypted ZIP members are unsupported.")
        if not item.is_dir() and Path(name).suffix.lower() in {".sqlite", ".sqlite3", ".db"}:
            candidates.append(item)
    if len(candidates) != 1:
        raise ValueError("Expected exactly one SQLite member (.sqlite, .sqlite3 or .db) in the ZIP.")
    member = candidates[0]
    if member.file_size > MAX_MEMBER_BYTES:
        raise ValueError("SQLite ZIP member exceeds the 384 MiB limit.")
    return member


def _read_image(path: Path) -> tuple[bytearray, dict]:
    with ZipFile(path) as archive:
        member = _database_member(archive)
        with archive.open(member) as source:
            if source.read(len(_MAGIC)) != _MAGIC:
                raise ValueError("ZIP member has no SQLite database header.")
            # deserialize copies the image. Avoid another full-size allocation
            # during decompression and have ZipExtFile verify the CRC at EOF.
            image = bytearray(member.file_size)
            image[:len(_MAGIC)] = _MAGIC
            view = memoryview(image)
            pos = len(_MAGIC)
            while pos < len(image):
                count = source.readinto(view[pos:pos + 1024 * 1024])
                if not count:
                    raise ValueError("Truncated SQLite ZIP member.")
                pos += count
    return image, {"archive_member": member.filename, "member_bytes": len(image),
                   "member_sha256": hashlib.sha256(image).hexdigest()}


def open_sqlite_archive(path: Path) -> tuple[sqlite3.Connection, dict]:
    """The caller owns the connection. The archive path may be a content hash."""
    try:
        image, metadata = _read_image(path)
    except (OSError, EOFError, BadZipFile, RuntimeError, zlib.error, lzma.LZMAError) as exc:
        raise ValueError("Cannot read SQLite ZIP member. Check archive integrity and compression.") from exc
    if not hasattr(sqlite3.Connection, "deserialize"):
        raise ValueError("SQLite ZIP access requires sqlite3.Connection.deserialize.")
    db = sqlite3.connect(":memory:")
    try:
        db.deserialize(image)
        del image
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA temp_store=MEMORY")
        # deserialize alone accepts arbitrary bytes. Force SQLite to read the schema.
        db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        size = db.execute("PRAGMA page_size").fetchone()[0]
        if not pages or pages * size != metadata["member_bytes"]:
            raise ValueError("Unexpected SQLite image length.")
    except Exception as exc:
        db.close()
        raise ValueError("ZIP member is not a readable standalone SQLite database.") from exc
    return db, metadata

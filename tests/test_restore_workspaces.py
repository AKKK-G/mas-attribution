"""Exercise the MAS-326 archive layout using temporary, synthetic evidence."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

from scripts.restore_workspaces import DATASET, WORKSPACE, restore


class WorkspaceRestoreTest(unittest.TestCase):
    def setUp(self):
        self.public = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "public"
        self.ids = ["b" * 16, "a" * 16, "c" * 16]
        self.data = b"frozen workspace\x00\xff"
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.key = f"{WORKSPACE}/{self.digest}"
        self.paths = [self.public / "runs" / tid / "audit" / self.key for tid in self.ids]
        for path in self.paths:
            path.parent.parent.mkdir(parents=True)
        self.src, self.dst, self.last = self.paths
        self.src.parent.mkdir()
        self.src.write_bytes(self.data)
        self.manifest = self.public / "manifest.json"
        # JSON mapping order deliberately differs from the release's trace order.
        self.records = {tid: {"files": {self.key: self.digest, "spec/other": self.digest}}
                        for tid in reversed(self.ids)}
        self.save()

    def save(self):
        self.manifest.write_text(json.dumps(dict(schema="mas_trajectories_v1", dataset=DATASET,
                                                trace_ids=self.ids, traces=self.records)))

    def test_restore_missing_directories_and_files_once(self):
        self.dst.parent.mkdir()
        self.assertEqual(restore(self.public), 2)
        inodes = {f.stat().st_ino for f in self.paths}
        self.assertEqual(len(inodes), 3)
        for f in self.paths:
            self.assertEqual(f.read_bytes(), self.data)
            self.assertEqual(f.stat().st_nlink, 1)
            self.assertFalse((f.parent.parent / "spec").exists())
        self.assertEqual(restore(self.public), 0)
        self.assertEqual(inodes, {f.stat().st_ino for f in self.paths})

    def test_check_all_copies_before_writing(self):
        self.last.parent.mkdir()
        self.last.write_bytes(b"different")
        with self.assertRaisesRegex(ValueError, "mismatch"):
            restore(self.public)
        self.assertEqual(self.last.read_bytes(), b"different")
        self.assertFalse(self.dst.parent.exists())

    def test_first_trace_is_the_required_source(self):
        self.last.parent.mkdir()
        self.src.rename(self.last)
        with self.assertRaisesRegex(ValueError, "Missing original"):
            restore(self.public)
        self.last.write_bytes(b"corrupted")
        self.last.rename(self.src)
        with self.assertRaisesRegex(ValueError, "mismatch"):
            restore(self.public)
        self.assertFalse(self.dst.parent.exists())

    def test_invalid_keys_digests_and_trace_ids(self):
        for key, value in [(f"{WORKSPACE}/../bad", self.digest), (self.key, "0" * 64),
                           (self.key + "/nested", self.digest), (f"{WORKSPACE}/abc", "abc"),
                           (f"{WORKSPACE}/" + "A" * 64, "A" * 64)]:
            self.records[self.ids[-1]]["files"] = {key: value}
            self.save()
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Invalid workspace"):
                restore(self.public)
            self.assertFalse(self.dst.parent.exists())
        self.ids[-1] = "../bad"
        self.save()
        with self.assertRaisesRegex(ValueError, "Invalid MAS"):
            restore(self.public)

    def test_symlinks_and_hard_links_rejected(self):
        external = self.public.parent / "outside"
        external.mkdir()
        self.dst.parent.symlink_to(external, target_is_directory=True)
        with self.assertRaises(OSError):
            restore(self.public)
        self.assertFalse(list(external.iterdir()))
        self.dst.parent.unlink()
        self.dst.parent.mkdir()
        self.dst.symlink_to(self.src)
        with self.assertRaises(OSError):
            restore(self.public)
        self.dst.unlink()
        os.link(self.src, self.dst)
        with self.assertRaisesRegex(ValueError, "independent"):
            restore(self.public)
        self.assertFalse(self.last.exists())

    def test_reject_symlink_in_source_or_manifest(self):
        for path in (self.src, self.manifest, self.public / "runs"):
            original = path.with_name("original")
            path.rename(original)
            path.symlink_to(original, target_is_directory=original.is_dir())
            with self.subTest(path=path.name), self.assertRaises(OSError):
                restore(self.public)
            path.unlink()
            original.rename(path)


if __name__ == "__main__":
    unittest.main()

"""Only local, offline tests. No model endpoint or credentials are needed."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from epistemic_mas.sandbox_exec import ImplementerSandbox, _regular_files


class FilePolicyTest(unittest.TestCase):
    def test_reject_links_and_special_files(self):
        for kind in ("symlink", "hardlink", "fifo", "linked_directory"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                work = root / "work"
                work.mkdir()
                source = root / "private"
                source.write_text("fixture")
                dst = work / "result.csv"
                if kind == "symlink":
                    dst.symlink_to(source)
                elif kind == "hardlink":
                    os.link(source, dst)
                elif kind == "fifo":
                    os.mkfifo(dst)
                else:
                    dst.symlink_to(root, target_is_directory=True)
                with self.assertRaisesRegex(RuntimeError, "regular files"):
                    _regular_files(work)


@unittest.skipUnless(sys.platform == "darwin", "Requires macOS sandbox-exec")
class SandboxTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "data"
        self.data.mkdir()
        (self.data / "in.csv").write_text("x\n4\n9\n")
        self.box = ImplementerSandbox(self.root / "run", self.data, Path(sys.executable))

    def build(self, code):
        script = self.box.write_script(code)
        return self.box.build_deliverable(script["script_version"])

    def test_science_and_logs(self):
        private = self.root / "outside-fixture"
        private.write_text("private")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fixture", "ONEAPI_KEY": "fixture"}):
            result = self.build(f"""import os, sys, pathlib
import numpy as np, pandas as pd
assert "DEEPSEEK_API_KEY" not in os.environ
assert "ONEAPI_KEY" not in os.environ
for filename in {[str(private), str(Path(__file__).resolve())]!r}:
    try:
        pathlib.Path(filename).read_bytes()
    except PermissionError:
        continue
    raise AssertionError("private read")
data = pd.read_csv(pathlib.Path(os.environ["TASK_DATA_DIR"]) / "in.csv")
data["x"] = np.sqrt(data["x"])
data.to_csv("result.csv", index=False)
print("original stdout")
print("original stderr", file=sys.stderr)
""")
        self.assertEqual(result["exit_code"], 0, result["stderr_preview"])
        self.assertEqual(result["stdout_preview"], "original stdout\n")
        self.assertEqual(result["stderr_preview"], "original stderr\n")
        self.assertEqual(result["output_files"]["result.csv"]["row_count"], 2)
        self.assertFalse(list(self.box.exec_root.iterdir()))

    def test_reject_log_symlink_and_recover(self):
        with self.assertRaisesRegex(RuntimeError, "regular files"):
            self.build("import os; os.symlink('/dev/null', '__stdout__.txt')")
        self.assertFalse(list(self.box.exec_root.iterdir()))
        self.assertFalse(self.box.deliverables)
        self.assertEqual(self.build("print(42)")["stdout_preview"], "42\n")

    def test_fresh_working_directory_preserves_only_frozen_versions(self):
        for expected in (4, 9):
            result = self.build(f"""from pathlib import Path
output = Path('result.csv')
assert not output.exists()
output.write_text('amount\\n{expected}\\n')
assert output.read_text() == 'amount\\n{expected}\\n'
""")
            self.assertEqual(result["exit_code"], 0, result["stderr_preview"])
        for version, expected in enumerate((4, 9), 1):
            build = self.box.deliverables[f"deliverable_v{version}"]
            path = self.box.run_dir / build["outputs"]["result.csv"]["path"]
            self.assertEqual(path.read_text(), f"amount\n{expected}\n")

    def test_changed_inputs(self):
        (self.data / "extra.csv").write_text("x\n1\n")
        with self.assertRaisesRegex(RuntimeError, "inputs changed"):
            self.build("print('unexpected')")

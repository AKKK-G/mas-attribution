#!/usr/bin/env python3
"""Isolated macOS sandbox executor and automatic standardized Run Summary for `Implementer`.

The host supplies trusted, staged input and an isolated Python installation.
Generated scripts can read these inputs and runtime libraries, and write only
in the temporary work tree. The host validates outputs after the child exits.
The profile limits local execution but does not provide VM-level isolation.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import resource
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from .build_checks import BLOCKING_SIGNALS, DEFAULT_BUILD_CHECKS


class SandboxUnavailable(RuntimeError):
    """Raised when macOS `/usr/bin/sandbox-exec` isolation cannot be verified."""


def file_sha256(path: Path | str) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sandbox_profile(work: Path, input_dir: Path, python: Path) -> str:
    work, input_dir, python = Path(work).resolve(), Path(input_dir).resolve(), Path(python).absolute()
    venv = python.parent.parent.resolve()
    binary = python.resolve(strict=True)
    installation = binary.parent.parent
    # Restrict project reads to staged inputs and the interpreter's runtime files.
    # macOS needs the root directory itself during startup. A literal is non-recursive.
    roots = [work, input_dir, venv / "lib", installation / "lib",
             Path("/System/Library"), Path("/usr/lib"), Path("/usr/share"),
             Path("/Library/Apple"), Path("/private/var/db/timezone")]
    files = [Path("/"), binary, venv / "pyvenv.cfg", Path("/private/etc/localtime"),
             Path("/dev/null"), Path("/dev/random"), Path("/dev/urandom")]
    allowed = " ".join(f"(subpath {json.dumps(str(p))})" for p in roots)
    allowed += " " + " ".join(f"(literal {json.dumps(str(p))})" for p in files)
    return (
        "(version 1)(allow default)(deny network*)(deny process-fork)"
        f"(deny process-exec (require-not (literal {json.dumps(str(binary))})))"
        '(deny sysctl-read (sysctl-name "kern.procargs2"))'
        f"(deny file-read-data (require-not (require-any {allowed})))"
        f"(deny file-write* (require-not (subpath {json.dumps(str(work))})))"
    )


def clean_environment(work: Path, input_dir: Path, python: Path) -> dict[str, str]:
    return {
        "PATH": str(Path(python).parent),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "TZ": "UTC",
        "TMPDIR": str(work),
        "HOME": str(work),
        "TASK_INPUT_DIR": str(input_dir),
        "TASK_OUTPUT_DIR": str(work),
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
    }


def _resource_limits(seconds: float, max_bytes: int):
    def apply() -> None:
        resource.setrlimit(resource.RLIMIT_CPU, (math.ceil(seconds), math.ceil(seconds) + 1))
        resource.setrlimit(resource.RLIMIT_FSIZE, (max_bytes, max_bytes))
        resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    return apply


def sandbox_probe(python: Path, parent: Path, *, stable_execution: bool = False) -> dict[str, str]:
    """Run trusted probes, refusing agent execution if isolation cannot be shown."""
    python = Path(python).absolute()
    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file() or not python.is_file():
        raise SandboxUnavailable("macOS sandbox-exec and the configured Python are required; execution is disabled.")
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sandbox-probe-", dir=parent) as tmp:
        base = Path(tmp).resolve()
        work, inputs = base / "work", base / "inputs"
        work.mkdir()
        inputs.mkdir()
        (inputs / "allowed.txt").write_text("allowed", encoding="utf-8")
        outside = base / "outside-fixture.txt"
        outside.write_text("private fixture", encoding="utf-8")
        source = work / "probe.py"
        source.write_text(
            """import os, pathlib, socket
assert not any(k in os.environ for k in ['ONEAPI_KEY','DEEPSEEK_API_KEY','OPENAI_API_KEY','AZURE_API_KEY'])
assert pathlib.Path(os.environ['TASK_INPUT_DIR'], 'allowed.txt').read_text() == 'allowed'
p = pathlib.Path(%r)
try:
    p.read_text()
except PermissionError:
    pass
else:
    raise AssertionError('outside read permitted')
try:
    p.write_text('changed')
except PermissionError:
    pass
else:
    raise AssertionError('outside write permitted')
try:
    pathlib.Path(os.environ['TASK_INPUT_DIR'], 'allowed.txt').write_text('changed')
except PermissionError:
    pass
else:
    raise AssertionError('input write permitted')
s = socket.socket(); s.settimeout(0.5)
try:
    s.connect(('127.0.0.1', 9))
except PermissionError:
    pass
else:
    raise AssertionError('network restriction not verified')
try:
    child = os.fork()
except PermissionError:
    pass
else:
    if not child:
        os._exit(1)
    os.waitpid(child, 0)
    raise AssertionError('unexpected child process')
os.symlink(p, 'outside-symlink')
try:
    pathlib.Path('outside-symlink').read_text()
except PermissionError:
    pass
else:
    raise AssertionError('symlink read permitted')
try:
    os.link(p, 'outside-hardlink')
except PermissionError:
    pass
else:
    raise AssertionError('hardlink from private input permitted')
pathlib.Path('allowed-output.txt').write_text('ok')
print('isolation_verified')
"""
            % str(outside),
            encoding="utf-8",
        )
        profile = work / "sandbox.sb"
        profile.write_text(sandbox_profile(work, inputs, python), encoding="utf-8")
        env = clean_environment(work, inputs, python)
        startup = ["-I", "-B"]
        if stable_execution:
            env["PYTHONHASHSEED"] = "0"
            startup = ["-P", "-s", "-B"]
        try:
            value = subprocess.run(
                ["/usr/bin/sandbox-exec", "-f", str(profile), str(python), *startup, str(source)],
                cwd=work,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=15,
                preexec_fn=_resource_limits(10, 1_000_000),
            )
        except (OSError, subprocess.SubprocessError):
            raise SandboxUnavailable("Sandbox verification failed; agent execution is disabled.") from None
        if (
            value.returncode != 0
            or b"isolation_verified" not in value.stdout
            or outside.read_text(encoding="utf-8") != "private fixture"
        ):
            raise SandboxUnavailable("Sandbox did not pass read/write/network isolation checks; execution is disabled.")
    return {
        "status": "verified",
        "backend": "macos_sandbox_exec",
        "outside_read": "denied",
        "outside_write": "denied",
        "input_write": "denied",
        "network": "denied",
        "fork": "denied",
        "symlink_escape": "denied",
        "hardlink_escape": "denied",
        "credential_environment": "absent",
        "system_metadata_and_OS_library_reads": "permitted",
    }


def __getattr__(name: str):
    # Keep legacy imports working without loading today's registry during replay.
    if name == "IMPLEMENTER_TOOL_SCHEMAS":
        from .tool_contracts import load_contracts, tool_schemas
        return tool_schemas(load_contracts(), "implementer")
    raise AttributeError(name)


def _summarize_output_file(path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    ext = path.suffix.lower()
    info: dict[str, Any] = {"bytes": size, "sha256": file_sha256(path)}
    if ext == ".csv":
        try:
            df = pd.read_csv(path, low_memory=False)
            nan_cnt = int(df.isna().sum().sum())
            inf_cnt = 0
            for c in df.select_dtypes(include=[np.number]).columns:
                inf_cnt += int(np.isinf(df[c]).sum())
            dup_cnt = int(df.duplicated().sum()) if len(df) > 0 else 0
            # JSON has no infinity literal. Keep signs visible in the preview
            # without changing the frozen CSV or its numeric counts.
            sample = df.head(3).replace({np.inf: "inf", -np.inf: "-inf"}).replace(
                {np.nan: None}
            ).to_dict(orient="records")
            info.update({
                "format": "csv",
                "row_count": int(len(df)),
                "column_count": int(len(df.columns)),
                "columns": [str(c) for c in df.columns],
                "nan_cell_count": nan_cnt,
                "inf_cell_count": inf_cnt,
                "duplicate_row_count": dup_cnt,
                "sample_top3": sample,
            })
        except Exception as exc:
            info.update({"format": "csv_parse_error", "row_count": 0, "parse_error": str(exc)[:160]})
    elif ext == ".json":
        try:
            obj = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(obj, list):
                info.update({"format": "json_list", "row_count": len(obj)})
            elif isinstance(obj, dict):
                info.update({"format": "json_object", "keys": list(obj.keys())[:25], "row_count": 1 if obj else 0})
            else:
                info.update({"format": "json_scalar", "row_count": 1})
        except Exception as exc:
            info.update({"format": "json_parse_error", "row_count": 0, "parse_error": str(exc)[:160]})
    elif ext in {".sqlite", ".db"}:
        try:
            with sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True) as conn:
                conn.execute("PRAGMA trusted_schema=OFF")
                tabs = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()]
                tcounts = {t: int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]) for t in tabs}
            info.update({"format": "sqlite", "tables": tcounts, "row_count": sum(tcounts.values())})
        except Exception as exc:
            info.update({"format": "sqlite_error", "row_count": 0, "parse_error": str(exc)[:160]})
    else:
        info.update({"format": ext.lstrip(".") or "raw", "row_count": 1 if size > 0 else 0})
    return info


def build_signals(file_summaries, exit_code, timed_out, references_data_env):
    """Compute diagnostics from the output summaries for one build."""
    # Compute objective S1-S5 anomaly signals
    signals: list[dict[str, str]] = []
    if timed_out or exit_code != 0:
        signals.append({
            "code": "S1",
            "description": f"Script failed with exit_code={exit_code}, timed_out={timed_out}",
        })
    if not file_summaries:
        signals.append({"code": "S2", "description": "No deliverable output file was produced."})
    else:
        for fname, fsum in file_summaries.items():
            if fsum.get("row_count", 0) == 0:
                signals.append({"code": "S2", "description": f"Output file `{fname}` is empty (0 rows)."})
            if fsum.get("inf_cell_count", 0) > 0:
                signals.append({"code": "S5", "description": f"Output file `{fname}` contains Inf values ({fsum['inf_cell_count']})."})
            if fsum.get("nan_cell_count", 0) > 0:
                signals.append({"code": "S5", "description": f"Output file `{fname}` contains NaN/null cells ({fsum['nan_cell_count']})."})
    if not references_data_env:
        signals.append({"code": "HARDCODE_WARN", "description": "Script did not reference TASK_DATA_DIR environment variable."})
    return signals


def _regular_files(root: Path, *, max_bytes: int | None = None) -> dict[str, int]:
    """Inspect the entire tree without following any link before opening files."""
    result = {}
    total = 0
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            meta = path.lstat()
            if stat.S_ISDIR(meta.st_mode):
                pending.append(path)
                continue
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise RuntimeError("Sandbox requires regular files without links.")
            total += meta.st_size
            if max_bytes is not None and total > max_bytes:
                raise RuntimeError("Total output bytes exceeded sandbox limit.")
            result[path.relative_to(root).as_posix()] = meta.st_size
    return result


def frozen_build_problem(version: str, current_versions: list[str], *, run_dir: Path,
                         deliverables: dict, expected_output_filename: str,
                         build_checks: str = DEFAULT_BUILD_CHECKS) -> str | None:
    """Use the same frozen-file and execution checks for reports, submissions and replay."""
    if version not in current_versions or version not in deliverables:
        return f"{version!r} must be a version built in this dispatch."
    record = deliverables[version]
    if record["exit_code"] != 0 or record["timed_out"]:
        return f"{version} failed or timed out."
    output_name = expected_output_filename
    output = record["outputs"].get(output_name)
    if not output:
        return f"{version} lacks the required output {output_name!r}."
    path = run_dir / output["path"]
    if not path.is_file() or path.is_symlink() or file_sha256(path) != output["sha256"]:
        return f"{version} has a missing or modified output."
    if build_checks not in BLOCKING_SIGNALS:
        raise ValueError("Invalid build check policy.")
    signals = {item["code"] for item in record["run_summary"]["signals_triggered"]}
    critical = sorted(signals & BLOCKING_SIGNALS[build_checks])
    if critical:
        return f"{version} triggered critical signals: {', '.join(critical)}."
    return None


class ImplementerSandbox:
    """Manages immutable script & deliverable versions and sandboxed execution."""

    def __init__(
        self,
        run_dir: Path,
        data_dir: Path,
        python: Path,
        *,
        expected_output_filename: str = "result.csv",
        build_checks: str = DEFAULT_BUILD_CHECKS,
        execution_timeout: float = 60.0,
        max_output_bytes: int = 30_000_000,
    ) -> None:
        self.run_dir = Path(run_dir).resolve()
        self.data_dir = Path(data_dir).resolve(strict=True)
        self.python = Path(python).absolute()
        if build_checks not in BLOCKING_SIGNALS:
            raise ValueError("Invalid build check policy.")
        self.build_checks = build_checks
        self.expected_output_filename = expected_output_filename
        self.execution_timeout = float(execution_timeout)
        self.max_output_bytes = int(max_output_bytes)

        self.frozen_dir = self.run_dir / "frozen_artifacts"
        self.frozen_dir.mkdir(parents=True, exist_ok=True)
        self.exec_root = self.run_dir / "_executions"
        self.exec_root.mkdir(parents=True, exist_ok=True)

        self.sandbox_status = sandbox_probe(self.python, self.run_dir / "_sandbox_probes")
        self.scripts: dict[str, dict[str, Any]] = {}
        self.deliverables: dict[str, dict[str, Any]] = {}
        if self.run_dir.is_relative_to(self.data_dir):
            raise ValueError("Sandbox input must be separate from the run directory.")
        self._input_hashes = self._hash_inputs()

    def build_problem(self, version: str, current_versions: list[str]) -> str | None:
        return frozen_build_problem(version, current_versions, run_dir=self.run_dir,
                                    deliverables=self.deliverables, expected_output_filename=self.expected_output_filename,
                                    build_checks=self.build_checks)

    def _hash_inputs(self) -> dict[str, str]:
        return {name: file_sha256(self.data_dir / name) for name in _regular_files(self.data_dir)}

    def restore_from_existing(self, scripts: dict[str, dict[str, Any]], deliverables: dict[str, dict[str, Any]]) -> None:
        self.scripts = json.loads(json.dumps(scripts))
        self.deliverables = json.loads(json.dumps(deliverables))

    def write_script(self, code: str, purpose: str = "") -> dict[str, Any]:
        if not isinstance(code, str) or not code.strip():
            raise ValueError("`code` must be non-empty Python source text.")
        ver = f"script_v{len(self.scripts) + 1}"
        rel_path = f"frozen_artifacts/{ver}.py"
        abs_path = self.run_dir / rel_path
        with abs_path.open("x", encoding="utf-8") as script:
            script.write(code)
        abs_path.chmod(0o444)
        reads_data_dir = any(
            tok in code
            for tok in ("TASK_DATA_DIR", "TASK_INPUT_DIR", "os.environ")
        )
        meta = {
            "script_version": ver,
            "path": rel_path,
            "sha256": file_sha256(abs_path),
            "bytes": abs_path.stat().st_size,
            "purpose": str(purpose or ""),
            "references_data_env": reads_data_dir,
        }
        self.scripts[ver] = meta
        return meta

    def build_deliverable(self, script_version: str, *, capture_output=None) -> dict[str, Any]:
        if self.sandbox_status.get("status") != "verified":
            raise RuntimeError("macOS sandbox verification failed; refusing execution.")
        if script_version not in self.scripts:
            raise ValueError(f"Unknown `script_version` {script_version!r}. Available: {list(self.scripts)}")

        if self._hash_inputs() != self._input_hashes:
            raise RuntimeError("Read-only inputs changed unexpectedly.")
        script_meta = self.scripts[script_version]
        source = self.frozen_dir / f"{script_version}.py"
        if source.is_symlink() or source.parent != self.frozen_dir or file_sha256(source) != script_meta["sha256"]:
            raise RuntimeError("Frozen script changed unexpectedly.")

        deliv_ver = f"deliverable_v{len(self.deliverables) + 1}"
        # No host-managed files live inside the writable working directory.
        # The parent reads only its original descriptors, never child-chosen paths.
        with tempfile.TemporaryDirectory(dir=self.exec_root) as tmp, \
                tempfile.TemporaryFile(dir=self.exec_root) as out_f, \
                tempfile.TemporaryFile(dir=self.exec_root) as err_f:
            work_dir = Path(tmp).resolve()
            env = clean_environment(work_dir, self.data_dir, self.python)
            scratch = work_dir / ".runtime"
            scratch.mkdir(mode=0o700)
            env["TMPDIR"] = env["HOME"] = str(scratch)
            env["TASK_DATA_DIR"] = str(self.data_dir)
            profile = sandbox_profile(work_dir, self.data_dir, self.python)
            try:
                with source.open("rb") as src:
                    proc = subprocess.run(
                        ["/usr/bin/sandbox-exec", "-p", profile, str(self.python), "-I", "-B", "-"],
                        cwd=work_dir, env=env, stdin=src, stdout=out_f, stderr=err_f,
                        timeout=self.execution_timeout + 2,
                        preexec_fn=_resource_limits(self.execution_timeout, self.max_output_bytes),
                    )
                exit_code, timed_out = proc.returncode, False
            except subprocess.TimeoutExpired:
                exit_code, timed_out = None, True

            out_f.seek(0)
            err_f.seek(0)
            raw_out, raw_err = out_f.read(self.max_output_bytes), err_f.read(self.max_output_bytes)
            files = _regular_files(work_dir, max_bytes=self.max_output_bytes)
            deliv_folder_abs = self.frozen_dir / deliv_ver
            deliv_folder_abs.mkdir(mode=0o700)
            outputs_eval_map: dict[str, dict[str, Any]] = {}
            file_summaries: dict[str, dict[str, Any]] = {}
            captured_bytes = 0
            for rel_out, sz in sorted(files.items()):
                if rel_out.startswith(".runtime/"):
                    continue  # Library caches and temporary files are not deliverables.
                p = work_dir / rel_out
                frozen_dst = deliv_folder_abs / rel_out
                frozen_dst.parent.mkdir(parents=True, exist_ok=True)
                if capture_output is None:
                    shutil.copyfile(p, frozen_dst)
                else:
                    # A branch-local collector may transform data before freezing.
                    # The version index and observable summary describe the actual copy.
                    capture_output(p, frozen_dst, deliv_ver, rel_out)
                    sz = frozen_dst.stat().st_size
                    captured_bytes += sz
                    if captured_bytes > self.max_output_bytes:
                        raise ValueError("Captured output exceeds the size limit.")
                frozen_dst.chmod(0o444)
                frozen_rel = frozen_dst.relative_to(self.run_dir).as_posix()
                sha = file_sha256(frozen_dst)
                outputs_eval_map[rel_out] = {"path": frozen_rel, "sha256": sha, "bytes": sz}
                file_summaries[rel_out] = _summarize_output_file(frozen_dst)

        norm_out = raw_out.replace(str(work_dir).encode(), b"<WORK_DIR>").replace(str(self.data_dir).encode(), b"<TASK_DATA_DIR>")
        norm_err = raw_err.replace(str(work_dir).encode(), b"<WORK_DIR>").replace(str(self.data_dir).encode(), b"<TASK_DATA_DIR>")

        stdout_rel = f"frozen_artifacts/{deliv_ver}.stdout.txt"
        stderr_rel = f"frozen_artifacts/{deliv_ver}.stderr.txt"
        (self.run_dir / stdout_rel).write_bytes(norm_out)
        (self.run_dir / stderr_rel).write_bytes(norm_err)

        signals = build_signals(file_summaries, exit_code, timed_out, script_meta["references_data_env"])
        run_summary = {
            "deliverable_version": deliv_ver,
            "script_version": script_version,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "output_files": file_summaries,
            "stdout_preview": norm_out[:4000].decode("utf-8", errors="replace"),
            "stderr_preview": norm_err[:4000].decode("utf-8", errors="replace"),
            "signals_triggered": signals,
        }
        summary_rel = f"frozen_artifacts/{deliv_ver}_run_summary.json"
        (self.run_dir / summary_rel).write_text(
            json.dumps(run_summary, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
        )

        # Deliverable record compatible with `evaluate_deliverable_oracle`
        deliv_record = {
            "deliverable_version": deliv_ver,
            "script_version": script_version,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "outputs": outputs_eval_map,
            "stdout": {"path": stdout_rel, "sha256": file_sha256(self.run_dir / stdout_rel), "preview": run_summary["stdout_preview"]},
            "stderr": {"path": stderr_rel, "sha256": file_sha256(self.run_dir / stderr_rel), "preview": run_summary["stderr_preview"]},
            "run_summary_path": summary_rel,
            "run_summary": run_summary,
        }
        self.deliverables[deliv_ver] = deliv_record
        return run_summary

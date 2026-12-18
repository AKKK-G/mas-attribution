#!/usr/bin/env python3
"""Task loading, metadata normalization, and physical partitioning of task assets.

Unifies DA-Code file tasks and Spider 2.0-Lite SQLite tasks under a strict
physical separation between:
  1. `spec_docs`: `task_spec` (question) + all `.md` / instruction documents
     (visible ONLY to `orchestrator`).
  2. `data_assets`: raw `.csv/.tsv/.json/.jsonl/.xlsx/.parquet/.sqlite/.db/.zip` files
     staged read-only in `data_dir` (`orchestrator` sees ONLY filename + byte size;
     `analyst` accesses ONLY via 5 structured profiler tools; `implementer` reads
     inside macOS sandbox execution).

Never modifies source benchmark assets under `data/`. Never exposes `eval_ref` or gold references to agents.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = PROJECT_ROOT / "data"
DEFAULT_PYTHON = PROJECT_ROOT / ".venv" / "bin" / "python"
DACODE_MANIFEST = DATA_ROOT / "production_dacode_merged.json"
SPIDER_MANIFEST = DATA_ROOT / "seed_pool_manifest_134.json"
# The upstream text grader fails on empty lists in these two tasks.
EXCLUDED_DACODE_TASK_IDS = frozenset({"dacode_di-text-029", "dacode_di-text-035"})
ASSET_PROTOCOL_VERSION = 2


def recorded_asset_protocol(record: dict) -> int:
    """Version 1 staged duplicate setup notes and treated ZIP as opaque."""
    version = record.get("asset_protocol_version", 1)
    if type(version) is not int or version not in (1, ASSET_PROTOCOL_VERSION):
        raise ValueError("Unknown workspace asset protocol.")
    return version


def _normalize_data_path(raw_path: str | Path) -> str:
    p = Path(raw_path)
    s = str(p)
    marker = "/data/"
    if p.is_absolute() and marker in s:
        rel = s.split(marker, 1)[1]
        candidate = DATA_ROOT / rel
        if candidate.exists():
            return str(candidate)
    if not p.is_absolute():
        return str(PROJECT_ROOT / p)
    return str(p)


def load_spider_tasks(manifest_path: Path) -> list[dict[str, Any]]:
    value = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    tasks = value["tasks"] if isinstance(value, dict) else value
    out: list[dict[str, Any]] = []
    for original in tasks:
        task = dict(original)
        for field in ("db_path", "eval_ref", "schema_path"):
            if task.get(field):
                task[field] = _normalize_data_path(task[field])
        task.setdefault("documents", {})
        out.append(task)
    return out


def load_dacode_tasks(manifest_path: Path) -> list[dict[str, Any]]:
    value = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    tasks = value.get("tasks", []) if isinstance(value, dict) else value
    out: list[dict[str, Any]] = []
    for item in tasks:
        task = dict(item)
        for field in ("input_dir", "eval_ref"):
            if task.get(field):
                task[field] = _normalize_data_path(task[field])
        task["input_files"] = [dict(x) if isinstance(x, dict) else x for x in task.get("input_files", [])]
        for entry in task["input_files"]:
            if isinstance(entry, dict) and entry.get("path"):
                entry["path"] = _normalize_data_path(entry["path"])
        task.setdefault("documents", {})
        out.append(task)
    return out


SPEC_DOC_NAMES = {"readme", "tips", "step", "steps", "instruction", "instructions", "description", "notes"}


def _is_spec_doc_filename(name: str) -> bool:
    p = Path(name)
    ext = p.suffix.lower()
    stem = p.stem.lower()
    if ext == ".md":
        return True
    if ext == ".txt" and any(stem == k or stem.startswith(k + "_") or stem.startswith(k + "-") for k in SPEC_DOC_NAMES):
        return True
    return False


def _stage_readonly_file(src: Path, dst: Path, *, mode: int = 0o444) -> None:
    """Freeze independent files, sharing unchanged blocks on APFS where possible."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(f"Duplicate or pre-existing staged file: {dst.name}")
    if sys.platform == "darwin" and src.stat().st_size >= 64 * 1024:
        cp = subprocess.run(["/bin/cp", "-c", str(src), str(dst)], capture_output=True, check=False)
        if cp.returncode == 0:
            dst.chmod(mode)
            return
        dst.unlink(missing_ok=True)
    shutil.copyfile(src, dst)
    dst.chmod(mode)


def load_all_tasks() -> dict[str, dict[str, Any]]:
    """Return the default MAS task pool keyed by task ID."""
    out: dict[str, dict[str, Any]] = {}
    for t in load_dacode_tasks(DACODE_MANIFEST):
        if t["task_id"] in EXCLUDED_DACODE_TASK_IDS:
            continue
        item = dict(t)
        item["benchmark_domain"] = "dacode"
        info = json.loads(Path(item["eval_ref"]).read_text(encoding="utf-8"))
        item["_eval_kind"] = info.get("kind")
        item["expected_output_filename"] = info.get(
            "output_filename",
            "result.csv" if info.get("kind") == "csv" else ("result.json" if info.get("kind") == "text" else "result.sqlite"),
        )
        out[item["task_id"]] = item
    for t in load_spider_tasks(SPIDER_MANIFEST):
        item = dict(t)
        item["benchmark_domain"] = "spider2"
        item["_eval_kind"] = "spider_csv"
        item["expected_output_filename"] = "result.csv"
        out[item["task_id"]] = item
    return out


def prepare_isolated_workspace(task: dict[str, Any], run_dir: Path, *,
                               asset_protocol_version: int = ASSET_PROTOCOL_VERSION) -> dict[str, Any]:
    """Stage `spec/` (for Orchestrator only) and read-only `data/` (for Analyst/Implementer).

    Returns workspace metadata containing:
      - `task_spec`: user question + explicit output filename instruction
      - `spec_docs`: dict[doc_name -> content] (NEVER placed inside `data/`)
      - `workspace_inventory`: list[{"name": str, "bytes": int}] (ONLY data assets!)
      - `data_dir`: Path to staged read-only data directory
      - `spec_dir`: Path to staged spec documents directory
    """
    from .sandbox_exec import file_sha256

    run_dir = Path(run_dir).resolve()
    spec_dir = run_dir / "spec"
    data_dir = run_dir / "data"
    spec_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    spec_docs: dict[str, str] = {}
    # 1. Explicit task["documents"]
    raw_docs = task.get("documents") or {}
    if isinstance(raw_docs, dict):
        for name, val in raw_docs.items():
            if isinstance(val, dict):
                txt = str(val["content"]) if "content" in val else Path(val["path"]).read_text(encoding="utf-8")
            else:
                txt = str(val)
            spec_docs[name] = txt

    inventory: list[dict[str, Any]] = []
    domain = task.get("benchmark_domain", "local")
    if domain not in {"local", "spider2", "dacode"}:
        raise ValueError(f"Unsupported task domain: {domain}")
    output = task["expected_output_filename"]
    if not output or Path(output).name != output or output in {".", ".."}:
        raise ValueError("Output must be a single filename")
    if domain == "spider2":
        db_src = Path(task["db_path"]).resolve(strict=True)
        db_name = db_src.name
        dst = data_dir / db_name
        _stage_readonly_file(db_src, dst)
        inventory.append({
            "name": db_name,
            "bytes": db_src.stat().st_size,
            "sha256": file_sha256(dst),
        })
        question = (
            f"{task['question'].strip()}\n\n"
            f"Deliverable requirement: Write the final query result table to `{task['expected_output_filename']}` "
            f"(UTF-8 CSV with header row) in the current working directory."
        )
    else:
        source_dir = Path(task["input_dir"]).resolve(strict=True)
        declared = task.get("input_files") or [
            {"name": p.relative_to(source_dir).as_posix(), "path": str(p)}
            for p in sorted(source_dir.rglob("*"))
            if p.is_file() and not any(s.startswith(".") for s in p.relative_to(source_dir).parts)
        ]
        for entry in declared:
            entry_d = {"name": entry, "path": str(source_dir / entry)} if isinstance(entry, str) else dict(entry)
            rel_name = entry_d["name"]
            if Path(rel_name).is_absolute() or ".." in Path(rel_name).parts:
                raise ValueError(f"Invalid input filename: {rel_name!r}")
            orig = Path(entry_d.get("path") or (source_dir / rel_name)).resolve(strict=True)
            if not orig.is_file() or not orig.is_relative_to(source_dir):
                raise ValueError(f"Input must be a regular file under the task directory: {rel_name!r}")
            # Some DA-Code manifests also list their setup guide as an input.
            # Keep its original text in spec/ and do not profile it as CSV.
            if (asset_protocol_version >= 2 and rel_name == "INPUT_COMPATIBILITY.txt"
                    and rel_name in spec_docs and orig.read_text(encoding="utf-8") == spec_docs[rel_name]):
                continue
            if _is_spec_doc_filename(rel_name):
                spec_docs[rel_name] = orig.read_text(encoding="utf-8", errors="replace")
            else:
                dst = data_dir / rel_name
                _stage_readonly_file(orig, dst)
                inventory.append({
                    "name": rel_name,
                    "bytes": orig.stat().st_size,
                    "sha256": file_sha256(dst),
                })
        question = task["question"].strip()
        if output not in question:
            question += f"\n\nWrite the required deliverable to `{output}` in the current working directory."

    # Persist spec files inside spec_dir for frozen archival
    (spec_dir / "task_spec.txt").write_text(question, encoding="utf-8")
    for doc_name, doc_text in sorted(spec_docs.items()):
        safe_p = spec_dir / Path(doc_name).name
        safe_p.write_text(doc_text, encoding="utf-8")

    inventory.sort(key=lambda x: x["name"])
    public_inventory = [{"name": x["name"], "bytes": x["bytes"]} for x in inventory]
    return {
        "task_id": task["task_id"],
        "benchmark_domain": domain,
        "task_spec": question,
        "spec_docs": spec_docs,
        "expected_output_filename": task["expected_output_filename"],
        "workspace_inventory": public_inventory,
        "workspace_inventory_private": inventory,
        "data_dir": data_dir,
        "spec_dir": spec_dir,
    }

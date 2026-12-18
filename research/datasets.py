"""Read frozen, public MAS evidence without consulting runs, labels, or review records."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile

from epistemic_mas.decision_steps import STEP_UNIT
from .auditors import _json, _packet
from .critical import CRITERION
from .storage import run_path

SCHEMA = "mas_trajectories_v1"


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def compact(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def describe(view):
    """Hash each regular file under the public view, including versioned bytes."""
    files = {}
    if view.is_symlink() or not view.is_dir():
        raise ValueError("Expected a regular audit directory.")
    for path in sorted(view.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Unsafe evidence link {path.name}")
        if path.is_dir() or path.name == ".DS_Store":
            continue
        if not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f"Unsafe evidence file {path.name}")
        files[path.relative_to(view).as_posix()] = sha256(path)
    return files


def _portable_spec(view, aliases, temp):
    # On case-sensitive volumes materialize only proven aliases, in a temporary view.
    for alias, actual in aliases.items():
        if (alias.casefold() != actual.casefold() or Path(alias).parent != Path("spec")
                or Path(actual).parent != Path("spec") or not (view / actual).is_file()):
            raise ValueError("Invalid recorded specification alias.")
        if not (view / alias).exists():
            if view != temp:
                shutil.copytree(view, temp)
                view = temp
            shutil.copyfile(view / actual, view / alias)
    return view


@contextmanager
def dataset_views(outputs: Path, name: str, selected=None):
    """Preflight all selected inputs before a method can start making requests."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
        raise ValueError("Expected a dataset name.")
    base = outputs / "datasets" / name
    public = base / "public"
    if any(p.is_symlink() for p in (base.parent, base, public, public / "runs")):
        raise ValueError("Expected a regular public dataset.")
    manifest = _json(public, "manifest.json")
    ids = manifest["trace_ids"]
    if (manifest["schema"] != SCHEMA or manifest["dataset"] != name or
            manifest["criterion"] != CRITERION or manifest["step_unit"] != STEP_UNIT or
            not isinstance(ids, list) or not ids or
            not all(isinstance(i, str) and re.fullmatch("[a-f0-9]{16}", i) for i in ids) or
            len(set(ids)) != len(ids) or set(ids) != set(manifest["traces"])):
        raise ValueError("Invalid public dataset manifest.")
    wanted = list(dict.fromkeys(selected)) if selected is not None else ids
    if not wanted or not set(wanted) <= set(ids):
        raise ValueError("A requested trace is not part of this dataset.")
    records = public / "trajectories.jsonl"
    if (records.is_symlink() or not records.is_file() or records.stat().st_nlink != 1 or
            sha256(records) != manifest["trajectories_sha256"]):
        raise ValueError("Frozen trajectories do not match the public manifest.")
    with tempfile.TemporaryDirectory(prefix="mas-spec-") as tmp:
        views = {}
        for tid in wanted:
            view = run_path(public, tid) / "audit"
            item = manifest["traces"][tid]
            if describe(view) != item["files"]:
                raise ValueError(f"Frozen files do not match the manifest for {tid}.")
            view = _portable_spec(view, item.get("spec_aliases", {}), Path(tmp) / tid)
            doc = _json(view, "trajectory.json")
            packet = _packet(view, doc["steps"], profile="full")
            if (doc["trace_id"] != tid or doc["step_unit"] != STEP_UNIT or
                    hashlib.sha256(compact(packet)).hexdigest() != item["input_sha256"]):
                raise ValueError(f"Frozen audit input mismatch for {tid}.")
            views[tid] = view
        yield views, {"name": name, "manifest_sha256": sha256(public / "manifest.json")}

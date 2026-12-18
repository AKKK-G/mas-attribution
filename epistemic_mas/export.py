"""Export a read-only evidence projection. No model, sandbox or grader is needed."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .build_checks import recorded_build_checks
from .decision_steps import DecisionIndex, RAW_UNIT, STEP_UNIT, assignments_of
from .projection import project_steps, project_tools, project_turns, project_workspace
from .prompts import frozen_prompts
from .task_adapter import _stage_readonly_file, recorded_asset_protocol
from .public_fields import check_schema_fields, public_roles, public_steps, public_workspace
from .tool_contracts import digest, recorded_schemas


def _source(root: Path, ref: str, folder: str | None = None) -> Path:
    """Accept canonical paths under the designated root, never aliases to other files."""
    if not isinstance(ref, str) or not ref or "\x00" in ref or "\\" in ref:
        raise ValueError("Invalid evidence reference")
    rel = Path(ref)
    if (rel.is_absolute() or ".." in rel.parts or rel.as_posix() != ref
            or (folder and (len(rel.parts) < 2 or rel.parts[0] != folder))):
        raise ValueError(f"Unexpected evidence path: {ref!r}")
    path = root / rel
    if not path.is_file() or path.resolve(strict=True) != path or path.stat().st_nlink != 1:
        raise ValueError(f"Missing or unsafe evidence file: {ref!r}")
    return path


def _copy_evidence(source: Path, destination: Path, steps: list[dict]) -> None:
    """Only include specification files and outputs actually tied to the recorded steps."""
    specs, artifacts = {"spec/task_spec.txt"}, set()
    for step in steps:
        visible = step.get("visible_inputs", {})
        specs.update(visible.get("spec_files", []))
        artifacts.update(step.get("artifacts_written", []))
        for key in ("run_summary_refs", "tool_result_refs"):
            artifacts.update(visible.get(key, []))
        for call in step.get("output", {}).get("internal_tool_calls", []):
            artifacts.update(call[k] for k in ("result_ref", "artifact_ref", "run_summary_ref") if k in call)
    for folder, refs in (("spec", specs), ("frozen_artifacts", artifacts)):
        (destination / folder).mkdir()
        for ref in sorted(refs):
            path = _source(source, ref, folder)
            target = destination / ref
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)


def _write(path: Path, obj: Any) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")


def workspace_versions(root: Path) -> dict[str, list[dict]]:
    """Only manifests referenced by the published observations can grant access."""
    from .tool_log import audit_tool_events
    doc = audit_tool_events(root, include_environment=True)
    versions = doc["workspaces"] if doc else {}
    for inventory in versions.values():
        names = set()
        for item in inventory:
            name, size, sha = item["name"], item["bytes"], item["sha256"]
            if (not isinstance(name, str) or not name or name in names or "\x00" in name
                    or "\\" in name or Path(name).is_absolute() or ".." in Path(name).parts
                    or not Path(name).parts or Path(name).as_posix() != name
                    or type(size) is not int or size < 0
                    or not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{64}", sha)):
                raise ValueError("Invalid workspace manifest.")
            names.add(name)
    return versions


def verified_material(root: Path, item: dict) -> Path:
    """Resolve only by content hash, never by an asset name supplied by the caller."""
    path = _source(root.resolve(strict=True), f"workspace_versions/{item['sha256']}", "workspace_versions")
    with path.open("rb") as stream:
        if (path.stat().st_size != item["bytes"]
                or hashlib.file_digest(stream, "sha256").hexdigest() != item["sha256"]):
            raise ValueError("Frozen material differs from its recorded version.")
    return path


def _copy_materials(source: Path, destination: Path) -> None:
    copied = {}
    for inventory in workspace_versions(destination).values():
        for item in inventory:
            sha = item["sha256"]
            if sha in copied:
                if copied[sha] != item["bytes"]:
                    raise ValueError("Inconsistent size for the same material.")
                continue
            ref = f"workspace_versions/{sha}"
            path = _source(source, ref, "workspace_versions")
            (destination / "workspace_versions").mkdir(mode=0o700, exist_ok=True)
            _stage_readonly_file(path, destination / ref, mode=0o400)
            verified_material(destination, item)
            copied[sha] = item["bytes"]


def export_public_bundle(run_dir: Path, bundle_dir: Path, trace_id: str, *, include_materials: bool = True) -> dict[str, Any]:
    """Publish a complete bundle or leave no audit directory if any check fails."""
    source, destination = Path(run_dir), Path(bundle_dir)
    if source.is_symlink() or destination.is_symlink():
        raise ValueError("Bundle roots must not be symlinks.")
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if destination.is_relative_to(source):
        raise ValueError("Keep public evidence outside the private run directory.")
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".audit-", dir=destination.parent) as tmp:
        staging = Path(tmp) / "audit"
        staging.mkdir()
        meta = _export(source, staging, trace_id, include_materials)
        staging.rename(destination)
        return meta


def _export(run_dir: Path, bundle_dir: Path, trace_id: str, include_materials: bool) -> dict[str, Any]:
    priv = json.loads(_source(run_dir, "private_run_record.json").read_text(encoding="utf-8"))
    schemas = recorded_schemas(priv)
    if "prompt_sha256" not in priv and not priv.get("role_contracts"):
        _source(run_dir.parent, "audit/roles.json")
    contracts = public_roles(frozen_prompts(run_dir, priv).contracts)
    if (not isinstance(trace_id, str) or not isinstance(priv["benchmark_domain"], str)
            or not isinstance(priv["submitted_version"], (str, type(None)))):
        raise ValueError("Invalid public task metadata.")
    steps = public_steps(assignments_of(priv))
    _copy_evidence(run_dir, bundle_dir, steps)
    inv = steps[0].get("visible_inputs", {}).get("workspace_inventory", []) if steps else []
    task_public = {
        "schema_version": "2.0",
        "trace_id": trace_id,
        "benchmark_domain": priv["benchmark_domain"],
        "roles_sha256": digest(contracts),
        "workspace_inventory": inv,
        "submitted_version": priv["submitted_version"],
    }
    if "message_step_unit" in priv:
        if priv["message_step_unit"] not in (STEP_UNIT, RAW_UNIT):
            raise ValueError("Unknown message step unit")
        task_public["message_step_unit"] = priv["message_step_unit"]
    if "build_checks" in priv:
        task_public["build_checks"] = recorded_build_checks(priv)
    if "asset_protocol_version" in priv:
        task_public["asset_protocol_version"] = recorded_asset_protocol(priv)
    if "prompt_sha256" in priv:
        task_public["prompt_sha256"] = priv["prompt_sha256"]
    if schemas is not None:
        check_schema_fields(schemas)
        task_public["tools_sha256"] = priv["tools_sha256"]
        _write(bundle_dir / "tools.json", schemas)
    _write(bundle_dir / "roles.json", contracts)
    trajectory = {"schema_version": "2.0", "trace_id": trace_id, "num_steps": len(steps), "steps": steps}
    for name in ("workspace_state", "model_turns", "tool_events"):
        ref = f"{name}.json"
        if not (run_dir / ref).exists() and not (run_dir / ref).is_symlink():
            continue
        path = _source(run_dir, ref)
        if name == "workspace_state":
            _write(bundle_dir / ref, public_workspace(json.loads(path.read_text(encoding="utf-8"))))
        elif name == "model_turns":
            from .turn_log import export_turns
            export_turns(run_dir, bundle_dir, steps)
        else:
            from .tool_log import export_tool_log
            export_tool_log(run_dir, bundle_dir, steps, stage_turns=True)
        trajectory[f"{name}_ref"] = ref
        with (bundle_dir / ref).open("rb") as stream:
            task_public[f"{name}_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    _write(bundle_dir / "task_public.json", task_public)
    _write(bundle_dir / "trajectory.json", trajectory)

    # Also build BLADE-compatible `{task, agents, events}` view
    task_spec_txt = (bundle_dir / "spec" / "task_spec.txt").read_bytes().decode("utf-8")
    extra_docs = []
    for p in sorted((bundle_dir / "spec").iterdir()):
        if p.is_file() and p.name != "task_spec.txt":
            extra_docs.append(f"[{p.name}]\n{p.read_bytes().decode('utf-8')}")
    full_query = task_spec_txt + ("\n\n" + "\n\n".join(extra_docs) if extra_docs else "")

    blade_agents = [
        {
            "actor_id": role,
            "recorded_name": role,
            "role": spec["summary"],
            "system_prompt": spec["system_prompt"],
            "tool_schemas": schemas[role] if schemas is not None else None,
        }
        for role, spec in contracts.items()
    ]
    _write(bundle_dir / "blade_view.json", {"task": {"query": full_query}, "agents": blade_agents})
    task_public = project_bundle(bundle_dir, run_dir)
    if include_materials and "tool_events_sha256" in task_public:
        _copy_materials(run_dir, bundle_dir)
    return task_public


def _blade_events(steps: list) -> list:
    blade_events = []
    for st in steps:
        act = st["output"]["action_type"]
        pay = st["output"]["action_payload"]
        content_str = json.dumps({act: pay}, ensure_ascii=False)
        if st["output"].get("summary_text"):
            content_str = st["output"]["summary_text"] + "\n" + content_str
        blade_events.append({
            "event_id": f"step_{st['step_id']}",
            "order": st["step_id"],
            **{k: st[k] for k in ("assignment_id", "turn_id", "event_ids") if k in st},
            "actor_id": st["agent"],
            "content": content_str,
            "tool_actions": st["output"].get("internal_tool_calls", []),
            "tool_call_id": st["output"].get("tool_call_id"),
            "dispatch_result": st["visible_inputs"].get("dispatch_result"),
            "tools_by_turn": st["visible_inputs"].get("tools_by_turn"),
        })
    return blade_events


def project_bundle(audit_dir: Path, private_dir: Path) -> dict:
    """Convert staged audit metadata only. Fresh exports and migrations share this path."""
    root, private = Path(audit_dir), Path(private_dir)
    if root.is_symlink() or private.is_symlink():
        raise ValueError("Bundle roots must not be symlinks.")
    root = root.resolve(strict=True)
    if root.is_relative_to(private.resolve()):
        raise ValueError("Keep public evidence outside the private run directory.")
    trajectory = json.loads(_source(root, "trajectory.json").read_bytes())
    meta = json.loads(_source(root, "task_public.json").read_bytes())
    logs = {}
    for name in ("model_turns", "tool_events", "workspace_state"):
        ref = name + ".json"
        sha = meta.get(name + "_sha256")
        if sha is None and not (root / ref).exists() and name + "_ref" not in trajectory:
            continue
        data = _source(root, ref).read_bytes()
        if sha != hashlib.sha256(data).hexdigest():
            raise ValueError(f"Unexpected evidence fingerprint for {ref}.")
        logs[name] = json.loads(data)
    if trajectory.get("step_unit") == STEP_UNIT:
        return meta

    assignments = trajectory["steps"]
    model = logs.get("model_turns")
    # A restored prefix from a pre-turn run may only have observations for its
    # live suffix. Don't invent decisions or silently lose the older prefix.
    recorded = {row["step_id"] for row in model["turns"]} if model else set()
    if model is not None and all(s["step_id"] in recorded for s in assignments):
        tools = logs.get("tool_events")
        index = DecisionIndex(model["turns"], tools["events"] if tools else [])
        frozen = DecisionIndex.from_private(private)
        if index.steps != frozen.steps[:len(index)]:
            raise ValueError("Published decision sequence disagrees with the frozen run.")
        project_turns(model, index)
        if tools is not None:
            tools = logs["tool_events"] = project_tools(tools, index)
        if "workspace_state" in logs:
            logs["workspace_state"] = project_workspace(logs["workspace_state"], tools, index)
        steps = project_steps(assignments, model, tools, index)
        trajectory.update(step_unit=STEP_UNIT, num_assignments=len(assignments),
                          num_steps=len(steps), steps=steps)
    else:
        trajectory["step_unit"] = RAW_UNIT
        tools = logs.get("tool_events")
        if tools and "before_turns" in tools:
            from .tool_log import _project
            logs = {"tool_events": _project(tools, True)}
        else:
            logs.clear()

    if (root / "blade_view.json").exists():
        path = _source(root, "blade_view.json")
        blade = json.loads(path.read_bytes())
        blade.update(step_unit=trajectory["step_unit"], events=_blade_events(trajectory["steps"]))
        _write(path, blade)
    for name, doc in logs.items():
        data = json.dumps(doc, ensure_ascii=True, separators=(",", ":")).encode()
        (root / (name + ".json")).write_bytes(data)
        meta[name + "_sha256"] = hashlib.sha256(data).hexdigest()
    meta["step_unit"] = trajectory["step_unit"]
    _write(root / "trajectory.json", trajectory)
    _write(root / "task_public.json", meta)
    return meta

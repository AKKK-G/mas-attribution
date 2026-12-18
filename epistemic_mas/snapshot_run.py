"""Start a new, ungraded interaction from one verified public dataset view."""
from __future__ import annotations

from pathlib import Path
import re
import secrets
from tempfile import TemporaryDirectory

from research.providers import connection, deepseek
from research.recording import TraceRecorder
from research.storage import OUTPUTS, PROJECT_ROOT, load
from research.views import export_audit
from .export import _source, verified_material
from .prompts import load_prompts
from .task_adapter import prepare_isolated_workspace
from .tool_contracts import current_schemas, digest

EXPECTED_OUTPUTS = PROJECT_ROOT / "configs/expected_outputs.json"


def _task(view: Path) -> tuple[dict, str]:
    """Read the starting inputs only. Never replay a response or a later workspace."""
    if view.is_symlink():
        raise ValueError("Expected a regular audit directory.")
    view = view.resolve(strict=True)
    trace = load(_source(view, "trajectory.json"))
    trace_id = trace["trace_id"]
    expected = load(EXPECTED_OUTPUTS).get(trace_id)
    if not expected or Path(expected).name != expected or expected in (".", "..") or "\\" in expected:
        raise ValueError("Unknown trace or invalid output filename.")
    if (load(_source(view, "roles.json")) != load_prompts().contracts
            or load(_source(view, "tools.json")) != current_schemas()):
        raise ValueError("The local role or tool definitions differ from the snapshot.")

    # The first orchestrator input preserves the original document names,
    # including any verified aliases on case-insensitive filesystems.
    docs = {}
    for ref in trace["steps"][0]["visible_inputs"]["spec_files"]:
        path = _source(view, ref, "spec")
        if path.parent != view / "spec":
            raise ValueError("Unexpected specification path.")
        docs[path.name] = path.read_bytes().decode("utf-8")
    question = docs.pop("task_spec.txt")
    if expected not in question or any(name.casefold() == "task_spec.txt" for name in docs):
        raise ValueError("Invalid task specification or output requirement.")

    ledger = load(_source(view, "tool_events.json"))
    initial = ledger["initial_workspace_ref"]
    assets = ledger["workspaces"][initial]
    if not assets or digest(assets) != initial:
        raise ValueError("Invalid initial workspace.")
    inputs = []
    for item in assets:
        name = item["name"]
        path = Path(name)
        if (not path.parts or path.is_absolute() or ".." in path.parts or path.as_posix() != name
                or "\\" in name or "\x00" in name or not re.fullmatch("[a-f0-9]{64}", item["sha256"])):
            raise ValueError("Invalid workspace material.")
        inputs.append({"name": name, "path": verified_material(view, item)})

    # The public question already includes its complete deliverable instruction.
    # Use the local-file adapter to avoid appending the Spider requirement twice.
    task = {
        "task_id": trace_id, "question": question, "documents": docs,
        "expected_output_filename": expected,
        "input_dir": view / "workspace_versions", "input_files": inputs,
    }
    return task, initial


def run(view: Path, *, dry_run: bool, save: bool, model: str | None, max_calls: int) -> int:
    """Stage snapshot inputs, optionally execute the three roles, and never grade."""
    if type(max_calls) is not int or max_calls < 1:
        raise ValueError("max_calls must be positive.")
    task, initial = _task(view)
    with TemporaryDirectory(prefix="mas-execution-") as tmp:
        if dry_run:
            workspace = prepare_isolated_workspace(task, Path(tmp))
        else:
            from .three_role_runner import ThreeRoleEpistemicRunner

            parent = OUTPUTS / "runs" if save else Path(tmp)
            if save and (OUTPUTS.is_symlink() or parent.is_symlink()):
                raise ValueError("Expected a regular run directory.")
            directory = parent / secrets.token_hex(8)
            directory.mkdir(parents=True, mode=0o700)
            # The runner creates private/ and checks sandbox isolation before
            # the provider creates private/requests/ or receives a message.
            runner = ThreeRoleEpistemicRunner(task, directory / "private", None,
                                             on_assignment=TraceRecorder(directory))
            workspace = runner.ws

        if (digest(workspace["workspace_inventory_private"]) != initial
                or workspace["task_spec"] != task["question"] or workspace["spec_docs"] != task["documents"]):
            raise ValueError("Staged inputs differ from the public snapshot.")
        if dry_run:
            print(f"Verified {task['task_id']} with {len(task['input_files'])} input files. "
                  f"Expected output {task['expected_output_filename']}.")
            return 0

        if save:
            print(f"Run directory {directory}", flush=True)
        runner.client = deepseek(model or connection().model, directory / "private/requests", max_calls)
        record = runner.run_interaction()
        if save:
            print(f"Audit bundle {export_audit(directory)}")
        version = record["submitted_version"]
        if not version:
            print("Interaction ended without a submission.")
            return 2
        print(f"Submitted {version} after {record['num_steps']} decisions. No grading performed.")
        if save:
            output = record["deliverables_index"][version]["outputs"][task["expected_output_filename"]]
            print(f"Deliverable {directory / 'audit' / output['path']}")
        return 0

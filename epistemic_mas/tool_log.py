"""Observed tool calls, state references and actual handoffs. No grading or labels."""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile

from .task_adapter import _stage_readonly_file
from .tool_contracts import ANALYST_PROBES, digest

FILE = "tool_events.json"
REPORTS = ("report_findings", "report_build")
TERMINAL = (*REPORTS, "dispatch", "submit")


def _hash(path: Path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _read(root: Path, name: str):
    p = root / name
    if root.is_symlink() or p.is_symlink() or not p.is_file() or p.stat().st_nlink != 1:
        raise ValueError(f"Missing or unsafe {name}")
    return json.loads(p.read_text(encoding="utf-8"))


def _write(root: Path, data, name=FILE):
    with NamedTemporaryFile(mode="w", dir=root, encoding="utf-8", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            stream.close()
            tmp.replace(root / name)
        finally:
            tmp.unlink(missing_ok=True)


def _pick(data, fields):
    return {k: deepcopy(data[k]) for k in fields.split() if k in data}


def _limit_handoffs(event: dict, last: int) -> None:
    """Cut a copied event at a completed step, including its delayed observations."""
    delivery = event.get("delivery")
    if delivery and delivery["step_id"] > last:
        event["delivery"] = None
    if event["tool_name"] != "dispatch" or event["execution_status"] != "success":
        return
    # Older runs lack a receipt timestamp. The coordinator could only see a
    # reply *after* the report, however many decisions that assignment took.
    # Keep the cutoff conservative without writing a fabricated timestamp.
    observed = event.get("return_observed_at_step")
    if "return_observed_at_step" not in event and event["tool_return"] is not None:
        report = event["tool_return"].get("step_id")
        if type(report) is int:
            observed = report + 1
        else:
            observed = last + 1 if "assignment_id" in event else event["step_id"] + 2
    if observed is not None and observed > last:
        event["tool_return"] = None
        if "return_observed_at_step" in event:
            event["return_observed_at_step"] = None


def _artifact(root: Path, ref: str):
    p = root / ref
    if (not ref.startswith("frozen_artifacts/") or p.resolve(strict=True) != p
            or not p.is_file() or p.stat().st_nlink != 1):
        raise ValueError(f"Unsafe artifact {ref}")
    return {"path": ref, "bytes": p.stat().st_size, "sha256": _hash(p)}


class ToolLog:
    """Capture state at execution boundaries. Mounted data does not prove reads."""

    def __init__(self, root: Path, initial: list, build_checks: str):
        self.root = root
        self.versions = root / "workspace_versions"
        self.versions.mkdir(mode=0o700)
        self.cache = {}
        self.workspaces = {}
        self.events = []
        self.before_turns = []
        self.after_steps = []
        self.pending = None
        self.policy = build_checks
        self.initial = self.snapshot()
        if self.workspaces[self.initial] != initial:
            raise ValueError("Staged data changed before the first observation.")
        self.flush()

    def snapshot(self):
        from .sandbox_exec import _regular_files
        data = self.root / "data"
        if data.is_symlink():
            raise ValueError("Unexpected link in workspace.")
        inventory = []
        for name, size in sorted(_regular_files(data).items()):
            path = data / name
            st = path.stat()
            key = (name, st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, size)
            if key not in self.cache:
                sha = _hash(path)
                dest = self.versions / sha
                if not dest.exists():
                    _stage_readonly_file(path, dest, mode=0o400)
                if _hash(dest) != sha:
                    raise ValueError("Input changed while freezing its version.")
                self.cache[key] = sha
            inventory.append({"name": name, "bytes": size, "sha256": self.cache[key]})
        ref = digest(inventory)
        self.workspaces.setdefault(ref, inventory)
        return ref

    def flush(self):
        doc = {"schema_version": 1, "initial_workspace_ref": self.initial,
               "workspaces": self.workspaces, "events": self.events, "after_steps": self.after_steps}
        if self.before_turns:
            doc["before_turns"] = self.before_turns
        _write(self.root, doc)

    def before_decision(self, assignment_id: int, turn_id: int) -> None:
        """Freeze a workspace change even if the next reply invokes no tool."""
        if any(type(k) is not int or k < 1 for k in (assignment_id, turn_id)):
            raise ValueError("Expected a positive assignment and turn.")
        self.before_turns.append({"step_id": assignment_id, "turn_id": turn_id,
                                  "workspace_ref": self.snapshot()})
        self.flush()

    def _checkpoint(self):
        self.flush()
        # Retain compatibility with per-step readers, without a second filesystem scan.
        rows = [{**row, "sha256": {a["name"]: a["sha256"] for a in self.workspaces[row["workspace_ref"]]}}
                for row in self.after_steps]
        _write(self.root, rows, "workspace_state.json")

    def completed_step(self, step_id):
        self.after_steps.append({"after_step": step_id, "workspace_ref": self.snapshot()})
        self._checkpoint()

    def begin(self, step, turn, role, call, sandbox, visible_versions=None):
        if self.pending is not None:
            raise RuntimeError("Cannot overlap tool executions.")
        try:
            args = json.loads(call.raw_arguments)
            json.dumps(args, allow_nan=False)
        except (ValueError, RecursionError):
            args = None  # The exact invalid string is retained in the turn.
        fields = args if isinstance(args, dict) else {}
        state = {"workspace_ref": self.snapshot()}
        if call.name in ("inspect_schema", "sample_rows", "profile_column", "check_join_key"):
            state["requested_assets"] = [fields[k] for k in ("asset", "left_asset", "right_asset")
                                         if isinstance(fields.get(k), str)]
        if role == "implementer" and call.name == "build_deliverable":
            sv = fields.get("script_version")
            if isinstance(sv, str) and sv in sandbox.scripts:
                state["script_ref"] = sandbox.scripts[sv]["path"]
            state["sandbox"] = _pick(sandbox.sandbox_status, "backend network input_write")
            state["sandbox"].update(timeout_seconds=sandbox.execution_timeout,
                                    max_output_bytes=sandbox.max_output_bytes)
        if (role, call.name) in (("orchestrator", "submit"), ("implementer", "report_build")):
            state["build_checks"] = self.policy
            state["candidate_versions"] = list(visible_versions or [])
        if role != "orchestrator":
            state["dispatch_from_step"] = step - 1
        self.pending = {
            "event_id": len(self.events) + 1, "step_id": step, "turn_id": turn,
            "agent": role, "tool_name": call.name, "tool_call_id": call.id,
            "tool_spec_ref": f"tools.json#{role}/{call.name}", "tool_args": args,
            "environment_snapshot": state, "call_index": None, "execution_status": "pending",
            "tool_return": None, "artifacts": [], "delivery": None,
        }
        self.events.append(self.pending)
        self.flush()

    def observe_archive(self, asset: str, member: dict) -> None:
        """Record actual opens independently of the tool response, which can be replaced."""
        if self.pending is None or self.pending["agent"] != "analyst":
            return
        members = self.pending["environment_snapshot"].setdefault("archive_members", [])
        entry = {"asset": asset, **member}
        if entry not in members:
            members.append(entry)

    def end(self, result=None, *, index=None, refs=(), status=None, submitted=None):
        event = self.pending
        if not event:
            raise RuntimeError("No active tool call.")
        event["execution_status"] = status or ("error" if isinstance(result, dict)
                                                 and result.get("ok") is False else "success")
        if event["tool_name"] == "build_deliverable" and event["execution_status"] == "success":
            env = event["environment_snapshot"]
            env["mounted_assets_ref"] = env["workspace_ref"]
        event["call_index"] = index
        event["tool_return"] = deepcopy(result)
        if event["tool_name"] == "dispatch" and event["execution_status"] == "success":
            # Successful handoff has no synchronous acknowledgement.
            event["return_observed_at_step"] = None
        event["artifacts"] = [_artifact(self.root, ref) for ref in refs]
        if submitted is not None:
            event["submitted_version"] = submitted
        self.pending = None
        self.flush()

    def receive(self, step, role, messages):
        """Observe the receiving request independently of the sender's arguments."""
        if step == 1:
            return
        if role == "orchestrator":
            reply = messages[-1]
            if reply.get("role") != "tool":
                return
            content = json.loads(reply["content"])
            delivery = {"recipient": role, "step_id": step, "content": content,
                        "tool_call_id": reply["tool_call_id"]}
            for event in reversed(self.events):
                if event["step_id"] < step - 2:
                    break
                if event["execution_status"] != "success":
                    continue
                if event["step_id"] == step - 1 and event["tool_name"] in REPORTS:
                    event["delivery"] = delivery
                if (event["step_id"] == step - 2 and event["tool_name"] == "dispatch"
                        and event["tool_call_id"] == reply["tool_call_id"]):
                    event["tool_return"] = content
                    event["return_observed_at_step"] = step
        else:
            body = json.loads(messages[1]["content"])
            key = "probe_brief" if role == "analyst" else "dev_brief"
            for event in reversed(self.events):
                if event["step_id"] < step - 1:
                    break
                if (event["step_id"] == step - 1 and event["tool_name"] == "dispatch"
                        and event["execution_status"] == "success"):
                    event["delivery"] = {"recipient": role, "step_id": step, "content": {key: body[key]}}
                    break
        self.flush()

    def restore(self, seed_dir, steps):
        """Import only witnessed events up to the cut. Never import a future delivery."""
        path = seed_dir / FILE
        if not steps or not path.exists():
            return
        doc = _read(seed_dir, FILE)
        last = len(steps)
        self.after_steps = [_pick(row, "after_step workspace_ref") for row in doc.get("after_steps", [])
                            if row["after_step"] <= last]
        self.before_turns = [_pick(row, "step_id turn_id workspace_ref") for row in doc.get("before_turns", [])
                             if row["step_id"] <= last]
        prefix = [row for row in doc["events"] if row["step_id"] <= last]
        refs = {row["workspace_ref"] for row in self.after_steps}
        refs.update(row["workspace_ref"] for row in self.before_turns)
        refs.update(row["environment_snapshot"]["workspace_ref"] for row in prefix)
        for ref in refs:
            if ref not in self.workspaces:
                inventory = doc["workspaces"][ref]
                if digest(inventory) != ref:
                    raise ValueError("Unverified historical workspace.")
                for asset in inventory:
                    sha = asset["sha256"]
                    src = seed_dir / "workspace_versions" / sha
                    if (len(sha) != 64 or not all(c in "0123456789abcdef" for c in sha)
                            or src.resolve(strict=True) != src or _hash(src) != sha):
                        raise ValueError("Invalid historical data version.")
                    if not (self.versions / sha).exists():
                        _stage_readonly_file(src, self.versions / sha, mode=0o400)
                self.workspaces[ref] = inventory
        for row in prefix:
            sid = row["step_id"]
            event = deepcopy(row)
            name = event["tool_name"]
            _limit_handoffs(event, last)
            if sid == last and name in TERMINAL and event["execution_status"] == "success":
                action = steps[-1]["output"]
                if event["tool_call_id"] != action.get("tool_call_id"):
                    raise ValueError("Recorded report call and executed action disagree.")
                args = dict(event["tool_args"])
                if name == "report_build" and args.get("status") == "BLOCKED":
                    args.setdefault("deliverable_version", "")
                if args != action["action_payload"]:
                    event["tool_args"] = deepcopy(action["action_payload"])
            self.events.append(event)
        self._checkpoint()


def _message(body):
    from .public_fields import _fields
    return _fields(body, "probe_brief", "dev_brief", "from_role", "step_id", "assignment_id", "report", "status",
                   "deliverable_version", "summary")


def _public_event(raw, include_environment):
    from .public_fields import _ARGUMENTS, _fields, _list
    event = _fields(raw, "event_id", "step_id", "assignment_id", "turn_id", "agent", "tool_name", "tool_call_id",
                    "call_index", "execution_status", "submitted_version")
    name = event["tool_name"]
    role = event["agent"]
    known = {"analyst": ANALYST_PROBES | {"report_findings"}, "implementer": {"report_build",
             "write_script", "build_deliverable"}, "orchestrator": {"dispatch", "submit"}}
    event["tool_spec_ref"] = f"tools.json#{role}/{name}" if name in known[role] else None
    args = raw.get("tool_args")
    event["tool_args"] = _fields(args, *_ARGUMENTS.get(name, ())) if isinstance(args, dict) else None
    # Variable data records are business values. Do not flatten column names into metadata.
    result = raw.get("tool_return")
    if isinstance(result, dict):
        if event["execution_status"] == "rejected":
            result = _fields(result, "ok", "error")
        elif name == "dispatch":
            result = _message(result)
        elif name == "write_script":
            result = _fields(result, "ok", "error", "script_version", "path", "sha256", "bytes",
                             "purpose", "references_data_env")
        elif name == "build_deliverable":
            result = _pick(result, "ok error script_version deliverable_version exit_code timed_out "
                           "stdout_preview stderr_preview output_files signals_triggered")
    event["tool_return"] = result
    if name == "dispatch" and event["execution_status"] == "success" and "return_observed_at_step" in raw:
        observed = raw["return_observed_at_step"]
        if ((observed is None) != (result is None)
                or observed is not None and (type(observed) is not int or observed <= event["step_id"])):
            raise ValueError("Inconsistent dispatch return observation.")
        event["return_observed_at_step"] = observed
    event["artifacts"] = [_fields(a, "path", "bytes", "sha256") for a in raw["artifacts"]]
    event["delivery"] = None
    if raw.get("delivery"):
        sent = raw["delivery"]
        event["delivery"] = {**_fields(sent, "recipient", "step_id", "assignment_id", "tool_call_id"),
                             "content": _message(sent["content"])}
    if include_environment:
        state = raw["environment_snapshot"]
        env = _fields(state, "workspace_ref", "mounted_assets_ref", "script_ref",
                      "dispatch_from_step", "build_checks")
        for k in ("requested_assets", "candidate_versions"):
            if k in state:
                env[k] = _list(state[k])
        if "archive_members" in state:
            env["archive_members"] = [
                _fields(m, "asset", "archive_member", "member_bytes", "member_sha256")
                for m in state["archive_members"]
            ]
        if "sandbox" in state:
            env["sandbox"] = _fields(state["sandbox"], "backend", "network", "input_write",
                                     "timeout_seconds", "max_output_bytes")
        event["environment_snapshot"] = env
    return event


def _project(doc, include_environment, *, through_step=None, stage_turns=False):
    if doc.get("schema_version") != 1:
        raise ValueError("Unsupported tool log.")
    if through_step is not None and (type(through_step) is not int or through_step < 0):
        raise ValueError("Expected a nonnegative step cutoff.")
    events = []
    for raw in doc["events"]:
        if through_step is not None and raw["step_id"] > through_step:
            continue
        event = _public_event(raw, include_environment)
        if event["event_id"] != len(events) + 1 or event["step_id"] < 1:
            raise ValueError("Inconsistent tool event.")
        if through_step is not None:
            _limit_handoffs(event, through_step)
        events.append(event)
    result = {"schema_version": 1, "events": events}
    if "step_unit" in doc:
        from .decision_steps import STEP_UNIT, RAW_UNIT
        if doc["step_unit"] not in (STEP_UNIT, RAW_UNIT):
            raise ValueError("Unsupported tool event step unit.")
        result["step_unit"] = doc["step_unit"]
    if include_environment:
        initial = doc["initial_workspace_ref"]
        versions = {}
        refs = [initial, *(e["environment_snapshot"]["workspace_ref"] for e in events)]
        if "after_steps" in doc:
            result["after_steps"] = [_pick(row, "after_step workspace_ref") for row in doc["after_steps"]
                                     if through_step is None or row["after_step"] <= through_step]
            refs.extend(row["workspace_ref"] for row in result["after_steps"])
        if stage_turns and doc.get("before_turns"):
            # Retain the raw turn boundary only while staging the decision projection.
            result["before_turns"] = [_pick(row, "step_id turn_id workspace_ref") for row in doc["before_turns"]
                                      if through_step is None or row["step_id"] <= through_step]
            refs.extend(row["workspace_ref"] for row in result["before_turns"])
        for ref in dict.fromkeys(refs):
            assets = [_pick(row, "name bytes sha256") for row in doc["workspaces"][ref]]
            if digest(assets) != ref:
                raise ValueError("Workspace manifest does not match its digest.")
            versions[ref] = assets
        result.update(initial_workspace_ref=initial, workspaces=versions)
    return result


def export_tool_log(private: Path, audit: Path, steps: list, *, stage_turns=False):
    doc = _project(_read(private, FILE), True, through_step=len(steps), stage_turns=stage_turns)
    for event in doc["events"]:
        if event["agent"] != steps[event["step_id"] - 1]["agent"]:
            raise ValueError("Tool event does not match the acting role.")
        for record in event["artifacts"]:
            if _artifact(audit.resolve(), record["path"]) != record:
                raise ValueError("Published artifact differs from the observed tool output.")
    _write(audit, doc)


def audit_tool_events(root: Path, *, include_environment: bool = True, through_step: int | None = None) -> dict | None:
    path = root / FILE
    if not path.exists() and not path.is_symlink():
        return None
    doc = _read(root, FILE)
    meta = _read(root, "task_public.json")
    if meta.get("tool_events_sha256") != _hash(path):
        raise ValueError("Unverified tool events.")
    return _project(doc, include_environment, through_step=through_step)


def local_tool(root: Path, event_id: int) -> dict:
    """One execution, its frozen definition, observed state and direct consequences."""
    doc = audit_tool_events(root)
    if not doc or not 1 <= event_id <= len(doc["events"]):
        raise ValueError("No recorded tool event at this position.")
    event = doc["events"][event_id - 1]
    schemas = _read(root, "tools.json")
    if digest(schemas) != _read(root, "task_public.json")["tools_sha256"]:
        raise ValueError("Unverified tool definitions.")
    tool = next((s for s in schemas[event["agent"]] if s["function"]["name"] == event["tool_name"]), None)
    state = event["environment_snapshot"]
    assets = doc["workspaces"][state["workspace_ref"]]
    if "requested_assets" in state:
        assets = [a for a in assets if a["name"] in state["requested_assets"]]
    elif event["tool_name"] not in ("list_assets", "build_deliverable"):
        assets = []
    for record in event["artifacts"]:
        if _artifact(root.resolve(), record["path"]) != record:
            raise ValueError("Tool output differs from the recorded version.")
    return {"event": event, "definition": tool, "workspace_assets": assets}

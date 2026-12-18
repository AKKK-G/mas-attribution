"""Access to already projected documents and read-only tool result files."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from epistemic_mas.function_calls import FunctionCall
from epistemic_mas.tool_contracts import digest
from research.auditors import _access, _packet, predict
from research.storage import save
from tests.test_auditors import reply


class AuditReferenceTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for folder in ("spec", "frozen_artifacts", "workspace_versions"):
            (self.root / folder).mkdir()
        self.spec = "spec/task_spec.txt"
        self.tips = "spec/tips.md"
        (self.root / self.spec).write_bytes("原文\r\nSecond\nLast".encode())
        (self.root / self.tips).write_text("LATER")
        self.collision = "spec/same.txt"
        (self.root / self.collision).write_text("DOCUMENT")
        data = b"WORKSPACE"
        sha = hashlib.sha256(data).hexdigest()
        (self.root / "workspace_versions" / sha).write_bytes(data)
        assets = [dict(name=self.collision, bytes=len(data), sha256=sha)]
        self.ws = digest(assets)
        self.script = "frozen_artifacts/script_v1.py"
        (self.root / self.script).write_bytes(data)
        record = dict(path=self.script, bytes=len(data), sha256=sha)
        self.steps, events = [], []
        # First event exposes the normal artifact menu. Later calls reuse an ID.
        for sid, agent, assignment, turn, tool, idx in (
                (1, "implementer", 1, 1, "write_script", 0),
                (2, "analyst", 2, 1, "sample_rows", 0),
                (3, "analyst", 2, 2, "sample_rows", 4)):
            pos = dict(step_id=sid, assignment_id=assignment, turn_id=turn, agent=agent)
            args = {"n": 1, "asset": self.collision} if sid > 1 else {"code": "WORKSPACE"}
            result = {"n": 1, "value": sid}
            call = dict(tool=tool, call_index=idx, args=args, tool_call_id="same-id")
            events.append(dict(pos, event_id=sid, tool_name=tool, tool_call_id="same-id", call_index=idx,
                               execution_status="success", environment_snapshot={"workspace_ref": self.ws},
                               tool_args=args, tool_return=result, artifacts=[record] if sid == 1 else []))
            ref = self.script
            if sid > 1:
                ref = f"frozen_artifacts/tool_res_s2_{idx}.json"
                call["result_ref"] = ref
                original = dict(tool=tool, tool_call_id="same-id", args=args, result=result)
                (self.root / ref).write_text(json.dumps(original, indent=2))
            specs = [self.collision] if sid == 1 else [self.tips] if sid == 3 else []
            self.steps.append(dict(pos, event_ids=[sid], visible_inputs={"spec_files": specs},
                                   artifacts_written=[ref], output=dict(action_type=tool, internal_tool_calls=[call])))
        self.first = "frozen_artifacts/tool_res_s2_0.json"
        self.later = "frozen_artifacts/tool_res_s2_4.json"
        save(self.root / "roles.json", {"analyst": {"duties": {"A1": "Report."}}})
        save(self.root / "trajectory.json", dict(step_unit="model_decision", steps=self.steps))
        log = self.root / "tool_events.json"
        save(log, dict(step_unit="model_decision", schema_version=1, initial_workspace_ref=self.ws,
                       workspaces={self.ws: assets}, events=events))
        save(self.root / "task_public.json", dict(tool_events_sha256=hashlib.sha256(log.read_bytes()).hexdigest()))

    def access(self, through=3, profile="full"):
        packet = _packet(self.root, self.steps[:through], profile=profile)
        return _access(self.root, profile, packet.get("tool_events", {}), 30, packet=packet)

    def read(self, access, name, **kw):
        tool = "read_artifact"
        if name.startswith("spec/"):
            tool = "read_material"
            kw.setdefault("workspace_ref", self.ws)
            kw["asset"] = name
        else:
            kw["path"] = name
        request = FunctionCall("read", tool, json.dumps(kw))
        return json.loads(access.execute(request)["content"])

    def test_authorization_is_limited_to_current_profile_and_prefix(self):
        first = self.access(2)
        self.assertEqual(self.read(first, self.first)["event_id"], 2)
        self.assertEqual(self.read(first, self.later)["error_code"], "unknown_artifact")
        self.assertEqual(self.read(first, self.tips)["error_code"], "unknown_asset")
        self.assertEqual(self.read(first, self.spec, workspace_ref="unknown")["error_code"], "unknown_workspace")
        self.assertEqual(self.read(first, self.collision)["rows"], [["WORKSPACE"]])
        self.assertEqual(self.read(first, self.script)["rows"], [["WORKSPACE"]])
        self.assertEqual(self.read(self.access(), self.tips)["rows"], [["LATER"]])
        trace = self.access(profile="trace")
        self.assertEqual([t["function"]["name"] for t in trace.tools], ["read_artifact"])
        self.assertEqual(self.read(trace, self.later)["event_id"], 3)
        self.assertFalse(self.read(trace, self.spec)["ok"])
        self.assertEqual(self.access(profile="interaction").tools, [])
        with self.assertRaises(ValueError):
            _access(self.root, "full", first.ledger, 30, packet=self.access().packet)
        legacy = _access(self.root, "full", first.ledger, 30)
        self.assertFalse(self.read(legacy, self.first)["ok"])

    def test_original_bytes_and_common_preview_modes(self):
        access = self.access()
        for name, source in ((self.spec, "spec"), (self.later, "tool_result")):
            with self.subTest(source=source):
                data = (self.root / name).read_bytes()
                lines = data.decode().splitlines()
                page = self.read(access, name, mode="page", offset=1, limit=1)
                self.assertEqual(page["source"], source)
                self.assertNotIn("workspace_ref", page)
                self.assertEqual(page["sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(page["bytes"], len(data))
                self.assertEqual(page["rows"], [[lines[1]]])
                self.assertEqual(self.read(access, name, mode="count")["total_rows"], len(lines))
                self.assertEqual(self.read(access, name, mode="tail", limit=1)["rows"], [[lines[-1]]])

    def test_reference_options_cannot_be_silently_discarded(self):
        access = self.access()
        for name in (self.spec, self.first):
            result = self.read(access, name, source="spec", event_id=2)
            self.assertEqual(result["errors"], [dict(code="unexpected_argument", argument=k)
                                                for k in ("event_id", "source")])
            self.assertNotIn("rows", result)
            self.assertEqual(self.read(access, name, mode="schema")["errors"], [
                dict(code="argument_not_applicable", argument="mode", allowed_values=["page", "count", "tail"])])

    def test_result_menu_opens_only_when_first_result_becomes_visible(self):
        log = self.root / "tool_events.json"
        data = json.loads(log.read_bytes())
        data["events"][0]["artifacts"] = []
        save(log, data)
        save(self.root / "task_public.json", dict(tool_events_sha256=hashlib.sha256(log.read_bytes()).hexdigest()))
        self.assertEqual(self.access(1, "trace").tools, [])
        early = self.access(2, "trace")
        self.assertEqual([t["function"]["name"] for t in early.tools], ["read_artifact"])
        self.assertEqual(self.read(early, self.first)["event_id"], 2)
        self.assertEqual(self.read(early, self.later)["error_code"], "unknown_artifact")

    def test_reject_unverified_references_and_changed_files(self):
        access = self.access()
        for name in ("spec/./task_spec.txt", "spec/../roles.json", "frozen_artifacts/./tool_res_s2_0.json",
                     "frozen_artifacts/tool_res_s3_4.json", self.first + "/.."):
            self.assertFalse(self.read(access, name)["ok"])
        spec = self.root / self.spec
        spec.write_text("SECRET")
        self.assertFalse(self.read(access, self.spec)["ok"])
        path = self.root / self.first
        raw = path.read_text()
        for corrupt in (raw.replace('"n": 1', '"n": true'), raw.replace('"n": 1', '"n": "SECRET", "n": 1'),
                        raw.replace('"value": 2', '"value": 2, "hidden": "SECRET"'),
                        (self.root / self.later).read_text()):
            path.write_text(corrupt)
            result = self.read(access, self.first)
            self.assertFalse(result["ok"])
            self.assertNotIn("SECRET", json.dumps(result))
        path.unlink()
        alias = self.root / "other.json"
        alias.write_text(raw)
        path.symlink_to(alias)
        self.assertFalse(self.read(access, self.first)["ok"])
        path.unlink()
        path.hardlink_to(alias)
        self.assertFalse(self.read(access, self.first)["ok"])

    def test_full_invocation_passes_packet_to_tool_handler(self):
        calls = [FunctionCall("spec", "read_material", json.dumps(dict(workspace_ref=self.ws, asset=self.spec))),
                 FunctionCall("probe", "read_artifact", json.dumps(dict(path=self.later)))]
        client = Mock(provider="offline")
        client.complete.side_effect = [{"tool_calls": [c.assistant_call() for c in calls]}, reply()]
        result = predict(self.root, "all_at_once", client)
        self.assertEqual(result["read_calls"], 2)
        history = client.complete.call_args.kwargs["messages"]
        self.assertEqual([json.loads(m["content"])["source"] for m in history if m["role"] == "tool"],
                         ["spec", "tool_result"])

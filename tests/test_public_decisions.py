"""Offline projection checks shared by fresh exports and staged old audit files."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from epistemic_mas.export import export_public_bundle, project_bundle
from epistemic_mas.function_calls import FunctionCall
from epistemic_mas.llm_client import LLMTruncatedResponse
from epistemic_mas.prompts import load_prompts
from epistemic_mas.public_fields import public_steps
from epistemic_mas.tool_contracts import current_schemas, digest
from epistemic_mas.tool_log import ToolLog, audit_tool_events
from epistemic_mas.turn_log import TurnLog, local_turn
from tests.test_export_boundaries import read, write
from tests.test_protocol import ANALYZE, PROBE, call


class DecisionProjectionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        private = self.private = self.root / "private"
        self.audit = self.root / "audit"
        for folder in ("data", "spec", "frozen_artifacts"):
            (private / folder).mkdir(parents=True)
        (private / "spec/task_spec.txt").write_bytes("原文\r\n".encode())
        schemas = current_schemas()
        turns = TurnLog(private)
        tools = ToolLog(private, [], "advisory")

        def decide(assignment, actor, response, history, *, final=False):
            menu = schemas[actor][-1:] if final else schemas[actor]
            turns.capture(assignment, actor, history, menu, lambda: response)
            return FunctionCall.from_message(response)

        dispatch, = decide(1, "orchestrator", ANALYZE, [])
        tools.begin(1, 1, "orchestrator", dispatch, None)
        tools.end()
        tools.completed_step(1)
        messages = [{"role": "system", "content": "Check."}, {"role": "user", "content": json.dumps(
            {"probe_brief": "Inspect data.csv", "dispatch_from_step": 1})}]
        tools.receive(2, "analyst", messages)
        with self.assertRaises(LLMTruncatedResponse):
            turns.capture(2, "analyst", messages, schemas["analyst"], Mock(side_effect=LLMTruncatedResponse()))
        batch = call("list_assets")
        batch["tool_calls"].extend(PROBE["tool_calls"])
        probes = decide(2, "analyst", batch, messages)
        messages.append(batch)
        calls, refs = [], []
        for i, probe in enumerate(probes):
            tools.begin(2, 2, "analyst", probe, None)
            result = {"rows": [{"step_id": 777, "name": "真实数据"}]}
            tools.end(result, index=i)
            messages.append(probe.reply(result))
            ref = f"frozen_artifacts/row_{i}.json"
            write(private / ref, result)
            refs.append(ref)
            calls.append(dict(call_index=i, tool=probe.name, tool_call_id=probe.id,
                              args=json.loads(probe.raw_arguments), result_ref=ref))

        # The workspace changes after a completed batch. A no-call response
        # intervenes before the next snapshot.
        decide(2, "analyst", {"role": "assistant", "content": "Invalid reply."}, messages)
        (private / "data/new.csv").write_text("x\n42\n")
        report, = decide(2, "analyst", call("report_findings", report="Later report."), messages, final=True)
        tools.begin(2, 4, "analyst", report, None)
        tools.end()
        tools.completed_step(2)
        steps = [
            dict(step_id=1, agent="orchestrator", visible_inputs={"visible_prior_steps": []},
                 output=dict(action_type=dispatch.name, tool_call_id=dispatch.id,
                             action_payload=json.loads(dispatch.raw_arguments))),
            dict(step_id=2, agent="analyst", artifacts_written=refs,
                 visible_inputs=dict(dispatch_from_step=1, tool_result_refs=refs),
                 output=dict(action_type=report.name, tool_call_id=report.id,
                             action_payload=json.loads(report.raw_arguments), internal_tool_calls=calls,
                             rejected_actions=[dict(step_id=2, agent="analyst", tool="(invalid call)",
                                                    reason="Need a valid call.")]))]
        write(private / "private_run_record.json", dict(
            **load_prompts().snapshot(), benchmark_domain="local", submitted_version=None,
            tool_schemas=schemas, tools_sha256=digest(schemas), steps=steps))

    def test_complete_turns_only_and_no_future_evidence(self):
        before = {p: p.read_bytes() for p in self.private.glob("*.json")}
        meta = export_public_bundle(self.private, self.audit, "test")
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        trace = read(self.audit / "trajectory.json")
        self.assertEqual(trace["step_unit"], "model_decision")
        self.assertEqual(trace["num_steps"], 4)
        self.assertEqual(public_steps(trace["steps"]), trace["steps"])
        first, batch, invalid, final = trace["steps"]
        self.assertEqual(batch["event_ids"], [2, 3])
        self.assertEqual([c["call_index"] for c in batch["output"]["internal_tool_calls"]], [0, 1])
        self.assertEqual(batch["visible_inputs"]["tool_result_refs"], [])
        self.assertEqual(invalid["visible_inputs"]["tool_result_refs"], batch["artifacts_written"])
        self.assertEqual(invalid["event_ids"], [])
        self.assertEqual(invalid["output"]["rejected_actions"][0]["step_id"], 3)
        self.assertEqual(final["visible_inputs"]["tools_by_turn"], [["report_findings"]])
        self.assertNotIn("Later report.", json.dumps([first, batch, invalid]))
        self.assertNotIn("Need a valid call.", json.dumps(batch))
        self.assertEqual([e["order"] for e in read(self.audit / "blade_view.json")["events"]], [1, 2, 3, 4])
        model = read(self.audit / "model_turns.json")
        self.assertEqual([row["step_id"] for row in model["turns"]], [1, None, 2, 3, 4])
        self.assertEqual(model["messages"], read(self.private / "model_turns.json")["messages"])
        self.assertEqual(local_turn(self.audit, 2)["retry_of"], 1)
        with self.assertRaises(ValueError):
            local_turn(self.audit, 2, 1)
        log = audit_tool_events(self.audit)
        self.assertEqual([e["step_id"] for e in log["events"]], [1, 2, 2, 4])
        self.assertEqual(log["events"][1]["tool_return"]["rows"][0]["step_id"], 777)
        old = log["initial_workspace_ref"]
        new = log["events"][-1]["environment_snapshot"]["workspace_ref"]
        self.assertNotEqual(old, new)
        self.assertEqual([s["workspace_ref"] for s in log["after_steps"]], [old, old, old, new])
        self.assertEqual([s["workspace_ref"] for s in read(self.audit / "workspace_state.json")],
                         [old, old, old, new])
        self.assertNotIn(new, audit_tool_events(self.audit, through_step=3)["workspaces"])
        for name in ("tool_events", "model_turns", "workspace_state"):
            data = (self.audit / f"{name}.json").read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), meta[name + "_sha256"])

    def test_staged_metadata_reuses_the_same_projection_without_materials(self):
        staged = self.root / "staged"
        with patch("epistemic_mas.export.project_bundle", return_value={}):
            export_public_bundle(self.private, staged, "test", include_materials=False)
        # No artifact tree is needed to renumber the metadata.
        metadata = self.root / "metadata"
        metadata.mkdir()
        for path in staged.glob("*.json"):
            (metadata / path.name).write_bytes(path.read_bytes())
        project_bundle(metadata, self.private)
        export_public_bundle(self.private, self.audit, "test")
        expected = {p.name: read(p) for p in self.audit.glob("*.json")}
        self.assertEqual({p.name: read(p) for p in metadata.iterdir()}, expected)
        project_bundle(metadata, self.private)
        self.assertEqual({p.name: read(p) for p in metadata.iterdir()}, expected)

        events = staged / "tool_events.json"
        events.write_bytes(events.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            project_bundle(staged, self.private)
        self.assertNotIn("step_unit", read(staged / "trajectory.json"))

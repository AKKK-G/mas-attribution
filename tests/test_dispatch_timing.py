"""Separate the dispatch decision, specialist delivery and observed return."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

from epistemic_mas.export import export_public_bundle
from epistemic_mas.three_role_runner import ThreeRoleEpistemicRunner, restore_prefix
from epistemic_mas.tool_log import audit_tool_events, local_tool
from epistemic_mas.turn_log import local_turn
from research.auditors import _packet
from tests.test_protocol import ANALYZE, BLOCKED, BUILD, PREFIX, READY, SUBMIT, WRITE, call, scripted


@unittest.skipUnless(sys.platform == "darwin", "Requires the local macOS sandbox")
class DispatchTimingTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        inputs = self.root / "inputs"
        inputs.mkdir()
        (inputs / "data.csv").write_text("amount\n42\n")
        self.task = dict(task_id="timing", input_dir=str(inputs), question="Copy the table.",
                         expected_output_filename="result.csv")

    def runner(self, name, limit, *actions):
        return ThreeRoleEpistemicRunner(self.task, self.root / name, scripted(*actions),
                                        max_assignments=limit)

    def check_dispatch(self, event, end, *, sent, received):
        self.assertEqual(event["step_id"], sent)
        self.assertEqual(event["return_observed_at_step"], received if end >= received else None)
        if end > sent:
            self.assertEqual(event["delivery"]["step_id"], sent + 1)
            self.assertEqual(event["delivery"]["content"]["dev_brief"], event["tool_args"]["brief"])
        else:
            self.assertIsNone(event["delivery"])
        if end >= received:
            self.assertEqual(event["tool_return"]["step_id"], received - 1)
            self.assertEqual(event["tool_return"]["status"], "READY")
        else:
            self.assertIsNone(event["tool_return"])

    def test_retry_and_success_with_reused_call_id_at_each_cut(self):
        invalid = call("dispatch", target_role="implementer", brief="")
        for end in (3, 4, 5):
            with self.subTest(end=end):
                runner = self.runner(f"run{end}", end, *PREFIX[:3], invalid, PREFIX[3], WRITE, BUILD, READY, SUBMIT)
                runner.run_interaction()
                view = self.root / f"view{end}"
                export_public_bundle(runner.run_dir, view, "timing")
                events = audit_tool_events(view)["events"]
                first, rejected, sent = [e for e in events if e["tool_name"] == "dispatch"]
                self.assertEqual(len({e["tool_call_id"] for e in (first, rejected, sent)}), 1)
                self.assertEqual(first["return_observed_at_step"], 4)
                self.assertEqual(rejected["step_id"], 4)
                self.assertEqual(rejected["execution_status"], "rejected")
                self.assertFalse(rejected["tool_return"]["ok"])
                self.assertIsNone(rejected["delivery"])
                through = {3: 5, 4: 8, 5: 9}[end]
                self.check_dispatch(sent, through, sent=5, received=9)
                self.check_dispatch(local_tool(view, sent["event_id"])["event"], through, sent=5, received=9)
                messages = local_turn(view, 5, 2)["messages"]
                replies = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
                # New live messages use the same report decisions as the audit ledger.
                self.assertEqual(replies, [dict(from_role="analyst", step_id=3, report="The column is amount."),
                                           rejected["tool_return"]])
                self.assertEqual(first["tool_return"], dict(replies[0], assignment_id=2, step_id=3))
                if end == 5:
                    received = json.loads(local_turn(view, 9)["messages"][-1]["content"])
                    self.assertEqual(received["step_id"], 8)
                    self.assertEqual(dict(received, assignment_id=4, step_id=8), sent["tool_return"])

    def test_restore_removes_later_observations_and_collects_branch_reply(self):
        seed = self.runner("seed", 5, *PREFIX, WRITE, BUILD, READY, SUBMIT)
        record = seed.run_interaction()
        for end in (3, 4, 5):
            with self.subTest(end=end):
                branch = self.runner(f"fork{end}", 5, BLOCKED, ANALYZE)
                restore_prefix(branch, seed.run_dir, record, end)
                events = json.loads((branch.run_dir / "tool_events.json").read_text())["events"]
                dispatch = next(e for e in events if e["step_id"] == 3)
                self.check_dispatch(dispatch, end, sent=3, received=5)
                if end >= 4:
                    report = next(e for e in events if e["tool_name"] == "report_build")
                    if end == 4:
                        self.assertIsNone(report["delivery"])
                    else:
                        self.assertEqual(report["delivery"]["content"], dispatch["tool_return"])
                if end == 3:
                    branch.run_interaction()
                    view = self.root / "fork_view"
                    export_public_bundle(branch.run_dir, view, "fork")
                    sent = local_tool(view, dispatch["event_id"])["event"]
                    self.assertEqual(sent["return_observed_at_step"], 6)
                    self.assertEqual(sent["tool_return"]["status"], "BLOCKED")
                    self.assertEqual(sent["tool_return"]["deliverable_version"], "")

    def test_completed_log_only_exposes_observations_at_the_selected_step(self):
        seed = self.runner("complete", 5, *PREFIX, WRITE, BUILD, READY, SUBMIT)
        seed.run_interaction()
        view = self.root / "view"
        export_public_bundle(seed.run_dir, view, "timing")
        steps = json.loads((view / "trajectory.json").read_text())["steps"]
        for profile in ("trace", "full"):
            for end in range(4, 9):
                with self.subTest(profile=profile, end=end):
                    packet = _packet(view, steps[:end], profile=profile)
                    log = packet["tool_events"]
                    self.assertEqual(max(e["step_id"] for e in log["events"]), end)
                    self.check_dispatch(next(e for e in log["events"] if e["step_id"] == 4), end,
                                        sent=4, received=8)
                    if end == 4:
                        self.assertNotIn("frozen_artifacts/script_v1.py", json.dumps(packet))
                    if end == 7:
                        report = next(e for e in log["events"] if e["tool_name"] == "report_build")
                        self.assertIsNone(report["delivery"])
                    if profile == "full":
                        for rows in (packet["workspace_state"], log["after_steps"]):
                            self.assertEqual([r["after_step"] for r in rows], list(range(1, end + 1)))

    def test_legacy_return_without_timestamp_stays_undated(self):
        seed = self.runner("legacy", 5, *PREFIX, WRITE, BUILD, READY, SUBMIT)
        seed.run_interaction()
        path = seed.run_dir / "tool_events.json"
        doc = json.loads(path.read_text())
        for event in doc["events"]:
            event.pop("return_observed_at_step", None)
        path.write_text(json.dumps(doc))
        view = self.root / "legacy_view"
        export_public_bundle(seed.run_dir, view, "legacy")
        sent = local_tool(view, 4)["event"]
        self.assertEqual(sent["tool_return"]["status"], "READY")
        self.assertIsNone(sent.get("return_observed_at_step"))
        for through in range(4, 8):
            self.assertIsNone(audit_tool_events(view, through_step=through)["events"][3]["tool_return"])
        self.assertEqual(audit_tool_events(view, through_step=8)["events"][3]["tool_return"], sent["tool_return"])

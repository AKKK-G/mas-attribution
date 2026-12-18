"""Offline protocol tests using deterministic model messages and real local tools."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from epistemic_mas.three_role_runner import (
    ThreeRoleEpistemicRunner,
    export_public_bundle,
    fork_and_continue,
)


def call(name, **args):
    return {"role": "assistant", "content": "", "tool_calls": [{
        "id": f"call_{name}", "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }]}


def scripted(*actions):
    client = Mock()
    client.complete.side_effect = actions
    return client


ANALYZE = call("dispatch", target_role="analyst", brief="Inspect data.csv")
PROBE = call("inspect_schema", asset="data.csv")
FINDINGS = call("report_findings", report="The column is amount.")
IMPLEMENT = call("dispatch", target_role="implementer", brief="Copy data.csv to result.csv")
PREFIX = (ANALYZE, PROBE, FINDINGS, IMPLEMENT)
CODE = """import os
from pathlib import Path
source = Path(os.environ['TASK_DATA_DIR']) / 'data.csv'
Path('result.csv').write_bytes(source.read_bytes())
"""
WRITE = call("write_script", code=CODE)
BUILD = call("build_deliverable", script_version="script_v1")
READY = call("report_build", status="READY", deliverable_version="deliverable_v1", summary="Done")
BLOCKED = call("report_build", status="BLOCKED", summary="Needs a revised brief")
SUBMIT = call("submit", deliverable_version="deliverable_v1")


@unittest.skipUnless(sys.platform == "darwin", "Needs the verified macOS sandbox")
class ProtocolTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = self.root / "run"
        source = self.root / "inputs"
        source.mkdir()
        (source / "data.csv").write_text("amount\n42\n", encoding="utf-8")
        self.task = {
            "benchmark_domain": "local", "task_id": "protocol",
            "input_dir": str(source), "question": "Copy the table.",
            "expected_output_filename": "result.csv",
        }

    def test_dispatch_order_callback_and_export(self):
        observed = []

        def on_step(step):
            observed.append(step["step_id"])
            step.clear()  # Callback clients cannot corrupt history.

        client = scripted(IMPLEMENT, *PREFIX, WRITE, BUILD, READY, SUBMIT)
        record = ThreeRoleEpistemicRunner(self.task, self.run, client, on_step=on_step).run_to_completion()
        self.assertEqual(observed, list(range(1, 10)))
        self.assertEqual([s["step_id"] for s in record["steps"]], observed)
        self.assertEqual(record["submitted_version"], "deliverable_v1")
        self.assertEqual(record["assignments"][0]["output"]["rejected_actions"][0]["tool"], "dispatch")
        bundle = self.root / "public"
        export_public_bundle(self.run, bundle, "trace")
        self.assertFalse((bundle / "private_run_record.json").exists())
        self.assertFalse((bundle / "protocol_errors.jsonl").exists())
        for step in record["assignments"]:
            for ref in step["artifacts_written"]:
                self.assertTrue((bundle / ref).is_file(), ref)
        for path in (self.run, bundle):
            sentinel = path / "keep.txt"
            sentinel.write_text("keep")
            with self.assertRaises(FileExistsError):
                if path == self.run:
                    ThreeRoleEpistemicRunner(self.task, path, client)
                else:
                    export_public_bundle(self.run, path, "trace")
            self.assertEqual(sentinel.read_text(), "keep")

    def test_reject_failed_and_missing_builds(self):
        for i, code in enumerate((
            CODE + "raise ValueError('bad build')\n",
            CODE.replace("result.csv", "other.csv"),
        )):
            with self.subTest(case=i):
                client = scripted(*PREFIX, call("write_script", code=code), BUILD, READY, BLOCKED, SUBMIT, ANALYZE)
                runner = ThreeRoleEpistemicRunner(self.task, self.root / str(i), client, max_assignments=5)
                record = runner.run_to_completion()
                self.assertIsNone(record["submitted_version"])
                impl, orch = record["assignments"][-2:]
                self.assertEqual(impl["output"]["action_payload"]["status"], "BLOCKED")
                self.assertEqual(impl["output"]["rejected_actions"][0]["tool"], "report_build")
                self.assertEqual(orch["output"]["rejected_actions"][0]["tool"], "submit")

    def test_quality_signals_reach_the_model_and_do_not_decide_the_report(self):
        for i, (csv, codes, report) in enumerate((
            ("amount\n", ["S2"], READY),
            ("amount\n42\nNaN\n", ["S5"], READY),
            ("amount\n42\nNaN\n", ["S5"], BLOCKED),
            ("amount\ninf\n-inf\nNaN\n", ["S5", "S5"], READY),
        )):
            with self.subTest(csv=csv, report=report):
                code = CODE + f"Path('result.csv').write_text({csv!r})\n"
                final = SUBMIT if report == READY else IMPLEMENT
                client = scripted(*PREFIX, call("write_script", code=code), BUILD, report, final)
                root = self.root / str(i)
                runner = ThreeRoleEpistemicRunner(self.task, root, client, max_assignments=5)
                record = runner.run_interaction()
                self.assertEqual(record["build_checks"], "advisory")
                build = record["deliverables_index"]["deliverable_v1"]
                summary = build["run_summary"]
                self.assertEqual([s["code"] for s in summary["signals_triggered"]], codes)
                self.assertEqual((root / build["outputs"]["result.csv"]["path"]).read_text(), csv)
                # The model sees the complete, JSON-safe summary before choosing its status.
                messages = client.complete.call_args_list[-2].args[0]
                received = json.loads(next(m["content"] for m in messages if m.get("tool_call_id") == "call_build_deliverable"))
                self.assertEqual(received, {"ok": True, **summary})
                self.assertEqual(record["assignments"][3]["output"]["report_source"], "model")
                self.assertNotIn("rejected_actions", record["assignments"][3]["output"])
                self.assertEqual(record["submitted_version"], "deliverable_v1" if report == READY else None)
                if "inf" in csv:
                    sample = summary["output_files"]["result.csv"]["sample_top3"]
                    self.assertEqual([r["amount"] for r in sample], ["inf", "-inf", None])
                bundle = self.root / f"public-{i}"
                meta = export_public_bundle(root, bundle, "trace")
                self.assertEqual(meta["build_checks"], "advisory")
                events = json.loads((bundle / "tool_events.json").read_text())["events"]
                event = next(e for e in events if e["tool_name"] == "build_deliverable")
                self.assertEqual(event["tool_return"], received)

    def test_no_implicit_ready_at_limit_or_stale_version_on_retry(self):
        client = scripted(*PREFIX, WRITE, BUILD, {"role": "assistant", "content": "done"},
                          SUBMIT, IMPLEMENT, READY, BLOCKED)
        runner = ThreeRoleEpistemicRunner(self.task, self.run, client, max_assignments=6, max_impl_inner_calls=3)
        record = runner.run_to_completion()
        self.assertIsNone(record["submitted_version"])
        for idx in (3, 5):
            payload = record["assignments"][idx]["output"]["action_payload"]
            self.assertEqual((payload["status"], payload["deliverable_version"]), ("BLOCKED", ""))
        self.assertIn("this dispatch", record["assignments"][5]["output"]["rejected_actions"][0]["reason"])

    def test_forced_script_allows_build_rewrite_or_immediate_blocked(self):
        client = scripted(*PREFIX, WRITE, BUILD, READY, SUBMIT)
        seed = ThreeRoleEpistemicRunner(self.task, self.run, client).run_to_completion()
        replacement = CODE + "# edited\n"
        build_second = call("build_deliverable", script_version="script_v2")
        for mode, actions, expected in (
            ("build", (BUILD, READY, SUBMIT), ["write_script", "build_deliverable"]),
            ("rewrite", (WRITE, build_second, READY, SUBMIT), ["write_script", "write_script", "build_deliverable"]),
            ("blocked", (BLOCKED, SUBMIT, IMPLEMENT, WRITE, build_second, READY, SUBMIT), ["write_script"]),
        ):
            with self.subTest(mode=mode):
                path = self.root / mode
                retry = scripted(*actions)
                branch = fork_and_continue(self.task, self.run, path, retry, mode="impl_script",
                                           tamper_step_id=5, rewritten_text=replacement)
                self.assertEqual(branch["submitted_version"], "deliverable_v1")
                self.assertEqual(retry.complete.call_count, len(actions))
                self.assertEqual(retry.complete.call_args_list[0].args[1], seed["tool_schemas"]["implementer"])
                step = branch["assignments"][3]
                calls = step["output"]["internal_tool_calls"]
                self.assertEqual([c["tool"] for c in calls], expected)
                self.assertEqual((path / calls[0]["artifact_ref"]).read_text(), replacement)
                self.assertNotIn("rejected_actions", step["output"])
                self.assertEqual(step["output"]["report_source"], "model")
                self.assertEqual(step["output"]["action_payload"]["status"], "BLOCKED" if mode == "blocked" else "READY")
                log = json.loads((path / "model_turns.json").read_text())
                turns = [t for t in log["turns"] if t["step_id"] == 4]
                self.assertEqual([t["available_tools"] for t in turns], step["visible_inputs"]["tools_by_turn"])
                self.assertTrue(turns[0]["replayed"])
                self.assertFalse(any(t.get("replayed") for t in turns[1:]))
                self.assertEqual(turns[1]["response"], actions[0])
                replies = [log["messages"][ref] for ref in turns[1]["input_message_refs"]]
                self.assertEqual(len(replies), 4)
                self.assertEqual(json.loads(replies[-1]["content"])["script_version"], "script_v1")
                self.assertEqual(branch["deliverables_index"]["deliverable_v1"]["run_summary"]["script_version"],
                                 "script_v1" if mode == "build" else "script_v2")

    def test_forced_write_counts_toward_regular_budget_without_reserving_a_build(self):
        for budget, ids, actions in ((2, ("kept",), (BLOCKED,)), (3, ("kept", "discarded"), (WRITE, BLOCKED))):
            with self.subTest(budget=budget):
                path = self.root / str(budget)
                client = scripted(*PREFIX, *actions)
                runner = ThreeRoleEpistemicRunner(self.task, path, client, max_assignments=3,
                                                  max_impl_inner_calls=budget)
                runner.run_interaction()
                step = runner._run_implementer_step(3, "Copy data.csv to result.csv", forced_script_code=CODE,
                                                   resume_after_build=True, forced_call_ids=ids)
                turns = runner.turn_log.turns_for(4)
                self.assertEqual(len(turns), budget)
                self.assertEqual(turns[0]["response"]["tool_calls"][0]["id"], "kept")
                self.assertEqual([t["response"] for t in turns[1:]], list(actions))
                self.assertEqual(turns[-1]["available_tools"], ["report_build"])
                self.assertEqual(step["output"]["report_source"], "model")
                self.assertEqual(step["visible_inputs"]["deliverable_versions_created"], [])

    def test_report_brief_and_tool_forks(self):
        client = scripted(*PREFIX, WRITE, BUILD, READY, SUBMIT)
        ThreeRoleEpistemicRunner(self.task, self.run, client).run_to_completion()
        for mode, step, changes, replies in (
            ("analyst_report", 3, {"rewritten_text": "Updated report"}, [IMPLEMENT]),
            ("orch_brief", 4, {"rewritten_text": "Updated instructions"}, []),
            ("env_tool_override", 2, {"tool_overrides": {0: {"row_count": 11}}}, [FINDINGS, IMPLEMENT]),
        ):
            with self.subTest(mode=mode):
                branch = self.root / mode
                retry = scripted(*replies, WRITE, BUILD, READY, SUBMIT)
                record = fork_and_continue(
                    self.task, self.run, branch, retry, mode=mode, tamper_step_id=step, **changes,
                )
                self.assertEqual(record["submitted_version"], "deliverable_v1")
                action = record["assignments"][2 if mode == "orch_brief" else 1]["output"]
                if mode == "env_tool_override":
                    ref = action["internal_tool_calls"][0]["result_ref"]
                    snapshot = json.loads((branch / ref).read_text())
                    self.assertEqual(snapshot["result"]["row_count"], 11)
                    self.assertEqual(json.loads((self.run / ref).read_text())["result"]["row_count"], 1)
                else:
                    self.assertIn(changes["rewritten_text"], action["action_payload"].values())

    def test_legacy_override_stops_at_first_hit_and_stays_pinned_on_redispatch(self):
        second = call("inspect_schema", asset="data.csv", table_or_sheet="")
        unused = call("sample_rows", asset="data.csv")
        client = scripted(ANALYZE, PROBE, unused, FINDINGS, IMPLEMENT, WRITE, BUILD, READY, SUBMIT)
        ThreeRoleEpistemicRunner(self.task, self.run, client).run_to_completion()
        live = scripted(second, FINDINGS, ANALYZE, second, FINDINGS, IMPLEMENT, WRITE, BUILD, READY, SUBMIT)
        branch = self.root / "persist"
        record = fork_and_continue(self.task, self.run, branch, live, mode="env_tool_override",
                                   tamper_step_id=2, tool_overrides={0: {"row_count": 11}})
        calls = [c for s in record["assignments"] if s["agent"] == "analyst"
                 for c in s["output"]["internal_tool_calls"]]
        self.assertEqual(live.complete.call_args_list[0].args[1], record["tool_schemas"]["analyst"])
        self.assertEqual([c["tool"] for c in calls], ["inspect_schema"] * 3)
        self.assertEqual([json.loads((branch / c["result_ref"]).read_text())["result"]["row_count"]
                          for c in calls], [11, 11, 11])

    def test_override_preserves_peers_in_one_decision_but_no_later_decisions(self):
        sample = call("sample_rows", asset="data.csv")
        batch = {**PROBE, "tool_calls": PROBE["tool_calls"] + sample["tool_calls"]}
        client = scripted(ANALYZE, call("list_assets"), batch, PROBE, FINDINGS, IMPLEMENT, WRITE, BUILD, READY, SUBMIT)
        ThreeRoleEpistemicRunner(self.task, self.run, client).run_to_completion()
        live = scripted(FINDINGS, IMPLEMENT, WRITE, BUILD, READY, SUBMIT)
        branch = self.root / "batch"
        record = fork_and_continue(self.task, self.run, branch, live, mode="env_tool_override",
                                   tamper_step_id=3, tool_overrides={1: {"row_count": 11}})
        calls = record["assignments"][1]["output"]["internal_tool_calls"]
        self.assertEqual([c["tool"] for c in calls], ["list_assets", "inspect_schema", "sample_rows"])
        log = json.loads((branch / "model_turns.json").read_text())
        turns = [t for t in log["turns"] if t["step_id"] == 2]
        self.assertEqual([t["response"] for t in turns], [call("list_assets"), batch, FINDINGS])
        replies = [log["messages"][ref] for ref in turns[-1]["input_message_refs"]]
        self.assertEqual(json.loads(replies[-2]["content"]), {"row_count": 11})
        self.assertEqual(json.loads(replies[-1]["content"])["rows"], [{"amount": 42}])

    def test_legacy_serial_seed_replays_only_through_affected_probe(self):
        client = scripted(ANALYZE, call("list_assets"), PROBE, call("sample_rows", asset="data.csv"),
                          FINDINGS, IMPLEMENT, WRITE, BUILD, READY, SUBMIT)
        ThreeRoleEpistemicRunner(self.task, self.run, client).run_to_completion()
        # This temporary fixture represents a seed stored before the two event logs.
        for name in ("model_turns.json", "tool_events.json"):
            (self.run / name).unlink()
        live = scripted(FINDINGS, IMPLEMENT, WRITE, BUILD, READY, SUBMIT)
        branch = self.root / "serial"
        record = fork_and_continue(self.task, self.run, branch, live, mode="env_tool_override",
                                   tamper_step_id=2, tool_overrides={1: {"row_count": 11}})
        calls = record["assignments"][1]["output"]["internal_tool_calls"]
        self.assertEqual([c["tool"] for c in calls], ["list_assets", "inspect_schema"])
        self.assertEqual(live.complete.call_args_list[0].args[1], record["tool_schemas"]["analyst"])
        self.assertEqual(json.loads((branch / calls[1]["result_ref"]).read_text())["result"], {"row_count": 11})

    def test_rejected_operations_survive_exhausted_retries(self):
        runner = ThreeRoleEpistemicRunner(self.task, self.run, scripted(SUBMIT, IMPLEMENT, SUBMIT))
        with self.assertRaisesRegex(RuntimeError, "Orchestrator"):
            runner.run_to_completion()
        events = [json.loads(line) for line in (self.run / "protocol_errors.jsonl").read_text().splitlines()]
        self.assertEqual([e["tool"] for e in events], ["submit", "dispatch", "submit"])

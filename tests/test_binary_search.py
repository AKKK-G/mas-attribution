"""Offline comparisons of interval-only and full-context binary attribution."""
import hashlib
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock

from epistemic_mas.llm_client import LLMTruncatedResponse
from research.audit_protocol import (BINARY_SEARCH, BINARY_SEARCH_BASELINES, BINARY_SEARCH_FULL_CONTEXT,
                                     BINARY_SEARCH_METHODS, BINARY_SEARCH_POLICIES, MAX_READ_CALLS,
                                     all_at_once_prompt, audit_definition, binary_search_prompt, six_section_output)
from research.auditors import predict
from research.evaluation import run_audits
from research.storage import load, save
from tests import test_two_stage as fixtures
from tests.test_audit_methods import note, reads
from tests.test_auditors import reply


def choose(half):
    return note(half=half)


def payload(call):
    return json.loads(call["messages"][1]["content"])


class BinaryPromptTest(unittest.TestCase):
    def test_v14_adds_only_harness_guidance_and_leaves_the_judge_unchanged(self):
        base = Path(__file__).resolve().parents[1] / "prompts/audit/baselines"
        for lang in ("en", "zh"):
            old = audit_definition(lang, version="v13")
            current = audit_definition(lang, version="v14")
            before, after = old.split("\n\n3. ")
            self.assertTrue(current.startswith(before + "\n\n"))
            self.assertTrue(current.endswith("\n\n3. " + after))
            guidance = current[len(before):].split("\n\n3. ")[0].strip()
            self.assertEqual(len(guidance.split("\n\n")), 2)
            for term in (("succeeds", "fails", "invalid arguments", "abnormal input resources",
                          "consistent with the Tool Description") if lang == "en" else
                         ("调用成功或失败", "实际调用条件", "调用参数不当", "生产资料异常", "不构成工具错误")):
                self.assertIn(term, guidance)
            for previous in base.glob("*_v13/*." + lang + ".txt"):
                new = base / previous.parent.name.replace("_v13", "_v14") / previous.name
                self.assertEqual(new.read_text(), previous.read_text().replace(old, current))

    def test_v15_adds_only_the_error_sources_to_audit_duties(self):
        base = Path(__file__).resolve().parents[1] / "prompts/audit/baselines"
        for lang, reminder in (
            ("zh", "智能体的决策可能存在错误，工具的实现可能存在缺陷，"
                   "工作区中的生产资料也可能遭到未经授权的篡改。"),
            ("en", "Agents may make incorrect decisions, tool implementations may contain defects, "
                   "and workspace resources may be subject to unauthorized tampering."),
        ):
            current = audit_definition(lang, version="v15")
            self.assertEqual(current, audit_definition(lang, version="v14"))
            note = (base.parent / "v15" / f"duties.{lang}.md").read_text().strip()
            self.assertEqual(note.replace("\n", " " if lang == "en" else ""), reminder)
            # V15 is archived. Compare its seven frozen prompts against V14, not the current renderer.
            archived = sorted(base.glob(f"*_v15/*.{lang}.txt"))
            self.assertEqual(len(archived), 7)
            for path in archived:
                with self.subTest(path=path.name, method=path.parent.name):
                    rendered = path.read_text()
                    judge = path.name.startswith("judge.")
                    self.assertEqual(rendered.count(note), int(not judge))
                    self.assertEqual(rendered.count(current), int(not judge))
                    if not judge:
                        self.assertTrue(rendered.split("\n# ")[1].endswith("\n\n" + note + "\n"))
                    previous = base / path.parent.name.replace("_v15", "_v14") / path.name
                    self.assertEqual(rendered.replace("\n\n" + note, ""), previous.read_text())

    def test_frozen_prompts_share_v16_definitions_and_final_schema(self):
        base = Path(__file__).resolve().parents[1] / "prompts/audit/baselines"
        for method in BINARY_SEARCH_METHODS:
            folder = base / BINARY_SEARCH_BASELINES[method]
            meta = load(folder / "manifest.json")
            self.assertEqual((meta["method"], meta["policy"]), (method, BINARY_SEARCH_POLICIES[method]))
            self.assertEqual(meta["prompt_version"], "v16")
            self.assertEqual(meta["max_read_calls"], MAX_READ_CALLS)
            for lang in ("en", "zh"):
                for stage in ("split", "final"):
                    with self.subTest(method=method, stage=stage, lang=lang):
                        system = binary_search_prompt(stage, lang, method=method)
                        saved = (folder / f"{stage}.{lang}.txt").read_bytes()
                        self.assertEqual(saved, system.encode())
                        self.assertEqual(hashlib.sha256(saved).hexdigest(), meta["system_sha256"][stage][lang])
                        self.assertIn(audit_definition(lang, version="v16"), system)
                        self.assertEqual(len(system.split("\n# ")), 6)
                        self.assertNotRegex(system, r'call_index|"origin"\s*:\s*null|\{[a-z_]+\}')
                        if stage == "split":
                            self.assertIn('{"half":"left"}', system)
                            self.assertIn('{"half":"right"}', system)
                            self.assertNotIn('"explanation"', system)
                            self.assertNotIn("selected_step", system)
                        else:
                            self.assertIn("selected_step", system)
                            self.assertTrue(system.endswith(six_section_output(lang)))
                            self.assertNotIn("search.left", system)

    def test_both_stages_keep_frozen_v16_rules_and_describe_only_their_visible_context(self):
        for lang in ("en", "zh"):
            for profile in ("full", "trace", "interaction"):
                # R3 sharpens the success test only for the three audit families under comparison.
                original = Path(__file__).resolve().parents[1] / "prompts/audit/baselines/all_at_once_v16"
                frozen = (original / f"prompt.{lang}.txt").read_text(encoding="utf-8").split("\n# ")
                single = all_at_once_prompt(lang, profile=profile).split("\n# ")
                for method in BINARY_SEARCH_METHODS:
                    for stage in ("split", "final"):
                        with self.subTest(lang=lang, profile=profile, method=method, stage=stage):
                            system = binary_search_prompt(stage, lang, method=method, profile=profile)
                            sections = system.split("\n# ")
                            self.assertEqual(sections[3:5], frozen[3:5])
                            self.assertEqual(sections[4], single[4])
                            scope = " ".join(sections[2].split("\n\n")[1].split())
                            window = "current range" if lang == "en" else "当前区间"
                            full = ("complete public", "entire public", "entire run") if lang == "en" else ("完整", "全程")
                            self.assertEqual(window in scope, method == BINARY_SEARCH)
                            self.assertEqual(any(word in scope for word in full), method == BINARY_SEARCH_FULL_CONTEXT)
                            evidence = "Steps outside the range" if lang == "en" else "区间外的步骤可作为证据"
                            self.assertEqual(evidence in sections[2],
                                             stage == "split" and method == BINARY_SEARCH_FULL_CONTEXT)
                            if stage == "final":
                                self.assertEqual(sections[5], single[5])
                                self.assertIn("must equal selected_step" if lang == "en" else "必须等于 selected_step",
                                              sections[1])
                                if profile == "interaction":
                                    self.assertIn("Use null for event_id" if lang == "en" else "event_id 填 null",
                                                  sections[2])

    def test_unknown_stage_or_method_fails_closed(self):
        with self.assertRaises(ValueError):
            binary_search_prompt("judge")
        with self.assertRaises(ValueError):
            binary_search_prompt("split", method="other")


class BinarySearchTest(unittest.TestCase):
    def setUp(self):
        fixtures.TwoStageTest.setUp(self)

    def audit(self, method, *replies, profile="full", provider="offline"):
        self.client = Mock(provider=provider)
        self.client.complete.side_effect = replies
        result = predict(self.root, method, self.client, profile=profile)
        self.calls = [call.kwargs for call in self.client.complete.call_args_list]
        self.assertEqual(len(self.calls), len(replies))
        return result

    def test_same_odd_and_even_splits_different_visibility_down_to_one_step(self):
        target = dict(fixtures.TOOL, event_id=3)
        windows = [
            ([1, 3], [4, 5], "left", [1, 2, 3, 4, 5, 6]),
            ([1, 2], [3, 3], "left", [1, 2, 3, 4]),
            ([1, 1], [2, 2], "right", [1, 2, 3]),
        ]
        for method in BINARY_SEARCH_METHODS:
            with self.subTest(method=method):
                result = self.audit(method, choose("left"), choose("left"), choose("right"), reply(target))
                self.assertEqual(result["search_step_ids"], [1, 2, 3, 4, 5])
                self.assertEqual(result["selected_step"], 2)
                self.assertEqual(result["origin"], target)
                full = payload(self.calls[0])["public_trace"]
                self.assertEqual([s["step_id"] for s in full["steps"]], [1, 2, 3, 4, 5])
                rounds = zip(self.calls[:-1], result["stage_reports"], windows, strict=True)
                for call, report, (left, right, half, ids) in rounds:
                    body = payload(call)
                    self.assertEqual(set(body), {"search", "public_trace"})
                    self.assertEqual(body["search"], dict(left=left, right=right))
                    self.assertEqual(report, dict(left=left, right=right, half=half, read_calls=0))
                    trace = body["public_trace"]
                    self.assertEqual(trace["steps"][1]["event_ids"], [2, 3])
                    if method == BINARY_SEARCH:
                        self.assertEqual(trace["steps"], full["steps"][left[0] - 1:right[1]])
                        self.assertEqual([e["event_id"] for e in trace["tool_events"]["events"]], ids)
                    else:
                        self.assertEqual(trace, full)
                final = payload(self.calls[-1])
                self.assertEqual(set(final), {"public_trace", "selected_step"})
                self.assertEqual(final["selected_step"], 2)
                if method == BINARY_SEARCH:
                    trace = final["public_trace"]
                    self.assertEqual(trace["steps"], [full["steps"][1]])
                    self.assertEqual(trace["tool_events"]["events"], full["tool_events"]["events"][1:3])
                else:
                    self.assertEqual(final["public_trace"], full)
                for call in self.calls:
                    self.assertEqual([m["role"] for m in call["messages"]], ["system", "user"])
                    self.assertNotIn("NONPUBLIC", json.dumps(call))

    def test_right_window_retains_global_ids_and_removes_earlier_events_and_states(self):
        ledger = load(self.root / "tool_events.json")
        refs = {e["step_id"]: e["environment_snapshot"]["workspace_ref"] for e in ledger["events"]}
        ledger["after_steps"] = [dict(after_step=i, workspace_ref=ref) for i, ref in refs.items()]
        fixtures.TwoStageTest.save_ledger(self, ledger)
        save(self.root / "workspace_state.json", ledger["after_steps"])
        for half, step in (("left", 4), ("right", 5)):
            with self.subTest(half=half):
                target = fixtures.position("model", "analyst" if step == 4 else "orchestrator", step, step + 1)
                result = self.audit(BINARY_SEARCH, choose("right"), choose(half), reply(target))
                self.assertEqual(result["selected_step"], step)
                self.assertEqual(result["origin"], dict(target, layer="agent"))
                self.assertEqual(payload(self.calls[1])["search"], {"left": [4, 4], "right": [5, 5]})
                for call, ids in zip(self.calls[1:], ([4, 5], [step]), strict=True):
                    trace = payload(call)["public_trace"]
                    self.assertEqual([s["step_id"] for s in trace["steps"]], ids)
                    self.assertEqual([e["event_id"] for e in trace["tool_events"]["events"]], [i + 1 for i in ids])
                    for states in (trace["workspace_state"], trace["tool_events"]["after_steps"]):
                        self.assertEqual([s["after_step"] for s in states], ids)
                    expected = {ledger["initial_workspace_ref"], *(refs[i] for i in ids)}
                    self.assertEqual(set(trace["tool_events"]["workspaces"]), expected)

    def test_delayed_return_and_read_allowlists_follow_visible_context_including_final(self):
        ledger = load(self.root / "tool_events.json")
        ledger["events"][0].update(return_observed_at_step=5, tool_return=dict(step_id=4, report="LATE_REPORT"),
                                   delivery=dict(step_id=2, recipient="analyst", content={"probe_brief": "BRIEF"}))
        fixtures.TwoStageTest.save_ledger(self, ledger)
        late = ledger["events"][-1]["environment_snapshot"]["workspace_ref"]
        artifact = {"tool_calls": [{"id": "result", "type": "function", "function": {
            "name": "read_artifact", "arguments": json.dumps({"path": self.artifact})}}]}
        for method in BINARY_SEARCH_METHODS:
            with self.subTest(method=method):
                full = method == BINARY_SEARCH_FULL_CONTEXT
                result = self.audit(method, choose("left"), reads(late, 1), choose("right"), artifact,
                                    reply(dict(fixtures.CHANGE, step=3)))
                first, narrow, observed, final, final_observed = self.calls
                self.assertIn("LATE_REPORT", json.dumps(first))
                self.assertIn("BRIEF", json.dumps(narrow))
                for call in (narrow, final):
                    for value in ("LATE_REPORT", self.artifact, late):
                        self.assertEqual(value in json.dumps(call), full)
                    names = ["read_material", "read_artifact"] if full else ["read_material"]
                    self.assertEqual([tool["function"]["name"] for tool in call["tools"]], names)
                for call, marker in ((observed, "SECOND_CHANGE"), (final_observed, "FROZEN_RESULT")):
                    tool = call["messages"][-1]
                    self.assertEqual(tool["role"], "tool")
                    content = json.loads(tool["content"])
                    if full:
                        self.assertEqual(content["rows"], [[marker]])
                    else:
                        self.assertFalse(content["ok"])
                        self.assertNotIn(marker, tool["content"])
                self.assertEqual((result["selected_step"], result["changed_at_step"]), (3, 2))
                self.assertEqual((result["read_calls"], result["final_read_calls"]), (2, 1))

    def test_selected_dispatch_keeps_global_spec_but_respects_the_receipt_cutoff(self):
        ledger = load(self.root / "tool_events.json")
        ledger["events"][0].update(return_observed_at_step=5, tool_return=dict(step_id=4, report="FINDINGS"),
                                   delivery=dict(step_id=2, recipient="analyst", content={"probe_brief": "TOTAL"}))
        fixtures.TwoStageTest.save_ledger(self, ledger)
        trajectory = load(self.root / "trajectory.json")
        (self.root / "spec/details.md").write_text("GLOBAL_SPEC")
        trajectory["steps"][-1]["visible_inputs"] = {"spec_files": ["spec/details.md"]}
        save(self.root / "trajectory.json", trajectory)
        for method in BINARY_SEARCH_METHODS:
            with self.subTest(method=method):
                self.audit(method, choose("left"), choose("left"), choose("left"), reply(fixtures.MODEL))
                first = payload(self.calls[0])["public_trace"]
                self.assertEqual(first["spec"]["spec/details.md"], "GLOBAL_SPEC")
                for index, call in enumerate(self.calls):
                    trace = payload(call)["public_trace"]
                    self.assertEqual(trace["spec"], first["spec"])
                    event = trace["tool_events"]["events"][0]
                    full = method == BINARY_SEARCH_FULL_CONTEXT
                    self.assertEqual(bool(event["delivery"]), full or index < 3)
                    self.assertEqual(bool(event["tool_return"]), full or index == 0)
                    self.assertEqual(event["return_observed_at_step"], 5 if full or index == 0 else None)

    def test_empty_and_single_step_need_no_split(self):
        trajectory = load(self.root / "trajectory.json")
        ledger = load(self.root / "tool_events.json")
        for n in (1, 0):
            save(self.root / "trajectory.json", dict(trajectory, steps=trajectory["steps"][:n]))
            fixtures.TwoStageTest.save_ledger(self, dict(ledger, events=ledger["events"][:n]))
            for method in BINARY_SEARCH_METHODS:
                with self.subTest(method=method, n=n):
                    result = self.audit(method, reply(fixtures.MODEL)) if n else self.audit(method)
                    self.assertEqual(result["stage_reports"], [])
                    self.assertEqual(result["search_step_ids"], [1] if n else [])
                    self.assertEqual(result["read_calls"], 0)
                    if n:
                        self.assertEqual(payload(self.calls[0])["selected_step"], 1)
                        self.assertEqual(result["origin"]["step"], 1)
                    else:
                        self.assertIsNone(result["origin"])
                        self.assertIsNone(result["selected_step"])

    def test_invalid_split_or_final_position_fails_without_changing_the_branch(self):
        ambiguous = {"content": choose("left")["content"] + "\nCorrection\n" + choose("right")["content"]}
        for method in BINARY_SEARCH_METHODS:
            for invalid in (choose("both"), choose(True), note(), note(half="left", explanation="guess"),
                            note(half="left", step=1), ambiguous, {"content": '{"half":"left","half":"right"}'}):
                with self.subTest(method=method, invalid=invalid):
                    with self.assertRaises(ValueError):
                        self.audit(method, invalid)
                    self.assertEqual(self.client.complete.call_count, 1)
            for origin in (fixtures.MODEL, dict(fixtures.TOOL, event_id=4), dict(fixtures.TOOL, call_index=3)):
                with self.subTest(method=method, origin=origin):
                    with self.assertRaises(ValueError):
                        self.audit(method, choose("left"), choose("left"), choose("right"), reply(origin))
                    self.assertEqual(self.client.complete.call_count, 4)

    def test_oneapi_retries_only_the_invalid_choice_or_final_position(self):
        target = dict(fixtures.TOOL, step=3, event_id=4)
        for method in BINARY_SEARCH_METHODS:
            with self.subTest(method=method):
                result = self.audit(method, choose("middle"), choose("left"), choose("right"),
                                    reply(fixtures.TOOL), reply(target), provider="oneapi")
                self.assertEqual(result["origin"], target)
                self.assertEqual([r["half"] for r in result["stage_reports"]], ["left", "right"])
                for index in (1, 4):
                    retry = self.calls[index]
                    self.assertEqual(retry["messages"][:2], self.calls[index - 1]["messages"])
                    self.assertEqual(retry["response_format"], {"type": "json_object"})
                    self.assertEqual(retry["tools"], [])
                self.assertEqual(len(self.calls[2]["messages"]), 2)
                self.assertEqual(payload(self.calls[4])["selected_step"], 3)
                self.assertNotIn("explanation", self.calls[1]["messages"][-1]["content"])

    def test_truncation_retries_the_same_half_choice_without_asking_for_a_verdict(self):
        for method in BINARY_SEARCH_METHODS:
            with self.subTest(method=method):
                result = self.audit(method, LLMTruncatedResponse("cut"), choose("right"), choose("right"),
                                    reply(fixtures.position("model", "orchestrator", 5)), profile="interaction")
                self.assertEqual(result["selected_step"], 5)
                self.assertEqual(payload(self.calls[0]), payload(self.calls[1]))
                correction = self.calls[1]["messages"][-1]["content"]
                self.assertIn('"half"', correction)
                self.assertNotIn("explanation", correction)

    def test_shared_read_budget_does_not_reset_with_the_context(self):
        target = dict(fixtures.TOOL, step=3, event_id=4)
        self.assertEqual(MAX_READ_CALLS, 120)
        for method in BINARY_SEARCH_METHODS:
            with self.subTest(method=method):
                result = self.audit(method, reads(self.changed, 117), choose("left"), reads(self.changed, 1),
                                    choose("right"), reads(self.changed, 3), reply(target))
                self.assertEqual([r["read_calls"] for r in result["stage_reports"]], [117, 1])
                self.assertEqual((result["read_calls"], result["final_read_calls"]), (120, 2))
                for index, stage, remaining in ((0, "split", 120), (2, "split", 3), (4, "final", 2)):
                    call = self.calls[index]
                    self.assertEqual(len(call["messages"]), 2)
                    self.assertNotIn("FIRST_CHANGE", json.dumps(call))
                    prompt = binary_search_prompt(stage, method=method, trace=payload(call)["public_trace"],
                                                  remaining_reads=remaining)
                    self.assertEqual(call["messages"][0]["content"], prompt)
                observations = [json.loads(m["content"]) for m in self.calls[-1]["messages"] if m["role"] == "tool"]
                self.assertEqual([o["audit_metadata"]["remaining_reads"] for o in observations], [1, 0, 0])
                self.assertEqual(observations[-1]["error"], "Read budget exhausted.")
                self.assertEqual(self.calls[-1]["tools"], [])

    def test_exhausted_search_cannot_reopen_tools_in_a_later_round_or_final(self):
        for method in BINARY_SEARCH_METHODS:
            with self.subTest(method=method):
                result = self.audit(method, reads(self.changed, MAX_READ_CALLS), choose("right"), choose("right"),
                                    reply(fixtures.position("model", "orchestrator", 5)))
                self.assertEqual([r["read_calls"] for r in result["stage_reports"]], [MAX_READ_CALLS, 0])
                self.assertEqual(result["final_read_calls"], 0)
                self.assertTrue(self.calls[0]["tools"])
                for call in self.calls[1:]:
                    self.assertEqual(call["tools"], [])

    def test_every_round_obeys_the_evidence_profile(self):
        for method in BINARY_SEARCH_METHODS:
            for profile in ("interaction", "trace"):
                with self.subTest(method=method, profile=profile):
                    self.audit(method, choose("left"), choose("left"), choose("left"), reply(fixtures.MODEL),
                               profile=profile)
                    for size, call in zip((5, 3, 2, 1), self.calls, strict=True):
                        trace = payload(call)["public_trace"]
                        full = method == BINARY_SEARCH_FULL_CONTEXT
                        self.assertEqual(len(trace["steps"]), 5 if full else size)
                        self.assertNotIn("workspace_state", trace)
                        self.assertNotIn(self.changed, json.dumps(trace))
                        self.assertEqual("tool_events" in trace, profile == "trace")
                        expected = ["read_artifact"] if profile == "trace" and (full or size == 5) else []
                        self.assertEqual([tool["function"]["name"] for tool in call["tools"]], expected)

    def test_rejected_request_is_visible_for_model_but_cannot_identify_executed_tool(self):
        ledger = load(self.root / "tool_events.json")
        ledger["events"][1].update(call_index=None, execution_status="rejected",
                                   tool_return={"ok": False, "error": "bad argument"})
        fixtures.TwoStageTest.save_ledger(self, ledger)
        trajectory = load(self.root / "trajectory.json")
        trajectory["steps"][1]["output"]["internal_tool_calls"].pop(0)
        save(self.root / "trajectory.json", trajectory)
        target = fixtures.position("model", "analyst", 2, event_id=2)
        for method in BINARY_SEARCH_METHODS:
            with self.subTest(method=method):
                result = self.audit(method, choose("left"), choose("left"), choose("right"),
                                    reply(fixtures.TOOL), reply(target), provider="oneapi")
                self.assertEqual(result["origin"], dict(target, layer="agent"))
                self.assertIn("rejected", self.calls[-1]["messages"][-1]["content"])
                with self.assertRaises(ValueError):
                    self.audit(method, choose("left"), choose("left"), choose("right"),
                               reply(target), profile="interaction")

    def test_persisted_comparison_logs_are_scoped_by_method(self):
        client = Mock(provider="oneapi", call_count=3, usage={})
        answers = [choose("right"), choose("left"), reply(fixtures.position("model", "analyst", 4))]
        client.complete.side_effect = [{"content": "DISCARDED\n" + a["content"]} for a in answers] * 2
        with redirect_stdout(io.StringIO()):
            directory, errors = run_audits(self.root, ["case"], list(BINARY_SEARCH_METHODS), model="offline",
                                           make_client=lambda *args: client, persist=True, views={"case": self.root})
        self.assertEqual(errors, 0)
        rows = [json.loads(line) for line in (directory / "predictions.jsonl").read_text().splitlines()]
        self.assertEqual([r["method"] for r in rows], list(BINARY_SEARCH_METHODS))
        for row in rows:
            method = row["method"]
            self.assertEqual((row["status"], row["selected_step"], row["origin"]["step"]), ("answered", 4, 4))
            self.assertEqual([r["half"] for r in row["stage_reports"]], ["right", "left"])
            logs = [load(p) for p in sorted((directory / "audit_calls" / method / "case").glob("*.json"))]
            self.assertEqual(len(logs), 3)
            self.assertTrue(all(log["report_extracted"] for log in logs))
            self.assertEqual([log["response"] for log in logs], [a["content"] for a in answers])
            self.assertEqual(payload(logs[1]["request"])["search"], {"left": [4, 4], "right": [5, 5]})
            self.assertEqual(payload(logs[2]["request"])["selected_step"], 4)
            self.assertEqual([len(payload(log["request"])["public_trace"]["steps"]) for log in logs],
                             [5, 2, 1] if method == BINARY_SEARCH else [5, 5, 5])

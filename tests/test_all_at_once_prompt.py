"""Offline coverage of the six-section, single-context audit."""
import hashlib
import io
import json
import re
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock

from research.audit_protocol import (AUDIT_TOOL_HISTORY_POLICY, MAX_READ_CALLS, SIX_SECTION_BASELINE,
                                     all_at_once_prompt, audit_definition, output_reminder, six_section_output,
                                     trace_guide, two_stage_prompt)
from research.auditors import predict
from research.evaluation import run_audits
from research.storage import load
from tests import test_two_stage as fixtures
from tests.test_audit_methods import reads
from tests.test_auditors import reply


class AllAtOncePromptTest(unittest.TestCase):
    def test_legacy_limits_stay_out_of_six_section_prompts(self):
        for lang, limit, warning in (
            ("en", "1000 characters", "CRITICAL! You MUST comply with the output length limits!!!"),
            ("zh", "1000 个字符", "关键！你必须遵循输出长度限制！！！"),
        ):
            self.assertEqual(audit_definition(lang, version="v12"), audit_definition(lang, version="v11"))
            for readable in (True, False):
                with self.subTest(lang=lang, reads=readable):
                    strict = output_reminder(lang, reads=readable)
                    self.assertEqual(strict.count(limit), int(readable))
                    self.assertEqual(strict.count(warning), int(readable))
                    options = {"remaining_reads": 60 if readable else 0}
                    for text in (all_at_once_prompt(lang, **options),
                                 two_stage_prompt("local", lang, **options),
                                 two_stage_prompt("judge", lang, **options)):
                        self.assertNotRegex(text, r"1000|Interaction Requirements|交互要求|native tool_calls|原生工具调用")
                        self.assertNotRegex(text, r"read_material|read_artifact|Evidence Lookup|查阅证据（")
                        self.assertNotIn(warning, text)
                        self.assertNotIn(strict, text)

    def test_prompts_match_the_frozen_trace_fields_baseline_at_its_recorded_budget(self):
        root = Path(__file__).resolve().parents[1] / "prompts/audit/baselines" / SIX_SECTION_BASELINE
        manifest = load(root / "manifest.json")
        self.assertEqual(manifest["name"], SIX_SECTION_BASELINE)
        self.assertNotIn("prompt_prose_limit_chars", manifest)
        self.assertEqual(manifest["max_read_calls"], MAX_READ_CALLS)
        self.assertEqual(manifest["prompt_version"], "v16")
        self.assertEqual(manifest["trace_guide"], "trace_fields_v3")
        self.assertEqual(manifest["tool_history_policy"], AUDIT_TOOL_HISTORY_POLICY)
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                expected = (root / f"prompt.{lang}.txt").read_bytes()
                self.assertEqual(hashlib.sha256(expected).hexdigest(), manifest["system_sha256"][lang])
                self.assertEqual(all_at_once_prompt(lang, remaining_reads=manifest["max_read_calls"]).encode(), expected)

    def test_bilingual_layout_uses_flat_definitions_and_a_single_verdict(self):
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                prompt = all_at_once_prompt(lang)
                sections = prompt.split("\n# ")
                self.assertEqual(len(sections), 6)
                self.assertEqual([s.splitlines()[0] for s in sections], [
                    s.splitlines()[0] for s in two_stage_prompt("judge", lang).split("\n# ")])
                self.assertIn("The task ultimately failed." if lang == "en" else "任务最终失败", sections[1])
                self.assertIn("earliest" if lang == "en" else "最早的关键性错误", sections[1])
                definition = audit_definition(lang, version="v16")
                self.assertIn(definition, sections[3])
                self.assertEqual(definition, audit_definition(lang, version="v16", reads=False))
                expected = (("capabilities available to the agent at the time", "Role Duties",
                             "Tool Description", "actual arguments", "unauthorized external",
                             "changes the decision or execution result at that step",
                             "artifact produced by that specific call", "only if the step itself meets")
                            if lang == "en" else
                            ("当时可见的信息和可用的能力", "角色职责", "工具描述", "实际调用参数",
                             "未经授权的外部改变", "使当步决策或执行结果发生变化",
                             "该次调用留下的实际产物", "只有在该步本身符合相应错误定义时"))
                joined = (" " if lang == "en" else "").join(definition.split())
                for phrase in expected:
                    self.assertIn(phrase, joined)
                self.assertIn("critical error", sections[3].lower())
                self.assertNotRegex(prompt.lower(), r"local error|局部错误")
                self.assertNotRegex(prompt, r'\{[a-z_]+\}|local_error_report|stage_reports|occurrences|"candidates"')
                self.assertTrue(prompt.endswith(six_section_output(lang)))
                self.assertNotIn("text_table", prompt)

    def test_criticality_and_position_use_different_evidence_for_persistent_errors(self):
        for lang, expected in (
            ("en", ("all other exogenous conditions fixed", "change naturally", "if and only if",
                    "would change the task outcome from failure to success",
                    "opportunity for subsequent recovery is insufficient to establish criticality",
                    "Replace the full model output for that step alone", "may be corrected together",
                    "first noncompliant call", "all subsequent calls to the tool", "independent defects",
                    "restore the entire file", "first use of the affected content that changes",
                    "Do not correct any other errors.")),
            ("zh", ("其他外生条件不变", "自然变化", "当且仅当", "任务结果由失败转为成功",
                    "仅提高任务成功的可能性，或为后续补救创造机会，不足以认定该错误具有关键性。", "仅替换该步的整次模型决策",
                    "多项偏差可一并纠正", "该缺陷首次表现的调用", "本次及后续调用", "独立缺陷分开判断",
                    "整个异常文件", "首次因使用该异常内容而改变", "不得额外纠正其他错误。")),
        ):
            with self.subTest(lang=lang):
                sections = all_at_once_prompt(lang).split("\n# ")
                definition = (" " if lang == "en" else "").join(sections[3].split())
                for phrase in expected:
                    self.assertIn(phrase, definition)
                self.assertIn("Whole-decision repair does not change this event_id rule" if lang == "en"
                              else "整步恢复不改变上述事件编号的填写规则", sections[5])
                self.assertIn("Use concise Chinese explanations." if lang == "en" else "使用简洁的中文", sections[5])
                self.assertTrue(definition.endswith(expected[-1]))
                self.assertNotIn("有效致错影响", definition)

    def test_full_guide_has_five_shared_semantic_groups(self):
        fields = (
            ("steps", "step_id", "assignment_id", "turn_id"),
            ("visible_inputs", "tools_by_turn", "output"),
            ("tool_events.events", "event_id", "step_id"),
            ("dispatch", "return_observed_at_step"),
            ("environment_snapshot.workspace_ref", "workspace_state", "after_step",
             "tool_events.workspaces", "tool_events.initial_workspace_ref"),
        )
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                guide = trace_guide(lang)
                self.assertEqual(re.findall(r"^(\d+)\. ", guide, re.M), list("12345"))
                groups = re.split(r"^\d+\. ", guide, flags=re.M)[1:]
                for group, names in zip(groups, fields, strict=True):
                    for name in names:
                        self.assertIn(name, group)
                self.assertIn("produced after that decision" if lang == "en" else "调用结果均在决策后产生",
                              " ".join(groups[2].split()))
                self.assertNotRegex(guide, r"tool_schemas|tool_args|tool_return|execution_status|artifacts")
                for prompt in (all_at_once_prompt(lang), two_stage_prompt("local", lang),
                               two_stage_prompt("judge", lang)):
                    self.assertEqual(prompt.split("\n# ")[2].count(guide), 1)

    def test_event_coordinates_are_shared_across_all_profiles(self):
        for lang in ("en", "zh"):
            for profile in ("full", "trace", "interaction"):
                with self.subTest(lang=lang, profile=profile):
                    single = all_at_once_prompt(lang, profile=profile)
                    local = two_stage_prompt("local", lang, profile=profile)
                    judge = two_stage_prompt("judge", lang, profile=profile)
                    for text in (single, local, judge):
                        self.assertNotIn("call_index", text)
                        self.assertIn('"event_id": null', text)
                        if profile == "interaction":
                            self.assertIn("Use null for event_id" if lang == "en" else "event_id 填 null", text)
                    for text in (single, local):
                        for field in ("tool_events.events", "execution_status", "rejected", "success", "error"):
                            self.assertIn(field, text)
                        self.assertIn("For an environment error, use null." if lang == "en" else
                                      "对于环境错误，填 null。", text)
                    self.assertNotIn("execution_status", judge)

    def test_preview_limits_tool_menu_and_budget_in_both_languages(self):
        self.assertEqual(MAX_READ_CALLS, 120)
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                default = all_at_once_prompt(lang)
                self.assertIn("120", default.split("\n# ")[2])
                self.assertEqual(default, all_at_once_prompt(lang, remaining_reads=MAX_READ_CALLS + 1))
                trace = all_at_once_prompt(lang, profile="trace", remaining_reads=17)
                self.assertIn("17", trace.split("\n# ")[2])
                self.assertNotIn("workspace_state", trace)
                self.assertEqual(default, all_at_once_prompt(lang, tool_names=("read_material", "read_artifact")))
                for name in ("read_material", "read_artifact"):
                    subset = all_at_once_prompt(lang, tool_names=(name,)).split("\n# ")[2]
                    self.assertIn("additional evidence" if lang == "en" else "查阅额外证据", subset)
                    self.assertNotIn("inspect input resources and" if lang == "en" else "查阅生产资料及", subset)
                for options in ({"profile": "interaction"}, {"tool_names": ()}, {"remaining_reads": 0},
                                {"profile": "trace", "tool_names": ("read_material",)}):
                    no_reads = all_at_once_prompt(lang, **options)
                    self.assertNotRegex(no_reads, r"read_material|read_artifact|120|at most|最多可调用")
                    self.assertTrue(no_reads.endswith(six_section_output(lang)))
                self.assertIn("assignment_id", default)
                self.assertNotIn("assignment_id", all_at_once_prompt(lang, unit="role_assignment"))


class AllAtOnceRuntimeTest(unittest.TestCase):
    # Reuse the same public trajectory, workspace versions and indexed file as
    # the two-stage tests so the only variable is the auditing method.
    setUp = fixtures.TwoStageTest.setUp

    def test_legacy_null_verdict_is_still_accepted_in_both_methods(self):
        for method, answers in (("all_at_once", [reply()]), ("two_stage", [fixtures.report(fixtures.TOOL), reply()])):
            with self.subTest(method=method):
                client = Mock(provider="oneapi")
                client.complete.side_effect = answers
                result = predict(self.root, method, client)
                self.assertEqual(client.complete.call_count, len(answers))
                self.assertIsNone(result["origin"])
                self.assertEqual(result["evidence"], [])
                self.assertEqual(result["explanation"], "Insufficient evidence.")

    def test_environment_origin_stays_at_reported_use_even_after_an_earlier_change(self):
        client = Mock(provider="offline")
        use = dict(fixtures.CHANGE, step=3)
        client.complete.return_value = reply(use)
        result = predict(self.root, "all_at_once", client)
        self.assertEqual(result["origin"], use)
        self.assertEqual(result["changed_at_step"], 2)
        self.assertEqual(result["stage_reports"], [])

    def test_shared_extraction_keeps_the_last_evidence_and_validates_the_stage(self):
        body = reply(fixtures.TOOL)["content"]
        draft = json.dumps(dict(json.loads(body), evidence=["OLD_DRAFT"]))
        quoted = '举例 {"data": [{"value": "}"}]} 和 {"field": [variable]}。\n'
        verdict = {"content": quoted + draft + "\n最终提交\n```json\n" + body + "\n```"}
        for method in ("all_at_once", "two_stage"):
            with self.subTest(method=method):
                client = Mock(provider="oneapi")
                local = {"content": quoted + fixtures.report(fixtures.TOOL)["content"]}
                answers = [local, verdict] if method == "two_stage" else [verdict]
                client.complete.side_effect = answers
                result = predict(self.root, method, client)
                self.assertEqual(client.complete.call_count, len(answers))
                self.assertEqual(result["origin"], fixtures.TOOL)
                self.assertEqual(result["evidence"], ["trajectory.json"])
                self.assertNotIn("OLD_DRAFT", json.dumps(result))

    def test_persisted_read_and_retries_never_forward_a_submission_preface(self):
        client = Mock(provider="oneapi", call_count=4, usage={})
        body = reply(fixtures.TOOL)["content"]
        wrong = reply(dict(fixtures.TOOL, step=99))["content"]
        client.complete.side_effect = [
            reads(self.changed, 1),
            {"content": "DROP_PROSE " + reply(fixtures.MODEL)["content"] + "\n结论\n" + body},
            {"content": "DROP_PROSE\n" + wrong},
            {"content": "DROP_PROSE\n" + body},
        ]
        with redirect_stdout(io.StringIO()):
            directory, errors = run_audits(self.root, ["case"], ["all_at_once"], model="offline",
                                           make_client=lambda *args: client, persist=True,
                                           views={"case": self.root})
        self.assertEqual(errors, 0)
        requests = [c.kwargs for c in client.complete.call_args_list]
        self.assertEqual(len(requests), 4)
        for req in requests[2:]:
            self.assertEqual(req["response_format"], {"type": "json_object"})
            self.assertEqual(req["tools"], [])
            self.assertEqual(req["messages"][:4], requests[1]["messages"])
        self.assertEqual(requests[2]["messages"][-2]["content"], "")
        self.assertEqual(requests[3]["messages"][-2]["content"], wrong)
        for path in directory.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"DROP_PROSE", path.read_bytes())
        logs = [load(p) for p in sorted((directory / "audit_calls/all_at_once/case").glob("*.json"))]
        self.assertEqual([r["response"] for r in logs], ["EXTRA_READ_PROSE", None, wrong, body])
        self.assertEqual([r["report_extracted"] for r in logs[1:]], [False, True, True])
        self.assertEqual(load(directory / "predictions.jsonl")["origin"], fixtures.TOOL)

    def test_read_limit_still_allows_a_preface_but_no_more_tools(self):
        client = Mock(provider="oneapi")
        client.complete.side_effect = [reads(self.changed, MAX_READ_CALLS),
                                       {"content": "前言\n" + reply(fixtures.MODEL)["content"]}]
        result = predict(self.root, "all_at_once", client)
        self.assertEqual(result["read_calls"], MAX_READ_CALLS)
        last = client.complete.call_args.kwargs
        self.assertEqual(last["tools"], [])
        self.assertNotIn("response_format", last)
        self.assertIn("End your reply", last["messages"][-1]["content"])

    def test_one_context_matches_preview_and_actual_tools_for_every_profile(self):
        for profile, menu in (("full", {"read_material", "read_artifact"}),
                              ("trace", {"read_artifact"}), ("interaction", set())):
            with self.subTest(profile=profile):
                client = Mock(provider="oneapi")
                client.complete.side_effect = [{"content": "DROP_PREFACE\n" + reply(fixtures.MODEL)["content"]}]
                result = predict(self.root, "all_at_once", client, profile=profile)
                client.complete.assert_called_once()
                request = client.complete.call_args.kwargs
                self.assertEqual({tool["function"]["name"] for tool in request["tools"]}, menu)
                self.assertNotIn("response_format", request)
                self.assertNotIn("DROP_PREFACE", json.dumps(result))
                system, evidence = request["messages"]
                packet = json.loads(evidence["content"])
                self.assertEqual(system["content"], all_at_once_prompt(profile=profile, trace=packet))
                self.assertNotIn("tools_by_turn", system["content"])
                self.assertNotIn("return_observed_at_step", system["content"])
                self.assertEqual([step["step_id"] for step in packet["steps"]], [1, 2, 3, 4, 5])
                self.assertFalse({"stage_reports", "local_error_report", "gold"} & packet.keys())
                self.assertEqual(result["stage_reports"], [])
                self.assertEqual(result["origin"], dict(fixtures.MODEL, layer="agent"))

    def test_optional_read_keeps_one_context_and_manifest_identifies_layout(self):
        client = Mock(provider="oneapi", call_count=2, usage={})
        # Even a valid draft in a tool turn is still part of the conversation.
        draft = "  初步判断\n" + reply(fixtures.MODEL)["content"] + "\n"
        client.complete.side_effect = [dict(reads(self.changed, 1), content=draft), reply(fixtures.TOOL)]
        with redirect_stdout(io.StringIO()):
            directory, errors = run_audits(self.root, ["case"], ["all_at_once"], model="offline",
                                           make_client=lambda *args: client, persist=True,
                                           views={"case": self.root})
        self.assertEqual(errors, 0)
        manifest = load(directory / "manifest.json")
        self.assertEqual(manifest["prompt_version"], "v16")
        self.assertEqual(manifest["all_at_once"]["prompt_version"], "v16")
        self.assertNotIn("prompt_prose_limit_chars", manifest["all_at_once"])
        self.assertEqual(manifest["prompt_layout"], "six_sections_v1")
        self.assertEqual(manifest["all_at_once"]["prompt_layout"], "six_sections_v1")
        self.assertEqual(manifest["all_at_once"]["prompt_baseline"], SIX_SECTION_BASELINE)
        self.assertEqual(manifest["all_at_once"]["report_policy"], "terminal_json_v2")
        self.assertEqual(manifest["tool_history_policy"], AUDIT_TOOL_HISTORY_POLICY)
        self.assertTrue(manifest["all_at_once"]["allow_preface"])
        self.assertEqual(manifest["trace_guide"], "trace_fields_v3")
        self.assertEqual(manifest["max_read_calls"], MAX_READ_CALLS)
        first, last = [c.kwargs["messages"] for c in client.complete.call_args_list]
        self.assertEqual(last[:2], first)
        self.assertEqual([m["role"] for m in last[2:]], ["assistant", "tool"])
        self.assertEqual(last[2]["content"], draft)
        self.assertEqual(load(directory / "audit_calls/all_at_once/case/001.json")["response"], draft)
        self.assertEqual(json.loads(last[3]["content"])["audit_metadata"]["remaining_reads"], MAX_READ_CALLS - 1)
        result = load(directory / "predictions.jsonl")
        self.assertEqual(result["max_api_calls"], 240)
        self.assertEqual(result["origin"], fixtures.TOOL)
        self.assertEqual(result["stage_reports"], [])
        self.assertEqual((result["read_calls"], result["final_read_calls"]), (1, 1))

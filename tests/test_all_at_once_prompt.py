"""Offline coverage of the six-section, single-context audit."""
import hashlib
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock

from research.audit_protocol import (AUDIT_TOOL_HISTORY_POLICY, MAX_READ_CALLS, SIX_SECTION_BASELINE,
                                     all_at_once_prompt, audit_definition, final_output, output_reminder,
                                     two_stage_prompt)
from research.auditors import predict
from research.evaluation import run_audits
from research.storage import load
from tests import test_two_stage as fixtures
from tests.test_audit_methods import reads
from tests.test_auditors import reply


class AllAtOncePromptTest(unittest.TestCase):
    def test_free_text_limit_applies_only_where_prose_is_allowed(self):
        for lang, limit, tools, report in (
            ("en", "1000 characters", "excluding tool arguments", "The JSON object itself is excluded"),
            ("zh", "1000 个字符", "工具参数不计入", "JSON 对象本身不计入"),
        ):
            warning = ("CRITICAL! You MUST comply with the output length limits!!!" if lang == "en"
                       else "关键！你必须遵循输出长度限制！！！")
            for readable in (True, False):
                with self.subTest(lang=lang, reads=readable):
                    strict = output_reminder(lang, reads=readable)
                    self.assertEqual(strict.count(limit), int(readable))
                    self.assertEqual(strict.count(warning), int(readable))
                    self.assertNotIn(report, strict)
                    options = {"remaining_reads": 60 if readable else 0}
                    for text in (all_at_once_prompt(lang, **options),
                                 two_stage_prompt("local", lang, **options),
                                 two_stage_prompt("judge", lang, **options)):
                        before, output = text.rsplit("\n# ", 1)
                        self.assertNotIn(limit, before)
                        self.assertEqual(output.count(limit), 1 + int(readable))
                        self.assertEqual(output.count(warning), 1)
                        self.assertNotIn("{length_warning}", output)
                        self.assertNotIn("500 characters" if lang == "en" else "500 个字符", output)
                        self.assertEqual(tools in output, readable)
                        self.assertIn(report, output)
                        self.assertEqual(output.split("\n{\n", 1)[1].count(limit), 0)

    def test_prompts_match_the_frozen_trace_fields_baseline_at_its_recorded_budget(self):
        root = Path(__file__).resolve().parents[1] / "prompts/audit/baselines" / SIX_SECTION_BASELINE
        manifest = load(root / "manifest.json")
        self.assertEqual(manifest["name"], SIX_SECTION_BASELINE)
        self.assertEqual(manifest["prompt_prose_limit_chars"], 1000)
        self.assertEqual(manifest["max_read_calls"], MAX_READ_CALLS)
        self.assertEqual(manifest["prompt_version"], "v11")
        self.assertEqual(manifest["trace_guide"], "trace_fields_v2")
        self.assertEqual(manifest["tool_history_policy"], AUDIT_TOOL_HISTORY_POLICY)
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                expected = (root / f"prompt.{lang}.txt").read_bytes()
                self.assertEqual(hashlib.sha256(expected).hexdigest(), manifest["system_sha256"][lang])
                self.assertEqual(all_at_once_prompt(lang, remaining_reads=manifest["max_read_calls"]).encode(), expected)

    def test_bilingual_layout_has_both_definitions_and_only_the_final_verdict(self):
        for lang, first, last in (("en", "LOCAL ERROR", "AUDIT CAPABILITIES"),
                                  ("zh", "局部错误（Local Error）", "审计能力（Audit Capabilities）")):
            with self.subTest(lang=lang):
                prompt = all_at_once_prompt(lang)
                sections = prompt.split("\n# ")
                heads = [part.splitlines()[0] for part in sections]
                self.assertEqual(len(heads), 6)
                self.assertEqual(heads, [part.splitlines()[0]
                                         for part in two_stage_prompt("judge", lang).split("\n# ")])
                source = audit_definition(lang, version="v11")
                both = source[source.index(first):source.index(last)].strip()
                self.assertEqual(prompt.count(both), 1)
                self.assertIn(both, sections[3])
                self.assertNotRegex(prompt.lower(), r"counterfactual|exogenous conditions|反事实|外生条件")
                self.assertIn("unauthorized external" if lang == "en" else "未经授权的外部改变", both)
                self.assertIn("The task ultimately failed." if lang == "en" else "任务最终失败", prompt)
                read, strict = output_reminder(lang).split("\n2. ")
                self.assertEqual(prompt.count(read), 1)
                self.assertIn(read, sections[5])
                self.assertIn("current conversation" if lang == "en" else "当前对话", read)
                self.assertIn("does not constitute a report submission" if lang == "en" else "不视为提交报告",
                              " ".join(read.split()))
                self.assertNotIn(strict, prompt)
                intro, schema = final_output(lang).split("\n\n", 1)
                self.assertNotIn(intro, prompt)
                self.assertIn("briefly summarize" if lang == "en" else "简要说明判断依据", sections[5])
                self.assertEqual(prompt.count(schema), 1)
                self.assertTrue(prompt.endswith(schema))
                self.assertNotRegex(prompt, r'\{[a-z_]+\}|local_error_report|stage_reports|occurrences|"candidates"')
                self.assertNotIn("text_table", prompt)

    def test_preview_limits_tool_menu_and_budget_in_both_languages(self):
        self.assertEqual(MAX_READ_CALLS, 120)
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                default = all_at_once_prompt(lang)
                self.assertIn("120", default.split("\n# ")[2])
                self.assertEqual(default, all_at_once_prompt(lang, remaining_reads=MAX_READ_CALLS + 1))
                trace = all_at_once_prompt(lang, profile="trace", remaining_reads=17)
                self.assertIn("17", trace.split("\n# ")[2])
                self.assertIn("read_artifact", trace)
                self.assertNotIn("read_material", trace)
                restricted = all_at_once_prompt(lang, tool_names=("read_material",))
                self.assertIn("read_material", restricted)
                self.assertNotIn("read_artifact", restricted)
                for options in ({"profile": "interaction"}, {"tool_names": ()}, {"remaining_reads": 0}):
                    no_reads = all_at_once_prompt(lang, **options)
                    self.assertNotRegex(no_reads, "read_material|read_artifact|native tool_calls|原生工具调用")
                    self.assertIn("briefly summarize" if lang == "en" else "简要说明判断依据", no_reads)
                    self.assertTrue(no_reads.endswith(final_output(lang).split("\n\n", 1)[1]))
                self.assertIn("assignment_id", default)
                self.assertNotIn("assignment_id", all_at_once_prompt(lang, unit="role_assignment"))


class AllAtOnceRuntimeTest(unittest.TestCase):
    # Reuse the same public trajectory, workspace versions and indexed file as
    # the two-stage tests so the only variable is the auditing method.
    setUp = fixtures.TwoStageTest.setUp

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
        self.assertEqual(manifest["prompt_version"], "v11")
        self.assertEqual(manifest["all_at_once"]["prompt_version"], "v11")
        self.assertEqual(manifest["prompt_layout"], "six_sections_v1")
        self.assertEqual(manifest["all_at_once"]["prompt_layout"], "six_sections_v1")
        self.assertEqual(manifest["all_at_once"]["prompt_baseline"], SIX_SECTION_BASELINE)
        self.assertEqual(manifest["all_at_once"]["report_policy"], "terminal_json_v2")
        self.assertEqual(manifest["tool_history_policy"], AUDIT_TOOL_HISTORY_POLICY)
        self.assertTrue(manifest["all_at_once"]["allow_preface"])
        self.assertEqual(manifest["trace_guide"], "trace_fields_v2")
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

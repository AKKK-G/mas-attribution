"""Offline prompt checks for both stopping policies of the stepwise two-stage audit."""
import hashlib
import json
import unittest
from pathlib import Path

from research.audit_protocol import (TWO_STAGE_STEP_METHODS, all_at_once_prompt, audit_definition,
                                     trace_guide, two_stage_prompt)
from research.audit_variants import stepwise_prompt


class StepwisePromptTest(unittest.TestCase):
    def test_concise_and_stepwise_baselines_are_reproducible(self):
        base = Path(__file__).resolve().parents[1] / "prompts/audit/baselines"
        for lang in ("zh", "en"):
            for name, renderer, stages in (
                    ("all_at_once", all_at_once_prompt, ("prompt",)),
                    ("two_stage", two_stage_prompt, ("local", "judge")),
                    (TWO_STAGE_STEP_METHODS[0], stepwise_prompt, ("step_local", "step_critical"))):
                for stage in stages:
                    args = (lang,) if stage == "prompt" else (stage, lang)
                    control = renderer(*args)
                    short = renderer(*args, concise=True)
                    self.assertLess(len(short), len(control))
                    self.assertEqual(short.split("\n# ")[-1], control.split("\n# ")[-1])
                    self.assertEqual(short.split("\n# ")[:3], control.split("\n# ")[:3])
                    self.assertNotRegex(short, r'\{[a-z_]+\}|对照工具应有|Compare the expected behavior')
                    if stage in ("prompt", "judge", "step_critical"):
                        self.assertIn("区分已观察到的事实" if lang == "zh" else "distinguish observed facts", short)
                        self.assertIn("同一步的 event_id" if lang == "zh" else "Event IDs within a step", short)
                        self.assertNotIn("实际提交的版本" if lang == "zh" else "actually submitted", short)
                    for style, prompt in (("", control), ("_concise", short)):
                        folder = base / f"{name}_v16{style}"
                        meta = json.loads((folder / "manifest.json").read_text())
                        saved = (folder / f"{stage}.{lang}.txt").read_bytes()
                        self.assertEqual(saved, prompt.encode())
                        digests = meta["system_sha256"]
                        if stage != "prompt":
                            digests = digests[stage]
                        self.assertEqual(hashlib.sha256(saved).hexdigest(), digests[lang])
                        if name in TWO_STAGE_STEP_METHODS:
                            self.assertEqual(meta["methods"], list(TWO_STAGE_STEP_METHODS))

    def test_per_step_local_report_has_a_prefix_scope_and_request_coordinates(self):
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                text = stepwise_prompt("step_local", lang)
                sections = text.split("\n# ")
                self.assertEqual(len(sections), 6)
                self.assertIn("current_step", sections[1])
                self.assertIn("end of the current decision step" if lang == "en"
                              else "截至当前决策步骤结束时", sections[2])
                self.assertIn(audit_definition(lang, version="v16"), sections[3])
                self.assertIn("current_step", sections[5])
                self.assertIn("rejected", sections[5])
                self.assertIn("execution_status", sections[5])
                self.assertNotRegex(text, r'call_index|local_error_report|"critical"|\{[a-z_]+\}')
                example = json.JSONDecoder().raw_decode(sections[5][sections[5].index("{"):])[0]
                self.assertEqual(set(example), {"candidates"})
                self.assertEqual(set(example["candidates"][0]),
                                 {"layer", "component", "step", "event_id", "violation", "evidence"})

    def test_criticality_is_independent_of_candidate_selection_and_stopping(self):
        for lang in ("en", "zh"):
            with self.subTest(lang=lang):
                text = stepwise_prompt("step_critical", lang)
                sections = text.split("\n# ")
                self.assertEqual(len(sections), 6)
                self.assertIn("candidate", sections[1])
                self.assertIn("public_trace", sections[2])
                self.assertIn("complete public interaction trace" if lang == "en"
                              else "完整的公开交互轨迹", sections[2])
                self.assertNotRegex(text.lower(), r'earliest|early stop|最早|早停|local_error_report|'
                                                   r'current_step|"origin"|\{[a-z_]+\}')
                expected = (("full model output", "Starting with that call", "independent defects",
                             "restore the entire file", "authorized updates", "Do not correct any other errors",
                             "actually submitted", "Event IDs within a step do not order decisions")
                            if lang == "en" else
                            ("整次模型决策", "从该次调用起", "独立缺陷分开判断", "整个异常文件",
                             "授权修改", "不得额外纠正其他错误", "实际提交", "同一步的 event_id 不表示决策先后"))
                for phrase in expected:
                    self.assertIn(phrase, " ".join(text.split()))
                example = json.JSONDecoder().raw_decode(sections[5][sections[5].index("{"):])[0]
                self.assertEqual(set(example), {"critical", "evidence", "explanation"})
                self.assertIs(example["critical"], True)
                self.assertTrue(example["evidence"])
                self.assertTrue(example["explanation"])

    def test_only_visible_fields_and_the_actual_phase_budget_are_shown(self):
        prefix = {"steps": [{"step_id": 3}], "tool_events": {"events": []}}
        for stage in ("step_local", "step_critical"):
            for lang in ("en", "zh"):
                with self.subTest(stage=stage, lang=lang):
                    text = stepwise_prompt(stage, lang, trace=prefix, remaining_reads=17)
                    self.assertIn(trace_guide(lang, trace=prefix), text)
                    self.assertNotIn("return_observed_at_step", text)
                    self.assertIn("17", text)
                    self.assertIn("60", stepwise_prompt(stage, lang, remaining_reads=120))
                    for opts in (dict(remaining_reads=0), dict(tool_names=()),
                                 dict(profile="interaction"), dict(profile="trace", tool_names=("read_material",))):
                        hidden = stepwise_prompt(stage, lang, **opts)
                        self.assertIn("No additional file lookups" if lang == "en" else "无法额外查阅文件", hidden)
                        if "profile" in opts:
                            self.assertNotIn("workspace_ref", hidden)
                            self.assertNotIn("workspaces", hidden)

    def test_invalid_stage_language_profile_and_budget_are_rejected(self):
        for stage, opts in (("judge", {}), ("step_local", {"lang": "de"}),
                            ("step_critical", {"profile": "invalid"}), ("step_local", {"remaining_reads": -1})):
            with self.assertRaises(ValueError):
                stepwise_prompt(stage, **opts)

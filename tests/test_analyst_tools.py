"""Check the Analyst's single duty and mechanical tool boundaries without an API."""
import json
import unittest
from unittest.mock import Mock

from epistemic_mas.analyst_tools import AnalystTools, Findings
from epistemic_mas.function_calls import FunctionCall
from epistemic_mas.prompts import DEFAULT_PROMPTS, load_prompts
from epistemic_mas.tool_contracts import ANALYST_PROBES, current_schemas


def action(name, **args):
    return FunctionCall("test_" + name, name, json.dumps(args))


class AnalystToolsTest(unittest.TestCase):
    def setUp(self):
        self.read = Mock(return_value={"ok": True, "assets": []})
        self.schemas = current_schemas()["analyst"]
        self.tools = AnalystTools(self.schemas, self.read)
        self.report = action("report_findings", report="  No assets found.\n")

    def test_single_bilingual_duty_and_scope(self):
        en = load_prompts()
        zh = load_prompts(overrides={"analyst": DEFAULT_PROMPTS / "analyst.zh.json"})
        for role in ("orchestrator", "implementer"):
            self.assertEqual(en.contracts[role], zh.contracts[role])
        for prompts, phrase in ((en, "uncertainties"), (zh, "不确定性")):
            analyst = prompts.contracts["analyst"]
            self.assertEqual(set(analyst["duties"]), {"A1"})
            self.assertIn(phrase, analyst["duties"]["A1"])
            self.assertNotIn(phrase, str(analyst["constraints"]))
            for tool in ANALYST_PROBES | {"report_findings"}:
                self.assertIn(tool, analyst["system_prompt"])
        self.assertNotIn("answering every item", str(self.schemas))

    def test_invalid_attempts_do_not_count_as_probes(self):
        for invalid in (
            action("list_assets", extra=0), action("write_script", code="x"),
            action("sample_rows", asset="x.csv", n=11), action("sample_rows", asset="x.csv", n=0),
            action("profile_column", asset="x.csv", column="id", top_k=26),
            action("profile_column", asset="x.csv", column="id", top_k=False),
            action("inspect_schema", asset="  "), action("check_join_key", left_asset="x"),
            FunctionCall("dup", "inspect_schema", '{"asset":"x","asset":"y"}'),
            self.report,
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.tools.execute(invalid)
        self.assertEqual(self.tools.count, 0)
        self.read.assert_not_called()

    def test_assignment_boundaries_and_unsupported_claim_preserved(self):
        # Protocol enforcement must not judge or silently rewrite role quality.
        self.tools.execute(action("list_assets"))
        with self.assertRaises(ValueError):
            self.tools.execute(action("report_findings", report=" "))
        with self.assertRaises(ValueError):
            self.tools.execute(self.report, batch_size=2)
        text = "  A deliberately unsupported claim.\n"
        accepted = self.tools.execute(action("report_findings", report=text))
        self.assertEqual(accepted, Findings("test_report_findings", text))
        self.assertFalse(self.tools.available())
        with self.assertRaises(ValueError):
            self.tools.execute(action("list_assets"))
        with self.assertRaises(ValueError):
            AnalystTools(self.schemas, self.read).execute(self.report)

    def test_query_cap_applies_to_each_call_in_a_batch(self):
        tools = AnalystTools(self.schemas, self.read, query_limit=1)
        tools.execute(action("list_assets"), batch_size=2)
        with self.assertRaises(ValueError):
            tools.execute(action("list_assets"), batch_size=2)
        self.read.assert_called_once()
        self.assertEqual([t["function"]["name"] for t in tools.available()], ["report_findings"])
        self.assertEqual(tools.execute(self.report).report, "  No assets found.\n")

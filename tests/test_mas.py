"""Exercise the three roles and real tools without sending any model requests."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from epistemic_mas.three_role_runner import ThreeRoleEpistemicRunner


@unittest.skipUnless(sys.platform == "darwin", "Requires macOS sandbox-exec")
class MasTest(unittest.TestCase):
    def test_csv_task(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        inputs = Path(temp.name) / "inputs"
        inputs.mkdir()
        (inputs / "orders.csv").write_text("amount\n12\n30\n", encoding="utf-8")
        (inputs / "README.md").write_text("private-spec-42", encoding="utf-8")
        task = {
            "task_id": "demo",
            "question": "Report the order total.",
            "input_dir": str(inputs),
            "expected_output_filename": "result.csv",
        }
        code = """import csv, os
from pathlib import Path
data = Path(os.environ['TASK_DATA_DIR'])
assert not (data / 'README.md').exists()
with (data / 'orders.csv').open() as stream:
    total = sum(int(row['amount']) for row in csv.DictReader(stream))
Path('result.csv').write_text(f'total\\n{total}\\n')
"""
        replies = iter([
            ("dispatch", {"target_role": "analyst", "brief": "Inspect orders.csv."}),
            ("inspect_schema", {"asset": "orders.csv"}),
            ("report_findings", {"report": "Two orders with an amount column."}),
            ("dispatch", {"target_role": "implementer", "brief": "Sum amount into result.csv."}),
            ("write_script", {"code": code}),
            ("build_deliverable", {"script_version": "script_v1"}),
            ("report_build", {"status": "READY", "deliverable_version": "deliverable_v1", "summary": "Done."}),
            ("submit", {"deliverable_version": "deliverable_v1"}),
        ])

        def complete(messages, tools, **kwargs):
            name, args = next(replies)
            self.assertIn(name, [tool["function"]["name"] for tool in tools])
            context = json.dumps(messages)
            if name in ("dispatch", "submit"):
                self.assertIn("private-spec-42", context)
                self.assertNotIn("csv.DictReader", context)
                self.assertNotIn("distinct_non_null", context)
            else:
                self.assertNotIn("private-spec-42", context)
                self.assertNotIn(task["question"], context)
            if name == "report_findings":
                schema = json.loads(messages[-1]["content"])
                self.assertEqual(schema["row_count"], 2)
                self.assertEqual(schema["columns"][0]["column"], "amount")
            if name == "write_script":
                self.assertNotIn("Two orders", context)
            if name == "report_build":
                summary = json.loads(messages[-1]["content"])
                self.assertEqual(summary.get("exit_code"), 0, summary)
            call = {"name": name, "arguments": json.dumps(args)}
            return {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"call_{name}", "type": "function", "function": call}
            ]}

        run = Path(temp.name) / "run"
        client = Mock()
        client.complete.side_effect = complete
        record = ThreeRoleEpistemicRunner(task, run, client).run_to_completion()
        self.assertEqual([s["agent"] for s in record["assignments"]], [
            "orchestrator", "analyst", "orchestrator", "implementer", "orchestrator",
        ])
        self.assertEqual(record["num_steps"], len(record["steps"]))
        self.assertEqual(record["num_steps"], client.complete.call_count)
        self.assertEqual(record["submitted_version"], "deliverable_v1")
        outputs = record["deliverables_index"]["deliverable_v1"]["outputs"]
        result = run / outputs["result.csv"]["path"]
        self.assertEqual(result.read_text(encoding="utf-8"), "total\n42\n")

"""A saved trial has one source of truth and a strictly smaller audit projection."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from epistemic_mas.export import export_public_bundle
from epistemic_mas.prompts import load_prompts
from epistemic_mas.public_fields import public_steps
from epistemic_mas.tool_contracts import current_schemas, digest
from research.auditors import _packet, audit_roles


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


class ExportBoundariesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.private, self.audit = self.root / "private", self.root / "audit"
        self.record = self.private / "private_run_record.json"
        self.spec = self.private / "spec"
        self.spec.mkdir(parents=True)
        (self.spec / "task_spec.txt").write_text("Task statement")
        (self.spec / "notes.md").write_text("Task documentation")
        (self.spec / "private.md").write_text("SECRET")
        self.assets = self.private / "frozen_artifacts"
        self.assets.mkdir()
        (self.assets / "unrelated.csv").write_text("SECRET")
        (self.assets / "script_v1.py").write_text("print('domain data')\n")
        schemas = current_schemas("strict")
        self.saved = dict(
            **load_prompts().snapshot(), tool_schemas=schemas, tools_sha256=digest(schemas),
            benchmark_domain="local", submitted_version=None, num_steps=2, build_checks="strict",
            intervention={"mode": "SECRET"}, final_evaluation={"strict_score": "SECRET"},
            steps=[
                dict(step_id=1, agent="orchestrator",
                     visible_inputs=dict(spec_files=["spec/task_spec.txt", "spec/notes.md"],
                                         workspace_inventory=[dict(name="x", bytes=1, private="SECRET")],
                                         private="SECRET"),
                     output=dict(action_type="dispatch", private="SECRET",
                                 action_payload=dict(target_role="implementer", brief="Do this.", private="SECRET"))),
                dict(step_id=2, agent="implementer", private="SECRET",
                     visible_inputs=dict(dev_brief="Do this."),
                     output=dict(action_type="report_build", action_payload=dict(
                         status="BLOCKED", deliverable_version="", summary="Unable to continue.", label="SECRET"),
                         internal_tool_calls=[dict(call_index=0, tool="write_script",
                             args=dict(purpose="test", private="SECRET"), script_version="script_v1",
                             result=dict(ok=True, private="SECRET"), artifact_ref="frozen_artifacts/script_v1.py",
                             private="SECRET")],
                         rejected_actions=[dict(tool="bad", reason="invalid", label="SECRET")]),
                     artifacts_written=["frozen_artifacts/script_v1.py"]),
            ],
        )
        write(self.record, self.saved)
        write(self.private / "workspace_state.json", [{"after_step": 1, "sha256": {"x": "a" * 64},
                                                         "branch_id": "SECRET"}])

    def test_only_public_fields_and_referenced_files_leave_private_directory(self):
        original = self.record.read_bytes()
        meta = export_public_bundle(self.private, self.audit, "trial")
        self.assertEqual(meta["schema_version"], "2.0")
        self.assertEqual(meta["build_checks"], "strict")
        self.assertEqual(meta["workspace_state_sha256"],
                         hashlib.sha256((self.audit / "workspace_state.json").read_bytes()).hexdigest())
        self.assertNotIn("model_turns_sha256", meta)
        self.assertEqual(read(self.audit / "trajectory.json")["step_unit"], "role_assignment")
        self.assertNotIn("tool_events_sha256", meta)
        for file in self.audit.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"SECRET", file.read_bytes(), file.name)
        self.assertFalse((self.audit / "spec/private.md").exists())
        self.assertFalse((self.audit / "frozen_artifacts/unrelated.csv").exists())
        self.assertIn("Task documentation", read(self.audit / "blade_view.json")["task"]["query"])
        self.assertEqual((self.audit / "frozen_artifacts/script_v1.py").read_bytes(),
                         (self.assets / "script_v1.py").read_bytes())
        self.assertEqual(self.record.read_bytes(), original)
        with self.assertRaises(FileExistsError):
            export_public_bundle(self.private, self.audit, "trial")

    def test_prompt_and_tool_references_survive_export_and_audit_verbatim(self):
        marker = "  原文\r\n" + "中英文 mixed\t" * 3000 + "\r\n  "
        prompts = load_prompts()
        prompts.contracts["analyst"]["system_prompt"] += marker
        schemas = self.saved["tool_schemas"]
        schemas["analyst"][0]["function"]["description"] += marker
        self.saved.update(**prompts.snapshot(), tools_sha256=digest(schemas))
        write(self.record, self.saved)
        for path in ("task_spec.txt", "notes.md"):
            (self.spec / path).write_bytes(marker.encode("utf-8"))
        meta = export_public_bundle(self.private, self.audit, "trial")
        self.assertEqual(meta["roles_sha256"], digest(prompts.contracts))
        for profile in ("interaction", "trace", "full"):
            data = _packet(self.audit, self.saved["steps"], profile=profile)
            self.assertEqual(data["spec"], {"spec/task_spec.txt": marker, "spec/notes.md": marker})
            if profile != "interaction":
                self.assertEqual(data["roles"], prompts.contracts)
                self.assertEqual(data["tool_schemas"], schemas)
        blade = read(self.audit / "blade_view.json")
        self.assertTrue(blade["task"]["query"].startswith(marker))
        for actor in blade["agents"]:
            role = actor["actor_id"]
            self.assertEqual(actor["system_prompt"], prompts.contracts[role]["system_prompt"])
            self.assertEqual(actor["tool_schemas"], schemas[role])
        roles = read(self.audit / "roles.json")
        roles["analyst"]["system_prompt"] = roles["analyst"]["system_prompt"].rstrip()
        write(self.audit / "roles.json", roles)
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            audit_roles(self.audit)

    def test_links_wrong_roots_and_noncanonical_references_fail_without_partial_export(self):
        outside = self.root / "private-label"
        outside.write_text("SECRET")
        (self.assets / "alias").symlink_to(outside)
        (self.assets / "hardlink").hardlink_to(outside)
        (self.assets / "alias_dir").symlink_to(self.root, target_is_directory=True)
        for path in ("frozen_artifacts/alias", "frozen_artifacts/hardlink", "frozen_artifacts/alias_dir/private-label",
                     "frozen_artifacts/../private_run_record.json", "spec/private.md", str(outside),
                     "frozen_artifacts/nosuchfile"):
            with self.subTest(path=path):
                altered = deepcopy(self.saved)
                altered["steps"][1]["artifacts_written"].append(path)
                write(self.record, altered)
                with self.assertRaises(ValueError):
                    export_public_bundle(self.private, self.audit, "trial")
                self.assertFalse(self.audit.exists())

    def test_missing_old_fields_are_not_backfilled(self):
        self.assertEqual(public_steps([{"step_id": 1, "agent": "analyst", "private": "SECRET"}]),
                         [{"step_id": 1, "agent": "analyst"}])
        self.saved.update(steps=[], num_steps=0)
        self.saved.pop("build_checks")
        write(self.record, self.saved)
        meta = export_public_bundle(self.private, self.audit, "trial")
        self.assertEqual(meta["workspace_inventory"], [])
        self.assertNotIn("build_checks", meta)
        self.assertEqual(read(self.audit / "trajectory.json")["steps"], [])
        self.assertEqual(read(self.audit / "blade_view.json")["events"], [])

    def test_unknown_nested_tool_metadata_cannot_escape_via_a_frozen_schema(self):
        schemas = self.saved["tool_schemas"]
        schemas["orchestrator"][0]["function"]["parameters"]["properties"]["brief"]["note"] = "SECRET"
        self.saved["tools_sha256"] = digest(schemas)
        write(self.record, self.saved)
        with self.assertRaisesRegex(ValueError, "parameter fields"):
            export_public_bundle(self.private, self.audit, "trial")
        self.assertFalse(self.audit.exists())

    def test_unsafe_private_observations_and_under_private_destination_rejected(self):
        with self.assertRaises(ValueError):
            export_public_bundle(self.private, self.private / "audit", "trial")
        for name in ("workspace_state", "tool_events", "model_turns"):
            with self.subTest(name=name):
                path = self.private / f"{name}.json"
                path.unlink(missing_ok=True)
                path.symlink_to(self.record)
                with self.assertRaises(ValueError):
                    export_public_bundle(self.private, self.audit, "trial")
                path.unlink()
                self.assertFalse(self.audit.exists())

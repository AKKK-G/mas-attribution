"""Exercise the native audit tool menu, visibility and billing without a provider."""
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from epistemic_mas.function_calls import FunctionCall
from epistemic_mas.llm_client import OpenAICompatClient
from epistemic_mas.tool_contracts import digest
from research.artifacts import read_artifact
from research.audit_protocol import JUDGE_READS, LOCAL_READS, MAX_READ_CALLS
from research.audit_reads import ReadError
from research.auditors import _access, _packet, predict
from research.evaluation import _RecordedClient
from research.materials import read_material
from research.storage import save
from tests.test_audit_methods import note
from tests.test_auditors import reply
from tests.test_llm_truncation import response
from tests.test_two_stage import report


class AuditTableContractTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for folder in ("spec", "workspace_versions", "frozen_artifacts"):
            (self.root / folder).mkdir()
        (self.root / "spec/task_spec.txt").write_text("Check the amounts.")
        save(self.root / "roles.json", {"implementer": {"system_prompt": "Build the table."}})
        self.steps, self.targets = [], []
        versions, events = {}, []
        for sid in (1, 2):
            data = f"id,amount\na,{sid}\nb,10\nc,\nd,10\n".encode()
            sha = hashlib.sha256(data).hexdigest()
            (self.root / "workspace_versions" / sha).write_bytes(data)
            assets = [dict(name="input.csv", sha256=sha, bytes=len(data))]
            ref = digest(assets)
            versions[ref] = assets
            path = f"frozen_artifacts/result_v{sid}.csv"
            body = data.replace(b",10", b",20")
            (self.root / path).write_bytes(body)
            artifact = dict(path=path, sha256=hashlib.sha256(body).hexdigest(), bytes=len(body))
            self.targets.append({"read_material": dict(workspace_ref=ref, asset="input.csv"),
                                 "read_artifact": dict(path=path)})
            pos = dict(step_id=sid, assignment_id=1, turn_id=sid, agent="implementer")
            call = dict(tool="build_deliverable", call_index=sid - 1)
            self.steps.append(dict(pos, event_ids=[sid], output=dict(
                action_type="tool_batch", internal_tool_calls=[call])))
            events.append(dict(pos, event_id=sid, tool_name=call["tool"], call_index=sid - 1,
                               execution_status="success", artifacts=[artifact],
                               environment_snapshot=dict(workspace_ref=ref)))
        save(self.root / "trajectory.json", dict(step_unit="model_decision", steps=self.steps))
        log = self.root / "tool_events.json"
        save(log, dict(schema_version=1, step_unit="model_decision", events=events,
                       initial_workspace_ref=next(iter(versions)), workspaces=versions))
        save(self.root / "task_public.json", dict(tool_events_sha256=hashlib.sha256(log.read_bytes()).hexdigest()))

    def access(self, profile="full", through=2, limit=20):
        packet = _packet(self.root, self.steps[:through], profile=profile)
        return _access(self.root, profile, packet.get("tool_events", {}), limit, packet=packet)

    def test_four_sections_reach_the_oneapi_payload_and_record_verbatim(self):
        expected = self.access().tools
        for profile in ("full", "trace", "interaction"):
            with self.subTest(profile=profile), patch.dict(os.environ, {"ONEAPI_KEY": "offline"}, clear=True), \
                    patch("epistemic_mas.llm_client.build_opener") as opener:
                folder = self.root / profile
                client = OpenAICompatClient(provider="oneapi", base_url="https://gateway.example.test/v1",
                                            request_dir=folder / "tmp", max_retries=0)
                logger = _RecordedClient(client, folder / "log", profile, method="all_at_once")
                send = opener.return_value.open
                send.return_value = response("stop", reply())
                predict(self.root, "all_at_once", logger, profile=profile)
                send.assert_called_once()
                wire = json.loads(send.call_args.args[0].data)
                recorded = json.loads((folder / "log/001.json").read_bytes())["request"]
                tools = {"full": expected, "trace": expected[1:], "interaction": []}[profile]
                self.assertEqual(wire.get("tools", []), tools)
                self.assertEqual(recorded["tools"], tools)
                self.assertNotIn("[Execution Feedback]", wire["messages"][0]["content"])

    def test_tool_declarations_describe_actual_results_and_overflow(self):
        for tool in self.access().tools:
            fn = tool["function"]
            name = fn["name"]
            parts = [part.split("\n", 1) for part in fn["description"].split("\n\n")]
            self.assertEqual([title for title, _ in parts],
                             ["[Functionality]", "[Usage Rules]", "[Return Values]", "[Execution Feedback]"])
            (_, purpose), (_, usage), (_, results), (_, feedback) = parts
            self.assertIn("Read only", purpose)
            for key in fn["parameters"]["required"]:
                self.assertIn(key, usage)
                self.assertIn(key, results)
            identity = "source=spec" if name == "read_material" else "source=tool_result"
            self.assertIn(identity, results)
            for field in ("next_offset", "next_column_offset", "next_cell_offset", "truncated",
                          "type_source", "inferred_from_rows", "primary_key_position", "name_clipped"):
                self.assertIn(field, results)
            for field in ("errors_truncated", "audit_metadata.remaining_reads", "audit_metadata.identical_call_count"):
                self.assertIn(field, feedback)
            modes = fn["parameters"]["properties"]["mode"]["enum"]
            access = self.access(limit=len(modes))
            for mode in modes:
                opts = dict(self.targets[0][name], mode=mode, limit=1)
                if mode in ("filter", "profile"):
                    opts["column_index"] = 1
                if mode == "filter":
                    opts["op"] = "not_null"
                call = FunctionCall(mode, name, json.dumps(opts))
                actual = json.loads(access.execute(call)["content"])
                self.assertNotIn("ok", actual)
                self.assertIn(mode, results)
                if mode in ("count", "schema", "profile"):
                    self.assertEqual((actual["rows"], actual["columns"]), ([], []))
                if mode in ("filter", "page"):
                    self.assertFalse(actual["truncated"])
                    self.assertIsNotNone(actual["next_offset"])
                for key in actual.keys() - opts.keys() - {"audit_metadata", "offset"}:
                    self.assertIn(key, results)
                for key in actual.get("profile", {}):
                    self.assertIn(key, results)
            excess = json.loads(access.execute(call)["content"])
            self.assertEqual(excess, dict(ok=False, error="Read budget exhausted.",
                                          audit_metadata=dict(remaining_reads=0, identical_call_count=1)))
            self.assertIn(excess["error"], feedback)

    def test_model_receives_one_shared_contract_in_both_methods_and_stages(self):
        calls = [FunctionCall(name, name, json.dumps(dict(target, mode="schema"))).assistant_call()
                 for name, target in self.targets[0].items()]
        lookup = {"tool_calls": calls}
        origin = dict(layer="model", component="implementer", step=1, call_index=0)
        menus = []
        for method, responses, budgets in (
                ("all_at_once", [lookup, reply(origin)], [MAX_READ_CALLS]),
                ("two_stage", [lookup, report(origin), lookup, reply(origin)], [LOCAL_READS, JUDGE_READS])):
            client = Mock(provider="offline")
            client.complete.side_effect = responses
            prediction = predict(self.root, method, client)
            self.assertEqual(prediction["read_calls"], 2 * len(budgets))
            requests = [call.kwargs for call in client.complete.call_args_list]
            menus.extend(request["tools"] for request in requests)
            for request, budget in zip(requests[1::2], budgets, strict=True):
                replies = [json.loads(msg["content"]) for msg in request["messages"] if msg["role"] == "tool"]
                self.assertEqual(len(replies), 2)
                for n, response in enumerate(replies, 1):
                    self.assertEqual(response["audit_metadata"],
                                     dict(remaining_reads=budget - n, identical_call_count=1))
                    self.assertEqual([(f["column_index"], f["name"]) for f in response["fields"]],
                                     [(0, "id"), (1, "amount")])
                    self.assertTrue(all(f["type"] for f in response["fields"]))
        self.assertTrue(all(menu == menus[0] for menu in menus))
        functions = {tool["function"]["name"]: tool["function"] for tool in menus[0]}
        self.assertEqual(set(functions), set(self.targets[0]))
        common = []
        for name, target in self.targets[0].items():
            for term in ("error_code=invalid_arguments", "errors array", "expected_type", "received_type"):
                self.assertIn(term, functions[name]["description"])
            params = functions[name]["parameters"]
            self.assertEqual(set(params["required"]), set(target))
            self.assertFalse(params["additionalProperties"])
            common.append({k: v for k, v in params["properties"].items() if k not in target})
        self.assertEqual(common[0], common[1])
        self.assertEqual(set(common[0]["mode"]["enum"]),
                         {"page", "count", "tail", "schema", "sample", "profile", "filter"})
        for key in ("mode", "column", "column_index", "seed", "op", "value"):
            self.assertTrue(common[0][key]["description"])

    def test_multi_error_replies_match_offline_reads_and_cost_one_each(self):
        access = self.access(limit=4)
        for name, reader in (("read_material", read_material), ("read_artifact", read_artifact)):
            args = dict(self.targets[0][name], mode="random", offset="50", limit=100)
            expected = dict(ok=False, error_code="invalid_arguments", errors=[
                dict(code="invalid_argument_value", argument="mode", received="random",
                     allowed_values=["page", "count", "tail", "schema", "sample", "profile", "filter"]),
                dict(code="invalid_argument_type", argument="offset", expected_type="integer", received_type="string"),
                dict(code="argument_out_of_range", argument="limit", minimum=1, maximum=50, received=100),
            ])
            with self.assertRaises(ReadError) as error:
                reader(self.root, args)
            self.assertEqual(error.exception.result(), expected)
            for count in (1, 2):
                call = FunctionCall(str(count), name, json.dumps(args, sort_keys=count == 2))
                message = access.execute(call)
                self.assertEqual(message["tool_call_id"], str(count))
                self.assertEqual(json.loads(message["content"]), dict(expected, audit_metadata=dict(
                    remaining_reads=access.remaining, identical_call_count=count)))
        self.assertEqual(access.remaining, 0)
        self.assertEqual(len(access.observations), 4)

    def test_model_receives_bad_argument_feedback_then_can_issue_a_corrected_call(self):
        name = "read_artifact"

        def lookup(offset):
            call = FunctionCall(str(type(offset)), name, json.dumps(dict(self.targets[0][name], offset=offset)))
            return {"tool_calls": [call.assistant_call()]}

        client = Mock(provider="offline")
        client.complete.side_effect = [lookup("1"), lookup(1), reply()]
        result = predict(self.root, "all_at_once", client)
        self.assertEqual((result["read_calls"], client.complete.call_count), (2, 3))
        messages = client.complete.call_args.kwargs["messages"]
        failed, success = [json.loads(msg["content"]) for msg in messages if msg["role"] == "tool"]
        self.assertEqual(failed["errors"], [dict(code="invalid_argument_type", argument="offset",
                                                  expected_type="integer", received_type="string")])
        self.assertNotIn("rows", failed)
        self.assertEqual(success["rows"][0], ["b", "20"])
        self.assertEqual(success["audit_metadata"]["identical_call_count"], 1)

    def test_file_specific_errors_only_after_authorization(self):
        access = self.access(through=1)
        for name, args in self.targets[0].items():
            def run(target, **kwargs):
                call = FunctionCall("read", name, json.dumps(dict(target, **kwargs)))
                return json.loads(access.execute(call)["content"])

            errors = run(args, view="text", column_offset=1, cell_offset=0, table_or_sheet="bad")["errors"]
            self.assertEqual([e["argument"] for e in errors], ["table_or_sheet", "column_offset", "cell_offset"])
            self.assertEqual({e["code"] for e in errors}, {"argument_not_applicable"})
            unknown = run(args, mode="profile", column="missing")
            self.assertEqual(unknown["errors"], [dict(code="unknown_column", argument="column")])
            self.assertNotIn("amount", json.dumps(unknown))
            future = run(self.targets[1][name], mode="profile", column="missing")
            self.assertEqual(future["error_code"], "unknown_workspace" if name == "read_material" else "unknown_artifact")
            self.assertIn("error", future)
            self.assertNotIn("errors", future)

    def test_other_model_methods_receive_the_same_tools_at_each_stage(self):
        menu = self.access().tools
        step = note(candidates=[], updates="Checked.")
        early = note(candidates=[], updates="Checked.", early_verdict=None)
        layers = [note(layer=k, candidates=[]) for k in ("model", "harness", "environment")]
        for method, replies in (("full_trace", [reply()]), ("contract", [{"content": "Checked."}, reply()]),
                                ("step_by_step", [step, step, reply()]),
                                ("step_by_step_early_stop", [early, step, reply()]),
                                ("layer_wise", [*layers, reply()])):
            with self.subTest(method=method):
                client = Mock(provider="offline")
                client.complete.side_effect = replies
                predict(self.root, method, client)
                self.assertEqual([call.kwargs["tools"] for call in client.complete.call_args_list],
                                 [menu] * len(replies))

    def test_sample_profile_and_filter_use_the_selected_file_and_shared_budget(self):
        access = self.access(limit=8)
        for name, target in self.targets[0].items():
            def run(**kwargs):
                call = FunctionCall(str(access.remaining), name, json.dumps(dict(target, **kwargs)))
                message = access.execute(call)
                self.assertLessEqual(len(message["content"]), 8000)
                return json.loads(message["content"])

            high = 10 if name == "read_material" else 20
            rows = [["a", "1"], ["b", str(high)], ["c", ""], ["d", str(high)]]
            sample = run(mode="sample", seed=7, limit=3)
            repeat = run(limit=3, seed=7, mode="sample")
            self.assertEqual(len(set(sample["row_offsets"])), 3)
            self.assertEqual(sample["rows"], [rows[i] for i in sample["row_offsets"]])
            self.assertEqual(repeat["row_offsets"], sample["row_offsets"])
            self.assertEqual(repeat["rows"], sample["rows"])
            self.assertEqual(sample["audit_metadata"]["identical_call_count"], 1)
            self.assertEqual(repeat["audit_metadata"]["identical_call_count"], 2)
            profile = run(mode="profile", column="amount")["profile"]
            for key, value in dict(total_rows=4, null_count=1, distinct_count=2, numeric_count=3,
                                   min=1, max=high).items():
                self.assertEqual(profile[key], value)
            self.assertAlmostEqual(profile["mean"], (1 + 2 * high) / 3)
            matched = run(mode="filter", column_index=1, op="gt", value="5")
            self.assertEqual(matched["row_offsets"], [1, 3])
            self.assertEqual(matched["rows"], [rows[1], rows[3]])
            self.assertIsNone(matched["next_offset"])
        self.assertEqual(access.remaining, 0)
        self.assertEqual(len(access.observations), 8)

    def test_new_modes_do_not_extend_the_visible_prefix_or_profile(self):
        early = self.access(through=1)
        self.assertEqual({t["function"]["name"] for t in early.tools}, set(self.targets[0]))
        for name, future in self.targets[1].items():
            for args in (dict(mode="schema"), dict(mode="sample"), dict(mode="profile", column="amount"),
                         dict(mode="filter", column="id", op="eq", value="a")):
                call = FunctionCall("future", name, json.dumps(dict(future, **args)))
                result = json.loads(early.execute(call)["content"])
                self.assertFalse(result["ok"])
                self.assertFalse({"rows", "fields", "profile", "sha256"} & result.keys())
        self.assertEqual(early.remaining, 12)
        trace = self.access("trace")
        self.assertEqual([t["function"]["name"] for t in trace.tools], ["read_artifact"])
        hidden = FunctionCall("hidden", "read_material",
                              json.dumps(dict(self.targets[0]["read_material"], mode="schema")))
        self.assertFalse(json.loads(trace.execute(hidden)["content"])["ok"])
        self.assertEqual(self.access("interaction").tools, [])

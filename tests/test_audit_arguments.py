"""Argument feedback must be usable without revealing any frozen evidence."""
import json
from pathlib import Path
import unittest

from epistemic_mas.function_calls import FunctionCall
from research.audit_arguments import InvalidArguments, parse_arguments
from research.audit_reads import ARTIFACT_PARAMETERS, MAX_CHARS
from research.auditors import _ReadAccess


class AuditArgumentsTest(unittest.TestCase):
    def issues(self, raw):
        if isinstance(raw, dict):
            raw = json.dumps({"path": "file", **raw})
        with self.assertRaises(InvalidArguments) as caught:
            parse_arguments(raw, ARTIFACT_PARAMETERS)
        result = caught.exception.result()
        self.assertEqual((result["ok"], result["error_code"]), (False, "invalid_arguments"))
        self.assertNotIn("error", result)
        return result["errors"]

    def test_parse_failure_and_duplicate_keys(self):
        for bad in ('{"path":', 'not JSON', '{"limit":NaN}', '{"offset":Infinity}', '{"path":"a","path":}'):
            self.assertEqual(self.issues(bad), [{"code": "invalid_json"}])
        self.assertEqual(self.issues('[]'), [dict(code="invalid_argument_type", argument="$",
                                                   expected_type="object", received_type="array")])
        self.assertEqual(self.issues('{"path":"a","view":"csv","view":"text","offset":true}'), [
            dict(code="invalid_argument_type", argument="offset", expected_type="integer", received_type="boolean"),
            dict(code="duplicate_argument", argument="view")])

    def test_no_automatic_type_conversion_or_private_fields(self):
        for value, received in ((True, "boolean"), (1.0, "number"), ("1", "string"), (None, "null"),
                                ({}, "object"), ([], "array")):
            self.assertEqual(self.issues(dict(offset=value)), [
                dict(code="invalid_argument_type", argument="offset", expected_type="integer", received_type=received)])
        self.assertEqual(self.issues('{"source":"spec","event_id":1}'), [
            dict(code="missing_required_argument", argument="path"),
            dict(code="unexpected_argument", argument="event_id"),
            dict(code="unexpected_argument", argument="source")])
        self.assertEqual(self.issues(dict(limit=0)), [
            dict(code="argument_out_of_range", argument="limit", minimum=1, maximum=50, received=0)])

    def test_only_report_rules_with_known_dependencies(self):
        self.assertEqual(self.issues(dict(mode="filter")), [
            dict(code="missing_required_argument", arguments=["column", "column_index"], constraint="exactly_one"),
            dict(code="missing_required_argument", argument="op")])
        self.assertEqual(self.issues(dict(mode="profile", column="id", column_index=1)), [
            dict(code="conflicting_arguments", arguments=["column", "column_index"], constraint="exactly_one")])
        self.assertEqual(self.issues(dict(mode="count", seed=0)), [
            dict(code="argument_not_applicable", argument="seed", allowed_modes=["sample"])])
        self.assertEqual(self.issues(dict(mode="filter", column="a", op="is_null", value="")), [
            dict(code="argument_not_applicable", argument="value", constraint="omit_for_null_tests")])
        self.assertEqual(self.issues(dict(mode="filter", column="a", op="gt", value="NaN")), [
            dict(code="invalid_argument_value", argument="value", constraint="finite_numeric_string")])
        self.assertEqual(self.issues(dict(mode="filter", column="a", op="eq")), [
            dict(code="missing_required_argument", argument="value")])
        self.assertEqual(self.issues(dict(mode="filter", column="a", op="gte", value=1)), [
            dict(code="invalid_argument_type", argument="value", expected_type="string", received_type="integer")])
        for bad, name in ((dict(mode="bad", seed=9, op="eq"), "mode"),
                          (dict(mode="filter", column="id", op="bad"), "op")):
            issue, = self.issues(bad)
            self.assertEqual((issue["code"], issue["argument"]), ("invalid_argument_value", name))
            self.assertEqual(issue["allowed_values"], ARTIFACT_PARAMETERS["properties"][name]["enum"])

    def test_messages_are_safe_and_bounded_for_untrusted_fields(self):
        fn = dict(name="read_artifact", parameters=ARTIFACT_PARAMETERS)
        access = _ReadAccess(Path("."), [{"type": "function", "function": fn}], {})
        long = "SECRET" * 3000
        args = {"path": long, "mode": long, long: long, "view": "\ud800", "\ud800": 1, "limit": 10**500}
        args.update({f"field_{i}": long[:10] for i in range(500)})
        call = FunctionCall("bad", "read_artifact", json.dumps(args))
        text = access.execute(call)["content"]
        text.encode("utf-8")
        result = json.loads(text)
        self.assertNotIn("SECRET", text)
        self.assertLessEqual(len(text), MAX_CHARS)
        self.assertTrue(result["errors_truncated"])
        self.assertIn(dict(code="invalid_argument_value", argument="view", constraint="valid_unicode"),
                      result["errors"])
        self.assertEqual(result["audit_metadata"]["identical_call_count"], 1)

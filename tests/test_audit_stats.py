"""Offline checks for stream-based field summaries and type inference."""
from datetime import date, datetime
from decimal import Decimal
import json
import unittest

from research.audit_stats import as_number, infer_types, is_missing, profile


class AuditStatsTest(unittest.TestCase):
    def test_only_none_and_an_empty_string_are_missing(self):
        for value in (None, ""):
            self.assertTrue(is_missing(value))
        for value in (" ", "NA", "NULL", False, 0, b"", float("nan")):
            self.assertFalse(is_missing(value))
        self.assertEqual(profile(iter([])), {
            "total_rows": 0, "non_null_count": 0, "null_count": 0,
            "distinct_count": 0, "numeric_count": 0, "min": None, "max": None, "mean": None,
        })

    def test_profile_counts_raw_values_and_summarizes_numeric_subset(self):
        values = iter(["01", "1", "1", 1, True, "NA", " ", "", None, " -2.5 ", "1e1", "x\0y"])
        self.assertEqual(profile(values), {
            "total_rows": 12, "non_null_count": 10, "null_count": 2, "distinct_count": 9,
            "numeric_count": 6, "min": -2.5, "max": 10, "mean": 11.5 / 6,
        })

    def test_no_finite_numbers(self):
        values = ("1_2", "12x", False, True, "", "NaN", float("inf"), Decimal("-Infinity"),
                  "Infinity", "12,123", b"1", {"amount": 1}, [12])
        for value in values:
            self.assertIsNone(as_number(value))
        result = profile(values)
        self.assertEqual(result["numeric_count"], 0)
        for key in ("min", "max", "mean"):
            self.assertIsNone(result[key])
        json.dumps(result, allow_nan=False)

    def test_numeric_precision_and_strict_json(self):
        self.assertGreater(as_number("9007199254740993.01"), as_number("9007199254740993"))
        self.assertEqual(as_number(" 1.2e-3 "), Decimal("0.0012"))
        self.assertEqual(profile(["0.1", 0.2, Decimal("0.3")])["mean"], 0.2)
        self.assertEqual(profile([2**63 - 1])["mean"], 2**63 - 1)
        self.assertEqual(profile([1e308, 1, -1e308])["mean"], 1/3)
        for number in ("1e400", "-1e-450"):
            result = profile([number])
            self.assertEqual(Decimal(result["mean"]), Decimal(number))
            json.dumps(result, allow_nan=False)

    def test_type_inference_is_single_pass_and_handles_ragged_rows(self):
        rows = iter([
            ["01", 2, True, date(2020, 1, 1), "2020-02-29 14:35", b"x", "abc", "", ""],
            ["-5", "0.5", "false", "2020-02-29", datetime(2020, 1, 1), None, "2020-02-30", "2"],
            [1, Decimal("3"), None, None, None, None, None, "NA", None, "outside"],
            [],
        ])
        self.assertEqual(infer_types(rows, 9),
                         ["integer", "number", "boolean", "date", "datetime", "binary", "text",
                          "mixed", "unknown"])
        self.assertEqual(infer_types([], 2), ["unknown", "unknown"])

    def test_unique_count_survives_spill_and_is_per_request(self):
        count = 60000
        result = profile(f"key-{i % count:060}" for i in range(count * 2))
        self.assertEqual(result["distinct_count"], count)
        self.assertEqual(result["total_rows"], 2 * count)
        self.assertEqual(profile(["abc", "abc"])["distinct_count"], 1)

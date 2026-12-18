"""Compare saved blind predictions with the frozen review and injection coordinates."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from research.analysis import _check_three_field_verdict, metrics
from research.critical import CRITERION
from research.datasets import SCHEMA, STEP_UNIT, sha256
from research.storage import OUTPUTS, load


def _rows(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            record = json.loads(line)
            _check_protocol(record)
            yield record


def _check_protocol(record):
    if record.get("criterion") != CRITERION or record.get("step_unit") != STEP_UNIT:
        raise ValueError("Incompatible criterion or step unit.")


def score(evaluation: Path, dataset: Path):
    """Score complete runs or explicitly selected subsets, without invoking an auditor."""
    audit = load(evaluation / "manifest.json")
    public_file = dataset / "public/manifest.json"
    public = load(public_file)
    private = load(dataset / "private/manifest.json")
    labels_file = dataset / "private/labels.jsonl"
    for manifest in (audit, public, private):
        _check_protocol(manifest)
    fingerprint = sha256(public_file)
    if (public["schema"] != SCHEMA or private["schema"] != SCHEMA
            or private["dataset"] != public["dataset"]
            or private["public_manifest_sha256"] != fingerprint
            or audit.get("dataset") != {"name": public["dataset"], "manifest_sha256": fingerprint}
            or sha256(labels_file) != private["labels_sha256"]):
        raise ValueError("The evaluation, public dataset and private references do not match.")

    labels = {}
    for row in _rows(labels_file):
        tid = row["trace_id"]
        if tid in labels:
            raise ValueError(f"Duplicate reference for {tid}.")
        labels[tid] = row
    ids, methods = audit["trace_ids"], audit["methods"]
    if (set(labels) != set(public["trace_ids"]) or not ids or not set(ids) <= labels.keys()
            or not methods or len(set(ids)) != len(ids) or len(set(methods)) != len(methods)):
        raise ValueError("Invalid evaluation selection or incomplete reference set.")

    predictions = {}
    for row in _rows(evaluation / "predictions.jsonl"):
        key = row["method"], row["trace_id"]
        if key in predictions or key[0] not in methods or key[1] not in ids:
            raise ValueError(f"Duplicate or unexpected prediction for {key}.")
        if row["status"] in ("answered", "abstained"):
            _check_three_field_verdict(row, key)
        elif row["status"] != "error" or row.get("origin") is not None:
            raise ValueError(f"Invalid prediction status or origin for {key}.")
        predictions[key] = row
    if len(predictions) != len(ids) * len(methods):
        raise ValueError("Missing predictions. Wait for the audit to finish.")

    results = {}
    for method in methods:
        results[method] = {}
        for field in ("review_label", "injection_label"):
            # Never substitute one reference for the other or promote either to human truth.
            rows = [dict(predictions[method, tid], gold=labels[tid][field])
                    for tid in ids if labels[tid][field] is not None]
            results[method][field] = metrics(rows) if rows else {"n": 0}
    return {"evaluation_id": evaluation.name, "dataset": audit["dataset"], "selected": len(ids),
            "criterion": CRITERION, "step_unit": STEP_UNIT, "primary_metric": "origin_accuracy",
            "methods": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evaluation", type=Path, help="Directory printed by ./mas audit --dataset … --save")
    parser.add_argument("--dataset", type=Path, default=OUTPUTS / "datasets/mas-162-v1",
                        help="Directory containing public/ and private/")
    args = parser.parse_args()
    try:
        result = score(args.evaluation, args.dataset)
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

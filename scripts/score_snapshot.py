"""Score validated audit runs against their own frozen release references."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from research.analysis import _check_three_field_verdict, metrics
from research.critical import CRITERION
from research.datasets import STEP_UNIT
from research.storage import OUTPUTS, load
from scripts.score_benchmark import (SCOPED_DATASETS, SCOPES, SCOPE_HELP, check_protocol, load_references,
                                     protocol_rows, score_methods)


def _reference(row, field):
    """Expose both frozen locators to the scorer without rewriting the snapshot."""
    origin = row[field]
    if field == "review_label":
        source, key = row, "review_event_id"
    else:
        source, key = row.get("injection_position") or {}, "event_id"
    return dict(origin, event_id=source[key]) if key in source else origin


def score(evaluation: Path, dataset: Path | None = None, *, root=OUTPUTS, scope=None):
    """Use the saved release, never an arbitrary path supplied by a manifest."""
    audit = load(evaluation / "manifest.json")
    check_protocol(audit)
    binding = audit.get("dataset")
    if dataset is None:
        if not isinstance(binding, dict) or binding.get("name") not in ("mas-162-v1", *SCOPED_DATASETS):
            raise ValueError(f"Expected an evaluation bound to mas-162-v1 or {' or '.join(SCOPED_DATASETS)}.")
        dataset = root / "datasets" / binding["name"]
        if dataset.is_symlink() or dataset.parent.is_symlink():
            raise ValueError("Expected a regular dataset directory.")
    identity, labels, scopes = load_references(dataset)
    if binding != identity:
        raise ValueError("The evaluation, public dataset and private references do not match.")
    name = identity["name"]
    if name.startswith(("mas-326-", "mas-319-")) and name not in SCOPED_DATASETS:
        raise ValueError(f"Expected dataset {' or '.join(SCOPED_DATASETS)}.")
    if scope is not None and name not in SCOPED_DATASETS:
        raise ValueError(f"--scope is only available for {' or '.join(SCOPED_DATASETS)}.")
    ids, methods = audit["trace_ids"], audit["methods"]
    if (not ids or not set(ids) <= labels.keys()
            or not methods or len(set(ids)) != len(ids) or len(set(methods)) != len(methods)):
        raise ValueError("Invalid evaluation selection or incomplete reference set.")

    predictions = {}
    for row in protocol_rows(evaluation / "predictions.jsonl"):
        key = row["method"], row["trace_id"]
        if key in predictions or key[0] not in methods or key[1] not in ids:
            raise ValueError(f"Duplicate or unexpected prediction for {key}.")
        if row["status"] in ("answered", "abstained"):
            _check_three_field_verdict(row, key, manifest=audit)
        elif row["status"] != "error" or row.get("origin") is not None:
            raise ValueError(f"Invalid prediction status or origin for {key}.")
        predictions[key] = row
    if len(predictions) != len(ids) * len(methods):
        raise ValueError("Missing predictions. Wait for the audit to finish.")

    result = {"evaluation_id": evaluation.name, "dataset": identity, "selected": len(ids),
              "criterion": CRITERION, "step_unit": STEP_UNIT}
    if name in SCOPED_DATASETS:
        return {**result, **score_methods(labels, methods, ids, predictions, scope or "benchmark",
                                         dataset_name=name, scopes=scopes)}

    results = {}
    for method in methods:
        results[method] = {}
        for field in ("review_label", "injection_label"):
            # Never substitute one reference for the other or promote either to human truth.
            rows = [dict(predictions[method, tid], gold=_reference(labels[tid], field))
                    for tid in ids if labels[tid][field] is not None]
            results[method][field] = metrics(rows) if rows else {"n": 0}
    return {**result, "primary_metric": "origin_accuracy", "methods": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evaluation", type=Path, help="Directory printed by ./mas audit --dataset … --save")
    parser.add_argument("--dataset", type=Path, help="Override the release directory containing public/ and private/")
    parser.add_argument("--scope", choices=SCOPES, help=SCOPE_HELP)
    args = parser.parse_args()
    try:
        result = score(args.evaluation, args.dataset, scope=args.scope)
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

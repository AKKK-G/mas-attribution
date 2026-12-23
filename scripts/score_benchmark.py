"""Score a single method's custom JSONL predictions on a frozen MAS-319 or MAS-326 scope."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

from research.critical import CRITERION
from research.datasets import SCHEMA, STEP_UNIT, sha256
from research.storage import OUTPUTS, load

DATASET = "mas-319-v3"


# A saved V2 evaluation still uses the original review for both of its full scopes.
def _sources(benchmark, candidate):
    return {
        "benchmark": {"original": benchmark, "addition": benchmark},
        "all-candidates": {"original": candidate, "addition": candidate},
        "added": {"addition": benchmark},
        "dual": {"original": "adjudicated"},
        "legacy-316": {"original": "adjudicated", "addition": candidate},
    }


_SOURCES = {
    DATASET: _sources("benchmark", "candidate"),
    "mas-326-v2": _sources("review", "review"),
}
SCOPED_DATASETS = tuple(_SOURCES)
SCOPES = tuple(_SOURCES[DATASET])
SCOPE_HELP = ("MAS-319 v3: benchmark (default) uses the revised labels, all-candidates uses "
              "the original candidates for the same traces, added uses the revised additions, "
              "dual uses historical adjudications, legacy-316 combines them with original additions. "
              "MAS-326 v2 retains its original scoring rules.")


def protocol_rows(path):
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            record = json.loads(line)
            check_protocol(record)
            yield record


def check_protocol(record):
    if not isinstance(record, dict) or record.get("criterion") != CRITERION or record.get("step_unit") != STEP_UNIT:
        raise ValueError("Incompatible criterion or step unit.")


def load_references(dataset: Path):
    """Bind labels to the matching public snapshot, also for custom predictions."""
    public_file = dataset / "public/manifest.json"
    public = load(public_file)
    private = load(dataset / "private/manifest.json")
    labels_file = dataset / "private/labels.jsonl"
    for manifest in (public, private):
        check_protocol(manifest)
    fingerprint = sha256(public_file)
    if (public["schema"] != SCHEMA or private["schema"] != SCHEMA
            or private["dataset"] != public["dataset"]
            or private["public_manifest_sha256"] != fingerprint
            or sha256(labels_file) != private["labels_sha256"]):
        raise ValueError("The evaluation, public dataset and private references do not match.")

    labels = {}
    for row in protocol_rows(labels_file):
        tid = row["trace_id"]
        if tid in labels:
            raise ValueError(f"Duplicate reference for {tid}.")
        labels[tid] = row
    if set(labels) != set(public["trace_ids"]) or len(labels) != len(public["trace_ids"]):
        raise ValueError("Incomplete reference set.")
    return {"name": public["dataset"], "manifest_sha256": fingerprint}, labels, private.get("scopes")


def _references(labels, scope, dataset_name, scopes):
    if scope not in SCOPES:
        raise ValueError(f"Unknown scoring scope: {scope}")
    if dataset_name not in SCOPED_DATASETS:
        raise ValueError(f"Expected dataset {' or '.join(SCOPED_DATASETS)}.")
    sources = _SOURCES[dataset_name][scope]
    references = {}
    for tid, row in labels.items():
        cohort = row["cohort"]
        if cohort not in ("original", "addition"):
            raise ValueError(f"Unknown cohort for {tid}.")
        if cohort not in sources:
            continue
        source = sources[cohort]
        label = row.get(f"{source}_label")
        if label is None:
            if source == "adjudicated":
                # Uncertain original cases have a review but no adjudicated reference.
                continue
            raise ValueError(f"Missing {source}_label for {tid}.")
        key = f"{source}_event_id"
        if key not in row:
            raise ValueError(f"Missing {key} for {tid}.")
        references[tid] = dict(label, event_id=row[key], cohort=cohort)
    if not references:
        raise ValueError("No references in the selected scope.")
    if dataset_name == DATASET or scopes is not None:
        expected = scopes.get(scope) if isinstance(scopes, dict) else None
        if type(expected) is not int or len(references) != expected:
            raise ValueError(f"Reference count for {scope} does not match the private manifest.")
    fields = {key: {"label": f"{value}_label", "event_id": f"{value}_event_id"}
              for key, value in sources.items()}
    labels_used = {field["label"] for field in fields.values()}
    return {
        "scope": scope, "reference": next(iter(labels_used)) if len(labels_used) == 1 else "mixed",
        "reference_by_cohort": fields, "primary_metric": "exact_accuracy",
    }, references


def _parse(row):
    status = row.get("status", "answered")
    if status in ("error", "abstained"):
        return status, None
    if status != "answered":
        raise ValueError("Unknown prediction status.")
    origin = row.get("origin", row)
    if not isinstance(origin, dict):
        raise ValueError("Expected an origin object.")
    if origin.get("layer") == "agent":
        origin = dict(origin, layer="model")
    if (origin.get("layer") not in ("model", "harness", "environment")
            or not isinstance(origin.get("component"), str) or not origin["component"].strip()):
        raise ValueError("Expected layer and component.")
    if type(origin.get("step")) is not int or origin["step"] < 1:
        raise ValueError("Step must be a positive integer.")
    coordinates = [key for key in ("call_index", "event_id") if key in origin]
    if len(coordinates) != 1:
        raise ValueError("Supply exactly one of call_index or event_id, including explicit nulls.")
    key = coordinates[0]
    value = origin[key]
    minimum = 1 if key == "event_id" else 0
    if value is not None and (type(value) is not int or value < minimum or origin["layer"] == "environment"):
        raise ValueError(f"Invalid {key}.")
    return status, origin


def _compare(references, predictions):
    # The denominator is the entire scope, even when the audit selected only a subset.
    n = len(references)
    counts, totals, exact = Counter(), Counter(), Counter()
    for tid, gold in references.items():
        status, origin = predictions.get(tid, ("missing", None))
        counts[status] += 1
        totals[gold["layer"]] += 1
        if origin is None:
            continue
        layer = origin["layer"] == gold["layer"]
        step = origin["step"] == gold["step"]
        three = layer and step and origin["component"] == gold["component"]
        coordinate = "event_id" if "event_id" in origin else "call_index"
        four = three and origin[coordinate] == gold[coordinate]
        counts["layer"] += layer
        counts["step"] += step
        counts["layer_step"] += layer and step
        counts["three"] += three
        counts["four"] += four
        exact[gold["layer"]] += four
    return {
        "n": n, "answered": counts["answered"], "missing": counts["missing"],
        "abstained": counts["abstained"], "errors": counts["error"],
        "exact_correct": counts["four"], "exact_accuracy": counts["four"] / n,
        "three_field_accuracy": counts["three"] / n, "layer_step_accuracy": counts["layer_step"] / n,
        "layer_accuracy": counts["layer"] / n, "step_accuracy": counts["step"] / n,
        "by_layer": {k: {"n": size, "exact_correct": exact[k], "exact_accuracy": exact[k] / size}
                     for k, size in sorted(totals.items())},
    }


def _summary(references, predictions):
    groups = {}
    for tid, row in references.items():
        groups.setdefault(row["cohort"], {})[tid] = row
    return {
        "outside_scope": len(predictions.keys() - references.keys()),
        "overall": _compare(references, predictions),
        "by_cohort": {group: _compare(rows, predictions) for group, rows in sorted(groups.items())},
    }


def score_methods(labels, methods, ids, predictions, scope, *, dataset_name, scopes):
    """Score every method after score_snapshot has checked the full audit protocol."""
    info, references = _references(labels, scope, dataset_name, scopes)
    results = {}
    for method in methods:
        rows = {tid: _parse(predictions[method, tid]) for tid in ids}
        results[method] = _summary(references, rows)
    return {**info, "methods": results}


def evaluate(filename, scope="benchmark", method=None, *, dataset=OUTPUTS / "datasets" / DATASET):
    """Read external predictions without requiring internal audit logs or a run manifest."""
    identity, labels, scopes = load_references(Path(dataset))
    info, references = _references(labels, scope, identity["name"], scopes)
    predictions = {}
    selected_method = None
    with Path(filename).open(encoding="utf-8-sig") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"Line {number}: expected a prediction object.")
            if method is not None and row.get("method") != method:
                continue
            if predictions and row.get("method") != selected_method:
                raise ValueError("Use --method to select one method.")
            selected_method = row.get("method")
            tid = row.get("trace_id")
            if not isinstance(tid, str) or tid not in labels or tid in predictions:
                raise ValueError(f"Line {number}: unknown or repeated trace_id.")
            if row.get("criterion", CRITERION) != CRITERION or row.get("step_unit", STEP_UNIT) != STEP_UNIT:
                raise ValueError(f"Line {number}: incompatible criterion or step unit.")
            try:
                predictions[tid] = _parse(row)
            except ValueError as exc:
                raise ValueError(f"Line {number}: {exc}") from exc
    if not predictions.keys() & references.keys():
        raise ValueError("No in-scope predictions.")
    return {**info, "dataset": identity, "method": selected_method, **_summary(references, predictions)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("predictions", type=Path)
    parser.add_argument("--dataset", type=Path, default=OUTPUTS / "datasets" / DATASET,
                        help=f"Dataset directory containing public/ and private/ (default: {DATASET})")
    parser.add_argument("--scope", choices=SCOPES, default="benchmark", help=SCOPE_HELP)
    parser.add_argument("--method", help="Select one method from a multi-method JSONL file")
    args = parser.parse_args()
    try:
        result = evaluate(args.predictions, args.scope, args.method, dataset=args.dataset)
    except (OSError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()

"""Offline scoring of previously saved predictions, stratified by source and domain."""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from .annotation import check_confirmation
from .audit_protocol import (AUDIT_VERDICT_POLICY, GROUPED_TWO_STAGE_POLICY, LAYERS, TWO_STAGE, TWO_STAGE_POLICY,
                             canonical_layer, check_candidate_origin, flat_candidates, grouped_candidates,
                             verdict_explanation)
from .critical import CRITERION
from .events import step_unit
from .storage import load, read, run_path, save


def _check_three_field_verdict(entry, key):
    """Check imported verdicts without reopening a trace or changing their original bytes."""
    answered = entry["status"] == "answered"
    evidence = entry.get("evidence")
    if (not isinstance(evidence, list) or bool(evidence) != answered
            or any(not isinstance(e, str) or not e.strip() for e in evidence)):
        raise ValueError(f"Invalid attribution evidence for {key}.")
    origin = entry.get("origin")
    if not answered:
        if "origin" not in entry or origin is not None:
            raise ValueError(f"Invalid abstention for {key}.")
        return
    if not isinstance(origin, dict) or "call_index" not in origin:
        raise ValueError(f"Missing attribution coordinates for {key}.")
    layer = canonical_layer(origin.get("layer"))
    name, step, index = origin.get("component"), origin.get("step"), origin["call_index"]
    if (layer not in LAYERS or not isinstance(name, str) or not name.strip()
            or type(step) is not int or step < 1
            or (index is not None and (layer == "environment" or type(index) is not int or index < 0))):
        raise ValueError(f"Invalid attribution coordinates for {key}.")


def metrics(rows):
    # Only the label spelling changes. Keep the underlying rows and reference labels intact.
    def coordinate(origin, field):
        value = origin.get(field)
        return canonical_layer(value) if field == "layer" else value

    n = len(rows)
    answered = [r for r in rows if r["status"] == "answered"]
    counts = Counter(r["status"] for r in rows)
    confusion = defaultdict(Counter)
    for r in rows:
        predicted = coordinate(r["origin"], "layer") if r.get("origin") else r["status"]
        confusion[coordinate(r["gold"], "layer")][predicted] += 1

    def matches(*fields):
        return sum(all(coordinate(r["origin"], f) == coordinate(r["gold"], f) for f in fields)
                   for r in answered)

    origin = matches("layer", "component", "step")
    exact = matches("layer", "component", "step", "call_index")
    result = {
        "n": n, "answered": len(answered), "abstained": counts["abstained"], "errors": counts["error"],
        "coverage": len(answered) / n, "layer_accuracy": matches("layer") / n,
        "step_accuracy": matches("step") / n,
        "layer_step_accuracy": matches("layer", "step") / n,
        "origin_accuracy": origin / n,
        "origin_accuracy_when_answered": origin / len(answered) if answered else None,
        "exact_event_accuracy": exact / n,
        # Preserve the historical meaning of this more specific, conditional score.
        "accuracy_when_answered": exact / len(answered) if answered else None,
        "layer_confusion": dict(confusion),
    }
    # Older predictions lack the stopping fields. Missing observations must
    # not be interpreted as zero-cost reviews or as full-length decisions.
    reviewed = [r for r in rows if r["status"] in ("answered", "abstained")
                and type(r.get("stopped_early")) is bool
                and type(r.get("reviewed_steps")) is int and r["reviewed_steps"] >= 0]
    if reviewed:
        result.update(step_review_count=len(reviewed),
                      early_stop_rate=sum(r["stopped_early"] for r in reviewed) / len(reviewed),
                      mean_reviewed_steps=sum(r["reviewed_steps"] for r in reviewed) / len(reviewed))
    return result


def analyze(root, evaluation_id, labels, *, persist=False):
    """Reporter gets explicit labels. Re-scoring never invokes a model or edits predictions."""
    if not evaluation_id or Path(evaluation_id).name != evaluation_id or evaluation_id == "..":
        raise ValueError("Provide an evaluation ID.")
    directory = root / "evaluations" / evaluation_id
    if directory.is_symlink():
        raise ValueError("Expected an evaluation directory.")
    manifest = load(directory / "manifest.json")
    criterion = manifest.get("criterion")
    if "criterion" in manifest and criterion != CRITERION:
        raise ValueError("Unknown evaluation criterion")
    unit = step_unit(manifest)
    gold = {}
    selected = set(manifest["trace_ids"])
    for label in labels:
        if label["trace_id"] not in selected:
            continue
        if step_unit(label) != unit:
            raise ValueError(f"Label and evaluation use different step_unit values for {label['trace_id']}.")
        check_confirmation(label, criterion)
        if label["trace_id"] in gold:
            raise ValueError(f"Duplicate confirmed label for {label['trace_id']}")
        gold[label["trace_id"]] = label["origin"]
    predictions = read(directory / "predictions.jsonl")
    by_key = {}
    for line in predictions.splitlines():
        entry = json.loads(line)
        key = (entry["method"], entry["trace_id"])
        if step_unit(entry) != unit:
            raise ValueError(f"Prediction and evaluation use different step_unit values for {key}.")
        if entry.get("criterion") != criterion or ("criterion" in entry and criterion is None):
            raise ValueError(f"Prediction and evaluation use different criterion values for {key}.")
        if criterion == CRITERION:
            status = entry.get("status")
            if status not in ("answered", "abstained", "error") or (status == "answered") != bool(entry.get("origin")):
                raise ValueError(f"Invalid prediction status or origin for {key}.")
            if status != "error" and entry["method"] != "last_agent":
                fields = ("explanation", "counterfactual", "earliest_reason")
                # A mixed run may use different prompt versions for its methods.
                version = manifest.get(entry["method"], {}).get("prompt_version", manifest.get("prompt_version"))
                if version in ("v5", "v6", "v7", "v8", "v9", "v10", "v11"):
                    _check_three_field_verdict(entry, key)
                    if entry["method"] == TWO_STAGE and status == "answered":
                        reports = entry.get("stage_reports")
                        if (not isinstance(reports, list) or len(reports) != 1
                                or not isinstance(reports[0], dict)
                                or not isinstance(reports[0].get("candidates"), list)):
                            raise ValueError(f"Expected one local report for {key}.")
                        boundary = entry.get("changed_at_step")
                        if boundary is not None and manifest.get("profile") != "full":
                            raise ValueError(f"No independently verified change boundary for {key}.")
                        candidates = reports[0]["candidates"]
                        policy = manifest.get("two_stage", {}).get("policy")
                        if policy is None and version == "v11":
                            policy = TWO_STAGE_POLICY
                        if policy in (TWO_STAGE_POLICY, "flat_events_v4"):
                            candidates = flat_candidates(candidates)
                        elif policy == GROUPED_TWO_STAGE_POLICY:
                            candidates = grouped_candidates(candidates)
                        check_candidate_origin(entry["origin"], candidates, changed_at_step=boundary, policy=policy)
                    optional = manifest.get("verdict_policy") == AUDIT_VERDICT_POLICY
                    verdict_explanation(entry.get("explanation"), attributed=optional and status == "answered")
                    fields = ()
                for field in fields:
                    if not isinstance(entry.get(field), str) or not entry[field].strip():
                        raise ValueError(f"Missing {field} in prediction for {key}.")
        if key in by_key:
            raise ValueError(f"Duplicate prediction {key}")
        by_key[key] = entry
    included = [i for i in manifest["trace_ids"] if i in gold]
    if not included:
        raise ValueError("No confirmed labels match this evaluation.")
    group = defaultdict(list)
    for trace_id in included:
        meta = load(run_path(root, trace_id) / "summary.json")
        if step_unit(meta) != unit:
            raise ValueError(f"Run and evaluation use different step_unit values for {trace_id}.")
        for method in manifest["methods"]:
            if (method, trace_id) not in by_key:
                raise ValueError(f"Missing prediction for {method}, {trace_id}. Audit may still be running.")
            row = {**by_key[(method, trace_id)], "gold": gold[trace_id]}
            for section in ("all", "kind/" + meta["kind"], "domain/" + meta["domain"]):
                group[(method, section)].append(row)
    results = {name: {} for name in manifest["methods"]}
    for (method, section), rows in group.items():
        results[method][section] = metrics(rows)
    report = {
        "evaluation_id": evaluation_id, "trace_ids": included, "step_unit": unit,
        "criterion": criterion,
        "primary_metric": "origin_accuracy" if criterion == CRITERION else "exact_event_accuracy",
        "excluded_without_confirmed_label": sorted(set(manifest["trace_ids"]) - set(included)),
        "predictions_sha256": hashlib.sha256(predictions.encode()).hexdigest(),
        "labels_sha256": hashlib.sha256(json.dumps({i: gold[i] for i in included}, sort_keys=True).encode()).hexdigest(),
        "methods": results,
    }
    digest = hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()[:12]
    path = directory / f"scores_{digest}.json"
    if persist:
        save(path, report)
    return path if persist else None, report

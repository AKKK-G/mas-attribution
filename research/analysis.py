"""Offline scoring of previously saved predictions, stratified by source and domain."""
from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from epistemic_mas.decision_steps import STEP_UNIT
from epistemic_mas.tool_log import audit_tool_events
from .annotation import check_confirmation
from .audit_protocol import (AUDIT_VERDICT_POLICY, BINARY_SEARCH_METHODS, BINARY_SEARCH_POLICIES,
                             GROUPED_TWO_STAGE_POLICY, LAYERS, MAX_READ_CALLS, SIX_SECTION_VERSIONS,
                             STEPWISE_BASELINES,
                             TERMINAL_REPORT_METHODS, TWO_STAGE, TWO_STAGE_POLICY,
                             TWO_STAGE_STEP_EARLY, TWO_STAGE_STEP_METHODS,
                             binary_halves, binary_ranges,
                             canonical_layer, check_candidate_origin, flat_candidates, grouped_candidates,
                             verdict_explanation)
from .critical import CRITERION
from .events import audit_event_position, step_unit
from .storage import load, read, run_path, save
from .views import audit_view


_EVENT_ID_VERSIONS = ("v12", *SIX_SECTION_VERSIONS)


def _prompt_version(manifest, method):
    # A mixed run may use different prompt versions for its methods.
    return manifest.get(method, {}).get("prompt_version", manifest.get("prompt_version"))


def _check_handoff(entry, key, manifest, version):
    reports = entry.get("stage_reports")
    if (not isinstance(reports, list) or len(reports) != 1 or not isinstance(reports[0], dict)
            or not isinstance(reports[0].get("candidates"), list)):
        raise ValueError(f"Expected one local report for {key}.")
    boundary = entry.get("changed_at_step")
    if boundary is not None and manifest.get("profile") != "full":
        raise ValueError(f"No independently verified change boundary for {key}.")
    candidates = reports[0]["candidates"]
    policy = manifest.get(TWO_STAGE, {}).get("policy")
    uses_event_id = version in _EVENT_ID_VERSIONS
    if policy is None and (uses_event_id or version == "v11"):
        policy = TWO_STAGE_POLICY if uses_event_id else "flat_events_v5"
    if uses_event_id != (policy == TWO_STAGE_POLICY):
        raise ValueError(f"Incompatible prompt and two-stage coordinate policy for {key}.")
    if policy in (TWO_STAGE_POLICY, "flat_events_v5", "flat_events_v4"):
        candidates = flat_candidates(candidates, policy=policy)
    elif policy == GROUPED_TWO_STAGE_POLICY:
        candidates = grouped_candidates(candidates)
    check_candidate_origin(entry["origin"], candidates, changed_at_step=boundary, policy=policy)


def _check_binary_search(entry, key, manifest):
    """Replay each split from the recorded step IDs, including for abstentions."""
    method = entry["method"]
    config = manifest.get(method, {})
    if (_prompt_version(manifest, method) not in SIX_SECTION_VERSIONS
            or config.get("policy") != BINARY_SEARCH_POLICIES[method]):
        raise ValueError(f"Incompatible binary search policy for {key}.")
    ids = entry.get("search_step_ids")
    reports = entry.get("stage_reports")
    if (not isinstance(ids, list) or not isinstance(reports, list)
            or any(type(i) is not int or i < 1 for i in ids)
            or any(a >= b for a, b in zip(ids, ids[1:]))
            or step_unit(entry) == STEP_UNIT and ids and ids[-1] != len(ids)):
        raise ValueError(f"Invalid binary search steps for {key}.")

    reads = entry.get("final_read_calls")
    if type(reads) is not int or reads < 0 or (not ids and reads):
        raise ValueError(f"Invalid final read count for {key}.")
    for report in reports:
        halves = binary_halves(ids)
        if (not isinstance(report, dict) or set(report) != {"left", "right", "half", "read_calls"}
                or report["half"] not in ("left", "right")
                or any(report[side] != bounds or any(type(i) is not int for i in report[side])
                       for side, bounds in binary_ranges(halves).items())
                or type(report["read_calls"]) is not int or report["read_calls"] < 0):
            raise ValueError(f"Invalid binary search round for {key}.")
        reads += report["read_calls"]
        ids = halves[report["half"]]
    limit = 0 if manifest.get("profile") == "interaction" else MAX_READ_CALLS
    if type(entry.get("read_calls")) is not int or reads != entry["read_calls"] or reads > limit:
        raise ValueError(f"Invalid binary search read count for {key}.")

    selected = entry.get("selected_step")
    if not ids and "selected_step" in entry and selected is None and entry["status"] == "abstained":
        return
    if (type(selected) is not int or ids != [selected]
            or entry["status"] == "answered" and entry["origin"].get("step") != selected):
        raise ValueError(f"Binary search did not resolve to selected_step for {key}.")


def _check_stepwise(entry, key, manifest):
    """Check the saved first pass against the trace length before replaying the second pass."""
    from .stepwise import validate_stepwise

    method = entry["method"]
    config = manifest.get(method, {})
    # Both handoffs use the same archived six-field findings and zero-based verdict indices.
    policy = config.get("policy")
    if (_prompt_version(manifest, method) != "v16" or not isinstance(policy, str) or policy not in STEPWISE_BASELINES
            or config.get("candidate_policy") != TWO_STAGE_POLICY
            or config.get("early_stop") is not (method == TWO_STAGE_STEP_EARLY)
            or entry.get("profile") != manifest.get("profile")):
        raise ValueError(f"Incompatible stepwise audit policy for {key}.")
    # Older manifests may omit the snapshot name. They used 60 reads per phase.
    suffix = "_concise" if config.get("prompt_style") == "concise" else ""
    baselines = {name + suffix: limits for name, limits in STEPWISE_BASELINES[policy].items()}
    baseline = config.get("prompt_baseline")
    if "prompt_baseline" in config and (not isinstance(baseline, str) or baseline not in baselines):
        raise ValueError(f"Stepwise prompt baseline does not match policy for {key}.")
    limits = (0, 0) if entry.get("profile") == "interaction" else baselines.get(baseline, (60, 60))
    for field, expected in zip(("local_max_reads", "judge_max_reads", "max_read_calls"), (*limits, sum(limits))):
        if field in config and (type(config[field]) is not int or config[field] != expected):
            raise ValueError(f"Invalid stepwise read budget for {key}.")
    count = manifest.get("step_counts", {}).get(entry["trace_id"])
    if type(count) is not int or count < 0 or entry.get("reviewed_steps") != count:
        raise ValueError(f"Missing or mismatched local step count for {key}.")
    validate_stepwise(entry, local_limit=limits[0], judge_limit=limits[1])


def _check_three_field_verdict(entry, key, *, manifest=None, verify_legacy_handoff=False):
    """Check imported verdicts without reopening a trace or changing their original bytes."""
    answered = entry["status"] == "answered"
    evidence = entry.get("evidence")
    if (not isinstance(evidence, list) or bool(evidence) != answered
            or any(not isinstance(e, str) or not e.strip() for e in evidence)):
        raise ValueError(f"Invalid attribution evidence for {key}.")
    origin = entry.get("origin")
    method = entry.get("method")
    if manifest and (manifest.get("prompt_style") == "concise" or entry.get("prompt_style") == "concise"):
        if (entry.get("prompt_style") != manifest.get("prompt_style")
                or manifest.get(method, {}).get("prompt_style") != manifest.get("prompt_style")):
            raise ValueError(f"Inconsistent concise prompt metadata for {key}.")
    if answered and not isinstance(origin, dict):
        raise ValueError(f"Missing attribution coordinates for {key}.")
    if method in BINARY_SEARCH_METHODS:
        _check_binary_search(entry, key, manifest or {})
    elif method in TWO_STAGE_STEP_METHODS:
        _check_stepwise(entry, key, manifest or {})
    if not answered:
        if "origin" not in entry or origin is not None:
            raise ValueError(f"Invalid abstention for {key}.")
        return
    version = _prompt_version(manifest or {}, method)
    layer = canonical_layer(origin.get("layer"))
    if method in TERMINAL_REPORT_METHODS and version in _EVENT_ID_VERSIONS:
        audit_event_position(dict(origin, layer=layer))
    else:
        if "call_index" not in origin or "event_id" in origin:
            raise ValueError(f"Missing or conflicting attribution coordinates for {key}.")
        name, step, index = origin.get("component"), origin.get("step"), origin["call_index"]
        if (layer not in LAYERS or not isinstance(name, str) or not name.strip()
                or type(step) is not int or step < 1
                or (index is not None and (layer == "environment" or type(index) is not int or index < 0))):
            raise ValueError(f"Invalid attribution coordinates for {key}.")
    # Historical snapshot imports only required the final verdict. Human-label
    # analysis has always rechecked the handoff. Event-ID reports check both paths.
    if method == TWO_STAGE and (version in _EVENT_ID_VERSIONS or verify_legacy_handoff):
        _check_handoff(entry, key, manifest, version)


def _human_event_origin(run, origin):
    """Resolve a confirmed call_index against the public ledger without editing the label."""
    layer = canonical_layer(origin["layer"])
    if layer == "environment":
        return dict(origin, event_id=None)
    ledger = None
    if (run / "audit").exists() or (run / "private").exists():
        with audit_view(run, include_materials=False) as audit:
            ledger = audit_tool_events(audit, include_environment=False)
    component = "agent" if layer == "agent" else "tool_name"
    ids = [e["event_id"] for e in (ledger or {}).get("events", [])
           if e["step_id"] == origin["step"] and e["call_index"] == origin["call_index"]
           and e[component] == origin["component"]
           and (layer == "agent" or e["execution_status"] != "rejected")]
    if len(ids) == 1:
        return dict(origin, event_id=ids[0])
    if not ids and layer == "agent" and origin["call_index"] is None:
        return dict(origin, event_id=None)
    # Multiple unindexed requests can share one decision. Do not guess an event.
    return origin


def _same_event(predicted, gold):
    field = "event_id" if "event_id" in predicted else "call_index"
    # An unknown reference is distinct from an explicit null coordinate.
    return (field in predicted and field in gold and type(predicted[field]) is type(gold[field])
            and predicted[field] == gold[field])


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

    def matches(*fields, exact=False):
        return sum(all(coordinate(r["origin"], f) == coordinate(r["gold"], f) for f in fields)
                   and (not exact or _same_event(r["origin"], r["gold"]))
                   for r in answered)

    origin = matches("layer", "component", "step")
    exact = matches("layer", "component", "step", exact=True)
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
                version = _prompt_version(manifest, entry["method"])
                if (entry["method"] in BINARY_SEARCH_METHODS or entry["method"] in TWO_STAGE_STEP_METHODS
                        or version in ("v5", "v6", "v7", "v8", "v9", "v10", "v11", *_EVENT_ID_VERSIONS)):
                    _check_three_field_verdict(entry, key, manifest=manifest, verify_legacy_handoff=True)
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
    needs_event_id = any(_prompt_version(manifest, m) in _EVENT_ID_VERSIONS
                         for m in manifest["methods"] if m in TERMINAL_REPORT_METHODS)
    for trace_id in included:
        run = run_path(root, trace_id)
        meta = load(run / "summary.json")
        if step_unit(meta) != unit:
            raise ValueError(f"Run and evaluation use different step_unit values for {trace_id}.")
        reference = _human_event_origin(run, gold[trace_id]) if needs_event_id else gold[trace_id]
        for method in manifest["methods"]:
            if (method, trace_id) not in by_key:
                raise ValueError(f"Missing prediction for {method}, {trace_id}. Audit may still be running.")
            row = {**by_key[(method, trace_id)], "gold": reference}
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

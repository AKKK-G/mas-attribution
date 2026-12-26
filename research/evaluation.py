"""Produce blind predictions. No gold annotations, grades or injection logs are loaded here."""
from __future__ import annotations

import json
import os
import tempfile
import time
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from epistemic_mas.function_calls import FunctionCall
from epistemic_mas.llm_client import LLMTruncatedResponse
from .audit_protocol import (ALL_AT_ONCE, AUDIT_METHODS, AUDIT_PROMPT_LAYOUT, AUDIT_PROMPT_VERSION,
                             AUDIT_READ_POLICY, AUDIT_TOOL_HISTORY_POLICY, AUDIT_VERDICT_POLICY,
                             BINARY_SEARCH_BASELINES, BINARY_SEARCH_METHODS, BINARY_SEARCH_POLICIES,
                             CONCISE_METHODS,
                             JUDGE_READS, LAYERS, LEGACY_TRACE_GUIDE_VERSION, LOCAL_OUTPUT_TOKENS, LOCAL_READS,
                             LOCAL_RETRY_OUTPUT_TOKENS,
                             MAX_FORMAT_RETRIES, MAX_LENGTH_RETRIES, MAX_READ_CALLS,
                             OUTPUT_TOKENS, RETRY_OUTPUT_TOKENS, SPECIALIST_READS, STEP_METHODS,
                             STEP_JUDGE_READS, STEP_LOCAL_READS, STEP_MAX_READ_CALLS,
                             OUTPUT_LIMIT_POLICY, SIX_SECTION_BASELINE, SIX_SECTION_LAYOUT, SIX_SECTION_PROMPT_VERSION,
                             TERMINAL_REPORT_METHODS,
                             TERMINAL_REPORT_POLICY, TRACE_ENCODING, TRACE_GUIDE_VERSION, TWO_STAGE, TWO_STAGE_POLICY,
                             TWO_STAGE_BASELINE, TWO_STAGE_PROMPT_LAYOUT, TWO_STAGE_PROMPT_VERSION,
                             TWO_STAGE_STEP, TWO_STAGE_STEP_BASELINE, TWO_STAGE_STEP_EARLY, TWO_STAGE_STEP_METHODS,
                             TWO_STAGE_STEP_POLICY,
                             terminal_report)
from .auditors import METHODS, PROFILES, _json, predict
from .critical import CRITERION
from .events import step_unit
from .providers import AUDIT_TIMEOUT_SECONDS, audit_deepseek
from .storage import run_path, save


def audit_request_budget(method: str, steps: int, read_budget: int, *, candidates: int = 0) -> int:
    """Network attempts per trace and method, shared across all its stages."""
    if method in TWO_STAGE_STEP_METHODS:
        stages = steps + candidates
    elif method in STEP_METHODS:
        stages = steps + 1
    elif method in BINARY_SEARCH_METHODS:
        # Halving the interval takes at most ceil(log2(steps)) decisions, then one final verdict.
        stages = max(0, steps - 1).bit_length() + 1
    else:
        stages = {"layer_wise": len(LAYERS) + 1, "contract": 2, TWO_STAGE: 2}.get(method, 1)
    # Keep the stage allowance for long stepwise audits and views without reads.
    stage_budget = max(5, stages + 3)
    if method in AUDIT_METHODS:
        stage_budget += stages * MAX_FORMAT_RETRIES
    return max(2 * read_budget, read_budget + stage_budget)


class _StepwiseBudget:
    """Size the second pass from the validated first pass without capping candidates per step."""

    def __init__(self, auditor, client, method, steps, reads):
        self.provider = getattr(client, "provider", None)
        self._complete = auditor.complete
        self.request_records = 0
        self.early_snapshot = None
        self.client = client
        self.method, self.steps, self.reads = method, steps, reads
        self.max_calls = audit_request_budget(method, steps, reads)

    def complete(self, **request):
        self.request_records += 1
        return self._complete(**request)

    def accounting(self):
        # The provider increments nested counters in place, including on retries.
        return dict(api_calls=self.client.call_count, max_api_calls=self.max_calls,
                    request_records=self.request_records, cache_hits=getattr(self.client, "cache_hits", 0),
                    usage=deepcopy(self.client.usage))

    def capture_early(self, result):
        self.early_snapshot = dict(result, **self.accounting())

    def reserve_candidates(self, count):
        self.max_calls = audit_request_budget(self.method, self.steps, self.reads, candidates=count)
        if hasattr(self.client, "max_calls"):
            self.client.max_calls = self.max_calls


class _RecordedClient:
    """Capture the exact audit inputs after evidence selection and lossless serialization."""

    def __init__(self, client, path: Path, profile: str, *, method: str | None = None):
        self.client = client
        self.provider = getattr(client, "provider", None)
        self.path = path
        self.profile = profile
        self.json_reports_only = method in TERMINAL_REPORT_METHODS
        self.binary = method in BINARY_SEARCH_METHODS
        self.stepwise = method in TWO_STAGE_STEP_METHODS
        self.number = 0

    def _log_length(self, record: dict) -> None:
        """Private per-attempt diagnostics, never a tool result or a prediction."""
        log = self.path / "truncations.jsonl"
        row = dict(record, request_number=self.number)
        if self.json_reports_only and not row.get("tool_calls"):
            # A truncated submission is not a report, even if a fragment parses.
            row["content"] = None
        with os.fdopen(os.open(log, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600),
                       "a", encoding="utf-8") as stream:
            stream.write(json.dumps(row, ensure_ascii=True, separators=(",", ":")) + "\n")

    def _log_stream(self, snapshot: dict) -> None:
        """Replace a single private checkpoint per network attempt, outside the evidence packet."""
        directory = self.path / "stream"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / f"{self.number:03d}-{snapshot['attempt']:04d}.json"
        row = dict(snapshot, request_number=self.number, updated_at=time.time())
        # Discard ordinary successful prose. Only interrupted attempts and
        # output-length failures need a redacted diagnostic fragment.
        if row["complete"] and row["finish_reason"] != "length":
            row.pop("content", None)
        save(path, row)

    def complete(self, *, messages, tools, temperature, max_tokens, response_format=None):
        self.number += 1
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.path / f"{self.number:03d}.json"
        request = dict(messages=messages, tools=tools, temperature=temperature)
        if max_tokens is not None:
            request["max_tokens"] = max_tokens
        if response_format is not None:
            request["response_format"] = response_format
        entry = dict(criterion=CRITERION, profile=self.profile, request=request, status="pending", response=None)
        if getattr(self.client, "stream", False) is True:
            entry["transport"] = {"stream": True, "stream_options": {"include_usage": True}}
        save(path, entry)
        supports_logging = hasattr(self.client, "on_truncation")
        if supports_logging:
            previous = self.client.on_truncation
            self.client.on_truncation = self._log_length
        log_stream = getattr(self.client, "stream", False) is True and hasattr(self.client, "on_stream_snapshot")
        if log_stream:
            previous_snapshot = self.client.on_stream_snapshot
            self.client.on_stream_snapshot = self._log_stream
        manages_length = hasattr(self.client, "auto_expand_on_truncation")
        if manages_length:
            previous_auto = self.client.auto_expand_on_truncation
            self.client.auto_expand_on_truncation = False
        try:
            answer = self.client.complete(**{**request, "max_tokens": max_tokens})
        except LLMTruncatedResponse:
            save(path, dict(entry, status="truncated", finish_reason="length", error_type="LLMTruncatedResponse"))
            raise LLMTruncatedResponse("LLMTruncatedResponse: audit output limit reached.") from None
        except Exception as exc:
            # An HTTP error may include private request data in its message.
            save(path, dict(entry, status="error", error_type=type(exc).__name__))
            raise RuntimeError(f"Audit provider failed with {type(exc).__name__}.") from None
        finally:
            if supports_logging:
                self.client.on_truncation = previous
            if log_stream:
                self.client.on_stream_snapshot = previous_snapshot
            if manages_length:
                self.client.auto_expand_on_truncation = previous_auto
        text = answer.get("content")
        entry.update(status="returned", response=text if isinstance(text, str) else None)
        if self.json_reports_only and not answer.get("tool_calls"):
            report = (terminal_report(text, binary=self.binary, stepwise=self.stepwise)
                      if isinstance(text, str) else None)
            entry.update(response=report, report_extracted=report is not None)
        # Pair these public calls by ID with role=tool messages in the next
        # recorded request. Never persist the provider's full assistant object.
        if answer.get("tool_calls"):
            entry["tool_content_present"] = bool(isinstance(text, str) and text.strip())
            try:
                entry["response_tool_calls"] = [c.assistant_call() for c in FunctionCall.from_message(answer)]
            except ValueError:
                entry["status"] = "invalid_tool_calls"
                save(path, entry)
                raise
        save(path, entry)
        return answer


def _add_usage(summary, row):
    """Count each physical run once, even if it yields multiple predictions."""
    usage = row.get("usage") or {}
    network = usage.get("network", {})
    counts = {key: network.get(key, 0) for key in ("prompt_tokens", "completion_tokens", "total_tokens")}
    calls = row.get("api_calls", 0)
    counts.update(predictions=1, errors=int(row["status"] == "error"), api_calls=calls,
                  cache_hits=row.get("cache_hits", 0), local_cache_tokens=usage.get("cache", {}).get("total_tokens", 0),
                  rows_without_network_tokens=int(calls > 0 and not counts["total_tokens"]))
    method = summary["methods"].setdefault(row["method"], {})
    if "request_records" in row:
        method["request_records"] = method.get("request_records", 0) + row["request_records"]
    if "derived_from" in row:
        method["derived_from"] = row["derived_from"]
    for totals in ([method] if "derived_from" in row else [method, summary["actual"]]):
        for key, value in counts.items():
            totals[key] = totals.get(key, 0) + value


def run_audits(root, ids, methods, *, model, make_client, persist=False, legacy_tools=None,
               profile: str = "full", views: dict[str, Path] | None = None, dataset=None, concise=False):
    if profile not in PROFILES:
        raise ValueError(f"Unknown audit profile {profile!r}")
    # Raw provider caches may include non-public assistant fields. The durable
    # audit log below retains only the evidence-facing request and public reply.
    with tempfile.TemporaryDirectory(prefix="acl-audit-") as tmp:
        target = root / "evaluations" if persist else Path(tmp)
        directory, errors = _predict(root, ids, methods, model, make_client, target, persist, legacy_tools,
                                     profile, views, Path(tmp) / "requests", dataset=dataset, concise=concise)
    return directory if persist else None, errors


def _predict(root, ids, methods, model, make_client, target, persist, legacy_tools, profile, views, cache, *,
             dataset=None, concise=False):
    ids = list(dict.fromkeys(ids))
    methods = list(dict.fromkeys(methods))
    if not ids or not methods or not set(methods) <= set(METHODS):
        raise ValueError("Provide one or more traces and supported audit methods.")
    if type(concise) is not bool or concise and not set(methods) <= set(CONCISE_METHODS):
        raise ValueError("The concise prompt supports only " + ", ".join(CONCISE_METHODS) + ".")
    # Full review subsumes the early-stop strategy, regardless of argument order.
    executed_methods = list(methods)
    if TWO_STAGE_STEP in methods:
        executed_methods = [m for m in methods if m != TWO_STAGE_STEP_EARLY]
        methods = [name for m in executed_methods
                   for name in (TWO_STAGE_STEP_METHODS if m == TWO_STAGE_STEP else (m,))]
    if views is None:
        views = {i: run_path(root, i) / "audit" for i in ids}
    else:
        if any(not i or Path(i).name != i or i in (".", "..") or i not in views for i in ids):
            raise ValueError("Provide a valid audit view for every trace ID.")
        views = {i: Path(views[i]) for i in ids}
    for path in views.values():
        if path.is_symlink() or not (path / "trajectory.json").is_file():
            raise ValueError(f"Missing audit view: {path}")
    units, lengths = set(), {}
    for trace_id, path in views.items():
        trace = _json(path, "trajectory.json")
        units.add(step_unit(trace))
        lengths[trace_id] = len(trace["steps"])
    if len(units) != 1:
        raise ValueError("Evaluate model decisions and legacy role assignments separately.")
    unit = units.pop()
    directory = target / uuid4().hex[:16]
    directory.mkdir(mode=0o700, parents=True)
    # A mixed batch must keep the ordinary methods on their own read and request caps.
    read_budgets = {
        method: (0 if profile == "interaction" or method == "last_agent" else
                 STEP_MAX_READ_CALLS if method in TWO_STAGE_STEP_METHODS else MAX_READ_CALLS)
        for method in methods
    }
    read_budget = max(read_budgets.values())
    shared = {"report_policy": TERMINAL_REPORT_POLICY, "allow_preface": True, "trace_guide": TRACE_GUIDE_VERSION}
    if concise:
        shared["prompt_style"] = "concise"
    prompted = set(methods) - {"last_agent"}
    six_sections = bool(prompted) and prompted.issubset(TERMINAL_REPORT_METHODS)
    guide = TRACE_GUIDE_VERSION if six_sections else LEGACY_TRACE_GUIDE_VERSION
    layouts = {ALL_AT_ONCE: {**shared, "prompt_layout": SIX_SECTION_LAYOUT,
                             "prompt_baseline": SIX_SECTION_BASELINE,
                             "prompt_version": SIX_SECTION_PROMPT_VERSION}} if ALL_AT_ONCE in methods else {}
    for method in BINARY_SEARCH_METHODS:
        if method not in methods:
            continue
        layouts[method] = {
            **shared, "policy": BINARY_SEARCH_POLICIES[method], "prompt_layout": SIX_SECTION_LAYOUT,
            "prompt_baseline": BINARY_SEARCH_BASELINES[method], "prompt_version": SIX_SECTION_PROMPT_VERSION,
            "max_read_calls": read_budgets[method], "transfer_unused_reads": True,
            "max_format_retries_per_stage": MAX_FORMAT_RETRIES,
        }
    source = {"dataset": dataset} if dataset is not None else {}
    if concise:
        source["prompt_style"] = "concise"
    if make_client is audit_deepseek and set(methods) != {"last_agent"}:
        source["timeout"] = AUDIT_TIMEOUT_SECONDS
        source.update(stream=True, stream_options={"include_usage": True})
    two_stage = {
        **shared, "policy": TWO_STAGE_POLICY, "prompt_layout": TWO_STAGE_PROMPT_LAYOUT,
        "prompt_baseline": TWO_STAGE_BASELINE, "prompt_version": TWO_STAGE_PROMPT_VERSION,
        "local_max_reads": min(LOCAL_READS, read_budget), "judge_max_reads": min(JUDGE_READS, read_budget),
        "transfer_unused_reads": False,
        "local_output_tokens": LOCAL_OUTPUT_TOKENS, "judge_output_tokens": OUTPUT_TOKENS,
        "local_length_retry_tokens": LOCAL_RETRY_OUTPUT_TOKENS, "max_format_retries_per_stage": MAX_FORMAT_RETRIES,
    }
    if TWO_STAGE in methods:
        layouts[TWO_STAGE] = two_stage
    for method in TWO_STAGE_STEP_METHODS:
        if method in methods:
            source["step_counts"] = lengths
            layouts[method] = {
                **two_stage, "policy": TWO_STAGE_STEP_POLICY, "early_stop": method == TWO_STAGE_STEP_EARLY,
                "prompt_baseline": TWO_STAGE_STEP_BASELINE,
                "max_read_calls": read_budgets[method],
                "local_max_reads": STEP_LOCAL_READS if read_budgets[method] else 0,
                "judge_max_reads": STEP_JUDGE_READS if read_budgets[method] else 0,
                "candidate_policy": TWO_STAGE_POLICY, "shared_reads_within_stage": True,
            }
    if TWO_STAGE_STEP in methods:
        layouts[TWO_STAGE_STEP_EARLY]["derived_from"] = TWO_STAGE_STEP
    if concise:
        for layout in layouts.values():
            layout["prompt_baseline"] += "_concise"
    save(directory / "manifest.json", {"trace_ids": ids, "methods": methods, "model": model, "profile": profile,
                                       "executed_methods": executed_methods,
                                       **source, **layouts,
                                       "prompt_version": SIX_SECTION_PROMPT_VERSION if six_sections else AUDIT_PROMPT_VERSION,
                                       "prompt_layout": SIX_SECTION_LAYOUT if six_sections else AUDIT_PROMPT_LAYOUT,
                                       "read_policy": AUDIT_READ_POLICY if read_budget else None,
                                       "tool_history_policy": AUDIT_TOOL_HISTORY_POLICY if read_budget else None,
                                       "verdict_policy": AUDIT_VERDICT_POLICY,
                                       "trace_guide": guide if prompted else None,
                                       "trace_encoding": TRACE_ENCODING, "output_limit_policy": OUTPUT_LIMIT_POLICY,
                                       "output_tokens": OUTPUT_TOKENS, "retry_output_tokens": RETRY_OUTPUT_TOKENS,
                                       "max_length_retries_per_request": MAX_LENGTH_RETRIES,
                                       "lossless_methods": [m for m in methods if m != "last_agent"],
                                       "layer_specialist_max_reads": SPECIALIST_READS if read_budget and "layer_wise" in methods else 0,
                                       "max_read_calls": read_budget, "max_read_calls_by_method": read_budgets,
                                       "step_unit": unit, "criterion": CRITERION})
    if persist:
        print(f"Predictions  {directory}", flush=True)
    errors = 0
    summary = {"methods": {}, "actual": {}} if set(methods).intersection(TWO_STAGE_STEP_METHODS) else None
    with (directory / "predictions.jsonl").open("x", encoding="utf-8") as log:
        for method in executed_methods:
            for trace_id, view in views.items():
                base = {"trace_id": trace_id, "profile": profile, "step_unit": unit, "criterion": CRITERION}
                row = dict(base, method=method)
                client = auditor = None
                try:
                    if method != "last_agent":
                        request_budget = audit_request_budget(method, lengths[trace_id], read_budgets[method])
                        client = make_client(model, cache / method / trace_id, request_budget)
                        row["max_api_calls"] = request_budget
                    auditor = client
                    if persist and client is not None:
                        auditor = _RecordedClient(client, directory / "audit_calls" / method / trace_id,
                                                  profile, method=method)
                    if method in TWO_STAGE_STEP_METHODS and client is not None:
                        auditor = _StepwiseBudget(auditor, client, method, lengths[trace_id], read_budgets[method])
                    result = predict(view, method, auditor, legacy=(legacy_tools or {}).get(trace_id),
                                     profile=profile, concise=concise)
                    if result.get("criterion") != CRITERION:
                        raise ValueError("Auditor did not use the evaluation criterion")
                    row.update(status="answered" if result["origin"] else "abstained", **result)
                except (ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
                    # Infrastructure errors and invalid outputs are not model abstentions.
                    row.update(status="error", error=f"{type(exc).__name__}: {exc}")
                    errors += 1
                if isinstance(auditor, _StepwiseBudget):
                    row.update(auditor.accounting())
                elif client is not None:
                    row.update(api_calls=client.call_count, usage=client.usage)
                    if summary is not None:
                        row["cache_hits"] = getattr(client, "cache_hits", 0)
                rows = [row]
                if method == TWO_STAGE_STEP:
                    # Without a suffix both strategies used the same requests. Errors
                    # before the boundary also affect both, but count only once.
                    prefix = auditor.early_snapshot if isinstance(auditor, _StepwiseBudget) else None
                    early = row
                    if prefix is not None:
                        early = dict(base, **prefix, status="answered" if prefix["origin"] else "abstained")
                        if concise:
                            early["prompt_style"] = "concise"
                    rows.append(dict(early, method=TWO_STAGE_STEP_EARLY, derived_from=method))
                for prediction in rows:
                    if summary is not None:
                        _add_usage(summary, prediction)
                    print(prediction["method"], trace_id, prediction["status"], flush=True)
                    line = json.dumps(prediction, ensure_ascii=False)
                    if not persist:
                        print(line)
                    log.write(line + "\n")
                log.flush()
    if summary is not None:
        save(directory / "usage_summary.json", summary)
        for name, totals in (*summary["methods"].items(), ("actual", summary["actual"])):
            print(f"Usage  {name}  api_calls={totals['api_calls']}  total_tokens={totals['total_tokens']}"
                  f"  local_cache_tokens={totals['local_cache_tokens']}", flush=True)
    return directory, errors

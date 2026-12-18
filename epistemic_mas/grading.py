"""Read-only grading of private runs. No model, interaction loop or audit exporter is required."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ._oracle_dacode import evaluate_file_result, file_sha256
from ._oracle_spider import evaluate_result as evaluate_spider_csv
from .task_adapter import DEFAULT_PYTHON


def evaluate_deliverable_oracle(
    task: dict[str, Any],
    run_dir: Path,
    deliverable_meta: dict[str, Any],
    *,
    python: Path = DEFAULT_PYTHON,
) -> dict[str, Any]:
    """Backend-only ground-truth evaluation of a frozen deliverable version.

    NEVER exposed to agents during execution or to auditors during benchmark evaluation.
    """
    run_dir = Path(run_dir).resolve()
    domain = task.get("benchmark_domain", "local")
    if deliverable_meta.get("exit_code") != 0 or deliverable_meta.get("timed_out"):
        return {
            "task_id": task["task_id"],
            "status": "scored",
            "official_score": 0,
            "strict_score": 0,
            "reason": "Deliverable script execution failed or timed out.",
        }
    outputs = deliverable_meta.get("outputs") or {}
    if domain == "local":
        return {
            "task_id": task["task_id"], "status": "unscored",
            "official_score": None, "strict_score": None,
            "reason": "Local task without a reference evaluator.",
        }
    if domain == "spider2":
        target_name = task["expected_output_filename"]
        entry = outputs.get(target_name)
        if not entry and len(outputs) == 1:
            # Check single CSV output only if named result.csv; enforce exact filename if specified
            entry = outputs.get("result.csv")
        if not entry:
            return {
                "task_id": task["task_id"],
                "status": "scored",
                "official_score": 0,
                "strict_score": 0,
                "reason": f"Expected `{target_name}` was not produced.",
            }
        pred_path = run_dir / entry["path"]
        return evaluate_spider_csv(task, pred_path)

    # DA-Code evaluation adapter expects `result_meta` with `exit_code`, `timed_out`, `outputs`, `stdout`
    return evaluate_file_result(task, run_dir, deliverable_meta, python=python)


def grade_record(
    task: dict[str, Any], run_dir: Path, record: dict[str, Any], *, python: Path = DEFAULT_PYTHON,
) -> dict[str, Any]:
    """Return fresh grades only. Leave the saved run, supplied record and task unchanged."""
    run_dir = Path(run_dir).resolve(strict=True)
    if (record["task_id"] != task["task_id"]
            or record["benchmark_domain"] != task.get("benchmark_domain", "local")):
        raise ValueError("The grading task and recorded run do not match.")
    submitted = record.get("submitted_version")
    versions = record["deliverables_index"]
    if submitted is not None and submitted not in versions:
        raise ValueError("The submitted version is absent from the recorded deliverables.")
    grades = {}
    for version, meta in versions.items():
        for output in meta.get("outputs", {}).values():
            path = run_dir / output["path"]
            if (not path.is_relative_to(run_dir / "frozen_artifacts")
                    or path.resolve() != path or not path.is_file()
                    or file_sha256(path) != output["sha256"]):
                raise ValueError(f"Missing or modified frozen output for {version!r}.")
        grades[version] = evaluate_deliverable_oracle(task, run_dir, meta, python=python)
    final = grades[submitted] if submitted is not None else {
        "status": "incomplete",
        "strict_score": 0,
        "official_score": 0,
        "reason": "Run ended without calling submit.",
    }
    return {"final_evaluation": final, "version_evaluations": grades}

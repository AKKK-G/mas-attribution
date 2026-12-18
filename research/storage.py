"""Private run catalog and file I/O. Only audit/ is shared with auditors."""
from pathlib import Path
import json

PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUTPUTS = PROJECT_ROOT / "outputs"


def read(path):
    return Path(path).read_text(encoding="utf-8")


def load(path):
    return json.loads(read(path))


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def catalog(root):
    for path in sorted((root / "runs").glob("*/summary.json")):
        summary = load(path)
        if path.parent.name != summary["trace_id"]:
            raise ValueError(f"Trace ID mismatch at {path}")
        # Early pilot summaries have no digest. Recover it in memory only.
        if (summary.get("status") == "submitted" and "prompt_sha256" not in summary
                and (path.parent / "audit/roles.json").is_file()
                and (path.parent / "private/private_run_record.json").is_file()):
            from epistemic_mas.prompts import frozen_prompts
            summary["prompt_sha256"] = frozen_prompts(path.parent / "private").digest
        yield summary


def outcome(summary):
    grade = summary.get("evaluation", {})
    if summary["status"] != "submitted":
        return summary["status"]
    if grade.get("status") != "scored" or grade.get("strict_score") not in (0, 1):
        return "unscored"
    if grade["strict_score"] == 0:
        return "failure"
    return "seed" if summary["kind"] == "natural" else "branch_pass"


def run_path(root, trace_id):
    if not trace_id or Path(trace_id).name != trace_id or trace_id in (".", ".."):
        raise ValueError("Expected a run ID, not a path")
    seed = root / "runs" / trace_id
    if seed.is_symlink() or not seed.is_dir():
        raise ValueError("Unknown run ID")
    return seed


def seed_run(root, trace_id):
    seed = run_path(root, trace_id)
    if outcome(load(seed / "summary.json")) != "seed":
        raise ValueError("A submitted, strictly passing natural run is required.")
    return seed

"""Show progress and checkpoint completed actions even if collection is interrupted."""
import json

from epistemic_mas.decision_steps import INDEX_FILE


class TraceRecorder:
    def __init__(self, run):
        self.path = run / "private" / "assignments.jsonl"

    def __call__(self, step):
        action = step["output"]
        kind, payload = action["action_type"], action["action_payload"]
        detail = payload.get("target_role") or payload.get("status") or payload.get("deliverable_version") or ""
        path = self.path.parent / INDEX_FILE
        steps = json.loads(path.read_bytes())["steps"] if path.exists() else []
        decision = next((s["step_id"] for s in reversed(steps) if s["assignment_id"] == step["step_id"]), None)
        where = f"step {decision}" if decision else "no completed decision"
        print(f"[{where}, assignment {step['step_id']}] {step['agent']} → {kind} {detail}".strip(), flush=True)
        with self.path.open("a", encoding="utf-8") as log:
            log.write(json.dumps(step, ensure_ascii=False) + "\n")

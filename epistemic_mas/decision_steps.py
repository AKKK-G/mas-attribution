"""The experiment clock. Raw replay keys are (assignment, turn), never API counts."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import NamedTemporaryFile

STEP_UNIT = "model_decision"
RAW_UNIT = "role_assignment"
INDEX_FILE = "decision_steps.json"


def _positive(k):
    return type(k) is int and k > 0


def _log(root: Path, filename: str, field: str) -> list:
    path = root / filename
    if root.is_symlink() or path.is_symlink():
        raise ValueError(f"Unsafe replay log: {filename}")
    if not path.exists():
        return []
    if not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f"Invalid replay log: {filename}")
    doc = json.loads(path.read_bytes())
    if (doc.get("schema_version") != 1 or not isinstance(doc.get(field), list)
            or doc.get("step_unit", RAW_UNIT) != RAW_UNIT):
        raise ValueError(f"Expected raw replay coordinates in {filename}.")
    return doc[field]


def assignments_of(record: dict) -> list:
    """Private handoffs for the replay engine, including pre-decision-clock runs."""
    if "assignments" in record:
        return record["assignments"]
    if record.get("step_unit") == STEP_UNIT:
        raise ValueError("Missing private assignment history")
    return record["steps"]


class DecisionIndex:
    """Build the same bijection on capture, replay, public projection and migration."""

    def __init__(self, turns, events):
        self.steps = []
        self.excluded = []
        self._turns, self._events = {}, {}
        self._first, self._last = {}, {}
        previous, last_role = (0, 0), None
        for turn in turns:
            a, t, role = turn["step_id"], turn["turn_id"], turn["agent"]
            if (not _positive(a) or not _positive(t) or (a, t) <= previous
                    or t != (previous[1] + 1 if a == previous[0] else 1)
                    or (a == previous[0] and role != last_role)):
                raise ValueError(f"Invalid assignment/turn sequence at {a}/{t}")
            previous, last_role = (a, t), role
            key = dict(assignment_id=a, turn_id=t, agent=role)
            status = turn["status"]
            if status in ("pending", "truncated", "error") and turn.get("response") is None:
                self.excluded.append(dict(key, status=status, step_id=None))
                continue
            if status != "ok" or not isinstance(turn.get("response"), dict):
                raise ValueError(f"Inconsistent decision at {a}/{t}")
            step = len(self.steps) + 1
            self.steps.append(dict(step_id=step, **key, event_ids=[]))
            self._turns[a, t] = step
            self._first.setdefault(a, step)
            self._last[a] = step
        previous_step = 0
        for e in events:
            event_id = e["event_id"]
            step = self.step_for(e["step_id"], e.get("turn_id"))
            if (not _positive(event_id) or event_id in self._events or step is None
                    or step < previous_step or self.locate(step)["agent"] != e["agent"]):
                raise ValueError(f"Unmatched or out-of-order tool event {event_id}")
            self._events[event_id] = previous_step = step
            self.locate(step)["event_ids"].append(event_id)

    @classmethod
    def from_private(cls, private_dir: Path):
        root = Path(private_dir)
        return cls(_log(root, "model_turns.json", "turns"), _log(root, "tool_events.json", "events"))

    def __len__(self):
        return len(self.steps)

    def locate(self, step_id):
        if not _positive(step_id) or step_id > len(self):
            raise ValueError(f"Unknown model decision step {step_id}")
        return self.steps[step_id - 1]

    def step_for(self, assignment_id, turn_id):
        if _positive(assignment_id) and _positive(turn_id):
            return self._turns.get((assignment_id, turn_id))
        return None

    def event_step(self, event_id):
        return self._events.get(event_id) if _positive(event_id) else None

    def first(self, assignment_id):
        return self._first.get(assignment_id)

    def last(self, assignment_id):
        return self._last.get(assignment_id)

    def document(self):
        return dict(schema_version=1, step_unit=STEP_UNIT, raw_step_unit=RAW_UNIT,
                    num_steps=len(self), steps=self.steps, excluded_turns=self.excluded)

    def record_fields(self, num_assignments: int):
        # The runner still needs complete role handoffs to restore a frozen prefix.
        return dict(step_unit=STEP_UNIT, raw_step_unit=RAW_UNIT, num_steps=len(self),
                    num_assignments=num_assignments, steps=self.steps, decision_steps_ref=INDEX_FILE)

    def save_checkpoint(self, private_dir: Path):
        """Streamable decision map. The replay handoffs live in assignments.jsonl."""
        path = Path(private_dir) / "steps.jsonl"
        with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as out:
            tmp = Path(out.name)
            try:
                for row in self.steps:
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")
                out.close()
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)

    def save(self, private_dir: Path):
        self.save_checkpoint(private_dir)
        path = Path(private_dir) / INDEX_FILE
        with NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as out:
            tmp = Path(out.name)
            try:
                json.dump(self.document(), out, ensure_ascii=False, indent=2)
                out.write("\n")
                out.close()
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)

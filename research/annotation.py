"""Validate confirmed human labels separately from benchmark references."""
from .critical import CRITERION


def _text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def check_confirmation(label: dict, criterion: str | None) -> None:
    """Require an explicit human decision, including the two causal judgments in v1."""
    if label.get("status") != "confirmed":
        raise ValueError("only human-confirmed labels can be scored")
    if label.get("criterion") != criterion or ("criterion" in label and criterion is None):
        raise ValueError("annotation criterion mismatch. Reassess historical labels before using them in new scores.")
    if not _text(label.get("annotator")) or not _text(label.get("explanation")):
        raise ValueError("confirmed labels require an annotator and explanation")
    if criterion == CRITERION:
        for key in ("counterfactual", "earliest_reason"):
            if not _text(label.get(key)):
                raise ValueError(f"confirmed labels require a non-empty {key}")
    if (not isinstance(label.get("origin"), dict)
            or not {"layer", "component", "step", "call_index"} <= label["origin"].keys()):
        raise ValueError("confirmed labels require one origin")
    if not isinstance(label.get("evidence"), list) or not label["evidence"]:
        raise ValueError("confirmed labels require at least one audit evidence file")

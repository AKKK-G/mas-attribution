"""V16 prompts for independent, two-stage step audits."""
from __future__ import annotations

import json

from epistemic_mas.decision_steps import STEP_UNIT
from .audit_protocol import STEP_JUDGE_READS, STEP_LOCAL_READS, _SIX_SECTION_DIR, _position_fields, _six_sections

_VARIANTS = _SIX_SECTION_DIR / "variants"
_STEP_STAGES = {"step_local": "local", "step_critical": "judge"}


def stepwise_prompt(stage: str, lang: str = "en", *, profile: str = "full",
                    tool_names: tuple[str, ...] | None = None, remaining_reads: int | None = None,
                    unit: str = STEP_UNIT, trace: dict | None = None, concise: bool = False) -> str:
    """Render a fresh context without disclosing stopping or aggregation policy."""
    if stage not in _STEP_STAGES or lang not in ("en", "zh"):
        raise ValueError("Unknown stepwise audit stage or language")
    shared = json.loads((_VARIANTS / f"shared.{lang}.json").read_text(encoding="utf-8"))
    if profile not in shared[stage]:
        raise ValueError("Unknown audit profile")
    overrides = {"trace_scope": shared[stage][profile]}
    if stage == "step_local":
        limit = STEP_LOCAL_READS
        overrides["position_fields"] = _position_fields(lang, "local", shared)
    else:
        limit = STEP_JUDGE_READS
        overrides["order_rule"] = shared["step_order_rule"]
    return _six_sections(_VARIANTS / f"{stage}.{lang}.md", _STEP_STAGES[stage], lang,
                         profile, tool_names, remaining_reads, unit, trace, overrides=overrides,
                         concise=concise, stage_limit=limit)

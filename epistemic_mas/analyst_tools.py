"""Per-assignment Analyst tool permissions. No prompts, client, files or grading."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .function_calls import FunctionCall
from .tool_contracts import ANALYST_PROBES


@dataclass(frozen=True)
class Observation:
    index: int
    call: FunctionCall
    args: dict
    result: dict


@dataclass(frozen=True)
class Findings:
    call_id: str
    report: str


class AnalystTools:
    """Enforce the call protocol without deciding how or what the analyst should investigate."""

    def __init__(self, schemas: list[dict], read: Callable[[str, dict], dict], query_limit: int | None = None):
        self._parameters = {s["function"]["name"]: s["function"]["parameters"] for s in schemas}
        if set(self._parameters) != ANALYST_PROBES | {"report_findings"}:
            raise ValueError("Unexpected analyst tool set.")
        if query_limit is not None and query_limit < 1:
            raise ValueError("An analyst assignment must permit at least one probe.")
        self.schemas = schemas
        self._report_only = [s for s in schemas if s["function"]["name"] == "report_findings"]
        self._read = read
        self._limit = query_limit
        self.count = 0
        self.finished = False

    @property
    def at_limit(self) -> bool:
        return self._limit is not None and self.count >= self._limit

    def available(self, *, report_only: bool = False) -> list[dict]:
        if self.finished:
            return []
        return self._report_only if report_only or self.at_limit else self.schemas

    def execute(self, call: FunctionCall, *, batch_size: int = 1, report_only: bool = False,
                recorded_result: dict | None = None) -> Observation | Findings:
        if self.finished:
            raise ValueError("This investigation is complete.")
        if call.name not in self._parameters:
            raise ValueError("Unknown analyst tool. Use one of the available tools.")
        params = self._parameters[call.name]
        args = call.arguments(params)
        if call.name == "report_findings":
            if (not self.count or batch_size != 1 or not args["report"].strip()
                    or recorded_result is not None):
                raise ValueError("Probe first, then send a non-empty report_findings in a separate turn.")
            self.finished = True
            return Findings(call.id, args["report"])
        if report_only or self.at_limit:
            raise ValueError("Profiling limit reached. Call report_findings.")
        if any(isinstance(args[k], str) and not args[k].strip() for k in params["required"]):
            raise ValueError("Required asset and column names cannot be empty.")

        # A real read may fail. Preserve that observation so the analyst can report uncertainty.
        index = self.count
        self.count += 1
        if recorded_result is not None:
            result = recorded_result
        else:
            try:
                result = self._read(call.name, args)
            except Exception as exc:
                result = {"ok": False, "error": str(exc)[:300]}
        if self.at_limit:
            result = {**result, "_notice": "Query limit reached. Summarize via report_findings."}
        return Observation(index, call, args, result)

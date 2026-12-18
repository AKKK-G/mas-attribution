"""Read frozen outputs by their observed artifact ID, within one audit bundle."""
from __future__ import annotations

from pathlib import Path

from epistemic_mas.tool_log import _artifact, audit_tool_events
from .audit_arguments import validate_arguments
from .audit_reads import ARTIFACT_DESCRIPTION, ARTIFACT_PARAMETERS, ReadError
from .materials import preview_file


def _index(root: Path) -> dict:
    log = audit_tool_events(root, include_environment=False)
    entries = {}
    for event in (log or {}).get("events", ()):
        for item in event.get("artifacts", ()):
            path = item["path"]
            if entries.setdefault(path, item) != item:
                raise ValueError("Artifact identity changed between tool events.")
    return entries


def artifact_tools(root: Path, *, has_visible_results=False) -> list[dict]:
    if not has_visible_results and not _index(root):
        return []
    return [{"type": "function", "function": {
        "name": "read_artifact",
        "description": ARTIFACT_DESCRIPTION,
        "parameters": ARTIFACT_PARAMETERS,
    }}]


def read_artifact(root: Path, arguments: dict) -> dict:
    validate_arguments(arguments, ARTIFACT_PARAMETERS)
    try:
        args = dict(arguments)
        path = args.pop("path")
        item = _index(root)[path]
        base = root.resolve(strict=True)
        if _artifact(base, path) != item:
            raise ValueError("Artifact changed.")
        result = preview_file(base / path, {"asset": path, **args}, item)
        result["path"] = result.pop("asset")
        return result
    except ReadError:
        raise
    except Exception:
        raise ValueError("Unavailable artifact, invalid request or unsupported format.") from None

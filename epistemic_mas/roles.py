"""Backward-compatible access to coordinator function schemas."""


def __getattr__(name: str):
    # Keep legacy imports working without loading today's registry during replay.
    if name == "ORCH_TOOL_SCHEMAS":
        from .tool_contracts import load_contracts, tool_schemas
        return tool_schemas(load_contracts(), "orchestrator")
    raise AttributeError(name)

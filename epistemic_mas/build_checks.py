"""Build acceptance policies shared by the tool registry, runtime and replay."""

DEFAULT_BUILD_CHECKS = "advisory"
BLOCKING_SIGNALS = {
    "advisory": frozenset({"S1"}),
    "strict": frozenset({"S1", "S2", "S5"}),
}


def recorded_build_checks(record: dict) -> str:
    """Runs predating the policy field always used strict checks."""
    mode = record.get("build_checks", "strict")
    if not isinstance(mode, str) or mode not in BLOCKING_SIGNALS:
        raise ValueError("Invalid recorded build checks.")
    return mode

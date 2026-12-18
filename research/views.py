"""Create a sanitized evidence bundle on demand, independently of collection."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from epistemic_mas.export import export_public_bundle


def export_audit(run: Path) -> Path:
    """Explicitly materialize an audit bundle. Existing evidence is never overwritten."""
    if run.is_symlink() or not run.is_dir():
        raise ValueError("Expected a saved run directory.")
    target = run / "audit"
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"Audit destination already exists: {target}")
    export_public_bundle(run / "private", target, run.name)
    return target


@contextmanager
def audit_view(run: Path, *, include_materials: bool = True):
    """Existing exports remain authoritative. Never repair a damaged export silently."""
    target = run / "audit"
    if run.is_symlink() or not run.is_dir() or target.is_symlink():
        raise ValueError("Expected a regular run and audit directory.")
    if target.exists():
        if not target.is_dir():
            raise ValueError("The audit path must be a directory.")
        yield target
        return
    with TemporaryDirectory(prefix="acl-evidence-") as temp:
        view = Path(temp) / "audit"
        export_public_bundle(run / "private", view, run.name, include_materials=include_materials)
        yield view

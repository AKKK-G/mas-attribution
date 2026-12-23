"""Restore duplicate MAS workspace files after extracting the public archive."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys

DATASET = "mas-319-v3"
PUBLIC = Path("outputs/datasets") / DATASET / "public"
WORKSPACE = "workspace_versions"


@contextmanager
def _directory(parent, *parts):
    """Walk from a trusted descriptor without following intermediate symlinks."""
    fd = None
    try:
        for part in parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            if fd is not None:
                os.close(fd)
            fd = parent = child
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def _read(folder, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        raise ValueError(f"Expected a regular, independent file: {name}")
    return os.fdopen(fd, "rb")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate manifest key")
    return result


def _workspaces(manifest):
    ids, traces = manifest.get("trace_ids"), manifest.get("traces")
    if (manifest.get("schema") != "mas_trajectories_v1" or manifest.get("dataset") not in (DATASET, "mas-326-v2")
            or not isinstance(ids, list) or not ids or not isinstance(traces, dict)
            or not all(isinstance(t, str) and re.fullmatch("[a-f0-9]{16}", t) for t in ids)
            or len(ids) != len(set(ids)) or set(ids) != set(traces)):
        raise ValueError("Invalid MAS public manifest")
    for tid in ids:
        record = traces[tid]
        files = record.get("files") if isinstance(record, dict) else None
        if not isinstance(files, dict):
            raise ValueError(f"Invalid file list for {tid}")
        for key, digest in files.items():
            if not key.startswith(WORKSPACE + "/"):
                continue
            if (not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)
                    or key != f"{WORKSPACE}/{digest}"):
                raise ValueError(f"Invalid workspace entry for {tid}")
            yield tid, digest


def _copy(public, owner, tid, digest):
    with _directory(public, "runs", owner, "audit", WORKSPACE) as src, \
            _directory(public, "runs", tid, "audit") as audit:
        try:
            os.mkdir(WORKSPACE, dir_fd=audit)
        except FileExistsError:
            pass
        with _directory(audit, WORKSPACE) as dest, _read(src, digest) as source:
            # Publish a freshly copied inode only after verification. link() refuses
            # to replace a file that appeared after the preflight check.
            tmp = ".restore-" + secrets.token_hex(16)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dest)
            try:
                checksum = hashlib.sha256()
                with os.fdopen(fd, "wb") as output:
                    while chunk := source.read(1024 * 1024):
                        checksum.update(chunk)
                        output.write(chunk)
                if checksum.hexdigest() != digest:
                    raise ValueError(f"Workspace changed during copy: {owner}/{digest}")
                os.link(tmp, digest, src_dir_fd=dest, dst_dir_fd=dest, follow_symlinks=False)
            finally:
                os.unlink(tmp, dir_fd=dest)


def restore(public=PUBLIC):
    """Verify existing files and return the number of newly restored copies."""
    with _directory(None, *Path(public).parts) as root:
        with _read(root, "manifest.json") as stream:
            manifest = json.load(stream, object_pairs_hook=_unique)
        if not isinstance(manifest, dict):
            raise ValueError("Expected a public manifest object")
        owners, missing = {}, []
        for tid, digest in _workspaces(manifest):
            owner = owners.setdefault(digest, tid)
            with _directory(root, "runs", tid, "audit") as audit:
                try:
                    with _directory(audit, WORKSPACE) as folder, _read(folder, digest) as stream:
                        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                            raise ValueError(f"Workspace SHA-256 mismatch: {tid}/{digest}")
                except FileNotFoundError:
                    if owner == tid:
                        raise ValueError(f"Missing original workspace: {tid}/{digest}") from None
                    missing.append((owner, tid, digest))
        for entry in missing:
            _copy(root, *entry)
        return len(missing)


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=(DATASET, "mas-326-v2"), default=DATASET)
    args = parser.parse_args()
    try:
        count = restore(Path("outputs/datasets") / args.dataset / "public")
    except (ValueError, OSError) as exc:
        print(f"Cannot restore workspaces: {exc}", file=sys.stderr)
        return 1
    print(f"Verified {args.dataset} workspace files and restored {count} independent copies.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

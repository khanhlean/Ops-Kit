"""Runtime side of managed files: compare and write the bytes rendered at build time.
Never deletes, never restarts: changed groups come back as commands for the operator."""

import errno
import json
import os
import pwd
import stat
import sys
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

from .release import atomic

MAX_BYTES = 16 * 1024 * 1024


def bundle(source=None):
    with zipfile.ZipFile(source or sys.argv[0]) as z:
        names = set(z.namelist())
        if "files.json" not in names:
            return {"files": {}, "dirs": {}, "secrets": [], "commands": {}, "users": []}, {}
        meta = json.loads(z.read("files.json"))
        return meta, {p: z.read("files" + p) for p in meta["files"]}


def expand(meta, blobs, root=Path("/"), passwd=None):
    """Resolve `~/...` files per user on this host. Never creates a directory in a home: a file is written
    only where its parent already exists, because a root-owned ~/.gemini would break that user's tool."""
    template = [p for p in meta["files"] if p.startswith("~/")]
    if not template:
        return meta, blobs
    accounts = list(pwd.getpwall() if passwd is None else passwd)
    login = [
        a for a in accounts if a.pw_uid >= 1000 and not a.pw_shell.endswith(("nologin", "false"))
    ]
    wanted = {a.pw_name: a for a in accounts}
    users = meta.get("users", [])
    chosen = login if users == ["*"] else [wanted[u] for u in users if u in wanted]
    out = {**meta, "files": {k: v for k, v in meta["files"].items() if k not in template}}
    out["issues"] = [f"user-missing:{u}" for u in users if u != "*" and u not in wanted]
    out_blobs = {k: v for k, v in blobs.items() if k not in template}
    for a in chosen:
        for p in template:
            dest = a.pw_dir.rstrip("/") + p[1:]
            if (root / dest.lstrip("/")).parent.is_dir():
                out["files"][dest] = {**meta["files"][p], "home": a.pw_dir.rstrip("/")}
                out_blobs[dest] = blobs[p]
            elif users != ["*"]:
                out["issues"].append("user-dir-missing:" + dest)
    return out, out_blobs


@contextmanager
def located(root, p, f):
    """Path of a managed file. In a home, its owner could swap any part for a symlink and aim root at another
    file: each directory is opened without following links and the path is pinned to that descriptor."""
    if "home" not in f:
        yield root / p.lstrip("/")
        return
    flags = os.O_RDONLY | os.O_DIRECTORY
    fd = os.open(root / f["home"].lstrip("/"), flags)
    try:
        for part in Path(p).relative_to(f["home"]).parts[:-1]:
            step = os.open(part, flags | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = step
        yield Path(f"/proc/self/fd/{fd}", Path(p).name)
    finally:
        os.close(fd)


def content(live, f):
    """(bytes, mode) of a regular file. O_NONBLOCK: a FIFO must not hang the health check."""
    flags = os.O_RDONLY | os.O_NONBLOCK | (os.O_NOFOLLOW if "home" in f else 0)
    with os.fdopen(os.open(live, flags), "rb") as source:
        st = os.fstat(source.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES:
            raise OSError(errno.ELOOP, "not a regular file of sane size", str(live))
        return source.read(MAX_BYTES), stat.S_IMODE(st.st_mode)


def diff(meta, blobs, root=Path("/")):
    changed = {}
    for p, f in meta["files"].items():
        try:
            with located(root, p, f) as live:
                body, mode = content(live, f)
        except FileNotFoundError:
            changed[p] = "missing"
        except OSError as e:
            if e.errno not in (errno.ELOOP, errno.ENOTDIR):
                raise
            changed[p] = "unsafe"
        else:
            if body != blobs[p]:
                changed[p] = "content"
            elif mode != f["mode"]:
                changed[p] = "mode"
    return changed


def secret_issues(meta, root=Path("/")):
    issues = list(meta.get("issues", []))
    for p in meta["secrets"]:
        live = root / p.lstrip("/")
        if not live.is_file():
            issues.append("secret-missing:" + p)
        elif stat.S_IMODE(live.stat().st_mode) & 0o077:
            issues.append("secret-mode:" + p)
    return issues


def commands(meta, changed):
    """Full `up` first when the stack definition changed; per-service recreate covers mounted files."""
    groups = {meta["files"][p]["restart"] for p in changed}
    return [
        meta["commands"][g]
        for g in sorted(groups, key=lambda g: (g != "monitoring", g))
        if g in meta["commands"]
    ]


def drift_issues(source=None, root=Path("/"), passwd=None):
    """Issues for the periodic health check: file:<path> per managed file that differs from this build,
    plus secret/user issues. Empty when not running from a built pyz (dev checkout has no bundle)."""
    source = source or sys.argv[0]
    if not zipfile.is_zipfile(source):
        return []
    meta, blobs = expand(*bundle(source), root=root, passwd=passwd)
    return ["file:" + p for p in diff(meta, blobs, root)] + secret_issues(meta, root)


def apply(meta, blobs, root, backups):
    if root == Path("/") and os.geteuid() != 0:
        raise ValueError("files apply requires root")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for d, spec in meta["dirs"].items():
        live = root / d.lstrip("/")
        if not live.exists():
            live.mkdir(parents=True, mode=spec["mode"])
            if root == Path("/"):
                os.chown(live, spec["uid"], spec["uid"])
    found = diff(meta, blobs, root)
    changed = {p: why for p, why in found.items() if why != "unsafe"}
    for d in (backups.parent, backups):  # copies may hold what only root could read
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
    for p, why in changed.items():
        f = meta["files"][p]
        if "home" not in f:
            (root / p.lstrip("/")).parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        with located(root, p, f) as live:
            if why != "missing":
                keep = backups / stamp / p.lstrip("/")
                keep.parent.mkdir(parents=True, exist_ok=True)
                atomic(keep, content(live, f)[0])
            atomic(live, blobs[p], f["mode"])
    return {
        "changed": changed,
        "backup": str(backups / stamp) if any(v != "missing" for v in changed.values()) else None,
        "run": commands(meta, changed),
        "issues": ["unsafe:" + p for p in found if p not in changed] + secret_issues(meta, root),
    }

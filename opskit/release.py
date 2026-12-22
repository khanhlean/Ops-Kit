"""Content-addressed releases. Trust the externally reviewed digest, not an adjacent file."""

import hashlib
import json
import os
import re
import socket
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path

from .locks import lock


def atomic(path, data, mode=0o600):
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fchmod(fd, mode)
            os.fsync(fd)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify(path, expected):
    raw = path.read_bytes()
    if digest(raw) != expected:
        raise ValueError("release digest mismatch")
    with zipfile.ZipFile(BytesIO(raw)) as archive:
        config = json.loads(archive.read("host.json"))
    if config["hostname"] != socket.gethostname():
        raise ValueError("wrong target host")
    return raw, config


def current(root):
    link = root / root.name  # /usr/local/lib/<ns>/<ns>
    if not link.is_symlink():
        raise ValueError("no managed release")
    target = os.readlink(link)
    if not re.fullmatch("releases/[0-9a-f]{64}", target):
        raise ValueError("invalid release link")
    return Path(target).name


def activate(root, source=None, expected=None):
    root.mkdir(mode=0o755, parents=True, exist_ok=True)
    if root.resolve() != root or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022:
        raise ValueError("untrusted release directory")
    releases = root / "releases"
    releases.mkdir(mode=0o755, exist_ok=True)
    if (
        releases.is_symlink()
        or releases.stat().st_uid != os.getuid()
        or releases.stat().st_mode & 0o022
    ):
        raise ValueError("untrusted releases")
    with lock(root / "switch.lock"):
        link = root / root.name
        old = current(root) if link.is_symlink() else None
        if link.exists() and old is None:
            raise ValueError("unmanaged executable")
        if source is None:
            expected = (root / "previous").read_text().strip()
            if not re.fullmatch("[0-9a-f]{64}", expected):
                raise ValueError("invalid previous release")
            source = releases / expected
        raw, c = verify(source, expected)
        dest = releases / expected
        if old == expected:
            verify(dest, expected)
            return {"changed": False, "release": expected}
        atomic(dest, raw, 0o755)
        if old:
            atomic(root / "previous", old.encode())
        tmp = root / ".next"
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(dest.relative_to(root))
        os.replace(tmp, link)
        return {"changed": True, "release": expected, "previous": old, "host": c["host"]}


def drift(root):
    key = current(root)
    verify(root / root.name, key)
    return key

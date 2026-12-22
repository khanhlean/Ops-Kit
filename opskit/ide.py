"""Standalone isolated worker, invoked under the home owner's numeric UID."""

import json
import os
import re
import shutil
import signal
import stat
import sys
import time
from pathlib import Path


def processes():
    uptime = float(Path("/proc/uptime").read_text().split()[0])
    ticks = os.sysconf("SC_CLK_TCK")
    for d in Path("/proc").glob("[0-9]*"):
        try:
            if d.stat().st_uid != os.getuid() or int(d.name) == os.getpid():
                continue
            start = (
                int((d / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()[19]) / ticks
            )
            args = (d / "cmdline").read_bytes().decode(errors="replace").split("\0")
            yield int(d.name), uptime - start, args
        except (FileNotFoundError, ProcessLookupError):
            continue


def stale(ext, installed):
    groups = {}
    for p in ext:
        match = re.fullmatch(r"(.+?)-(\d+\.\d+\.\d+)(.*)", p.name)
        if match and p.is_dir() and p.resolve() == p:
            groups.setdefault(match[1], []).append((tuple(map(int, match[2].split("."))), p))
    for group in groups.values():
        newest = max(v for v, _ in group)
        for version, p in group:
            if version < newest and p.name not in installed:
                yield p


def using(path):
    return [
        (pid, age)
        for pid, age, args in processes()
        if any(a == str(path) or a.startswith(str(path) + "/") for a in args)
    ]


def connected(pid, proc=Path("/proc")):
    """True when a TCP client is attached, or when that cannot be determined."""
    try:
        links = [os.readlink(fd) for fd in (proc / str(pid) / "fd").iterdir()]
        rows = [
            line.split()
            for name in ("tcp", "tcp6")
            for line in (proc / "net" / name).read_text().splitlines()[1:]
        ]
    except OSError:
        return True
    return any(row[3] == "01" and f"socket:[{row[9]}]" in links for row in rows)


def children(pid):
    out = []
    for d in Path("/proc").glob("[0-9]*"):
        try:
            if int((d / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()[1]) == pid:
                out.append(int(d.name))
        except (FileNotFoundError, ProcessLookupError):
            continue
    return out


def idle_hosts(root, age):
    """VS Code leaves one `agent host` behind per update and it pins that build forever.
    Age proves nothing: a host 80 days old can still run today's session as its child."""
    return [
        pid
        for pid, seconds, args in processes()
        if seconds >= age
        and args[0].startswith(f"{root}/code-")
        and re.fullmatch(r"code-[a-f0-9]{40}", Path(args[0]).name)
        and [a for a in args if a][-2:] == ["agent", "host"]
        and not children(pid)
        and not connected(pid)
    ]


def clean(home, apply, age, host_age):
    if home.resolve() != home or home.stat().st_uid != os.getuid():
        raise ValueError("invalid home")
    if os.getuid() == 0 and home != Path("/root"):
        raise ValueError("root cleans only its own home")
    root = home / ".vscode-server"
    ext = root / "extensions"
    remove = []
    terminate = []
    if ext.is_dir():
        file = ext / "extensions.json"
        if file.resolve() != file:
            raise ValueError("manifest symlink")
        with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise ValueError("invalid manifest")
            entries = json.loads(source.read(8 * 1024 * 1024))
            if not isinstance(entries, list):
                raise ValueError("invalid manifest")
            installed = {e["relativeLocation"] for e in entries}
        for p in stale(ext.iterdir(), installed):
            live = using(p)
            terminate.extend((p, pid) for pid, seconds in live if seconds >= age)
            if not live:
                remove.append(p)
    for pattern in ["bin/*", "cli/servers/Stable-*", "code-*", "../.antigravity-ide-server/bin/*"]:
        builds = [
            p
            for p in Path(os.path.normpath(root / pattern)).parent.glob(Path(pattern).name)
            if re.fullmatch(r"(?:Stable-|code-|[0-9.]+-)?[a-f0-9]{40}", p.name) and p.resolve() == p
        ]
        for p in sorted(builds, key=lambda x: x.stat().st_mtime)[:-1]:
            if not any(p.name[-40:] in arg for _, _, args in processes() for arg in args):
                remove.append(p)
    remove.extend(
        p
        for p in (root / "data/CachedExtensionVSIXs").glob("*")
        if p.resolve() == p and time.time() - p.stat().st_mtime > 86400
    )
    hosts = idle_hosts(root, host_age)
    if len(terminate) + len(hosts) > 20 or len(remove) > 200:
        raise ValueError("IDE limit exceeded")
    if apply:
        for p, pid in terminate:
            try:
                fd = os.pidfd_open(pid)
                try:
                    if any(pid == i and t >= age for i, t in using(p)):
                        signal.pidfd_send_signal(fd, signal.SIGTERM)
                finally:
                    os.close(fd)
            except ProcessLookupError:
                continue
        for pid in hosts:
            try:
                fd = os.pidfd_open(pid)
                try:
                    if pid in idle_hosts(root, host_age):
                        signal.pidfd_send_signal(fd, signal.SIGTERM)
                finally:
                    os.close(fd)
            except ProcessLookupError:
                continue
        # The builds they pinned become removable on the next run.
        for p in remove:
            if p.resolve() != p or using(p):
                continue
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
    return {
        "remove_candidates": len(remove),
        "term_candidates": len(terminate),
        "idle_hosts": len(hosts),
    }


if __name__ == "__main__":
    print(
        json.dumps(
            clean(
                Path(sys.argv[2]),
                sys.argv[1] == "1",
                int(sys.argv[3]) * 3600,
                int(sys.argv[4]) * 86400,
            )
        )
    )

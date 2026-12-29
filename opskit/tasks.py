"""Only built-in jobs can issue commands. No user-supplied shell snippets."""

import json
import os
import pkgutil
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from fnmatch import fnmatchcase
from pathlib import Path

from . import docker
from .engine import pressure, run

PACKAGE_CACHE = (["apt-get", "clean"], ["dnf", "clean", "packages"])


def worker(user, source, apply, *args, allow_root=False):
    if not user.pw_uid and not allow_root:
        raise ValueError("refuse root worker")
    options = {}
    if os.geteuid() == 0:
        options = dict(user=user.pw_uid, group=user.pw_gid, extra_groups=[])
    elif os.getuid() != user.pw_uid:
        raise ValueError("worker uid mismatch")
    p = subprocess.run(
        [sys.executable, "-I", "-S", "-", str(int(apply)), *map(str, args)],
        input=source,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd="/",
        timeout=90,
        env={"PATH": "/usr/bin:/bin", "HOME": user.pw_dir},
        **options,
    )
    if p.returncode:
        raise RuntimeError(f"worker uid {user.pw_uid} failed")
    return json.loads(p.stdout)


def ide(j, apply):
    source = pkgutil.get_data("opskit", "ide.py")
    reports = {}
    for u in pwd.getpwall():
        home = Path(u.pw_dir)
        root = u.pw_uid == 0 and home == Path("/root")
        if not root and (not u.pw_uid or home.parent != Path("/home")) or home.is_symlink():
            continue
        if os.geteuid() not in (0, u.pw_uid):
            continue
        if not home.is_dir() or home.stat().st_uid != u.pw_uid:
            continue
        try:
            reports[u.pw_uid] = worker(
                u, source, apply, home, j["age_hours"], j["host_days"], allow_root=root
            )
        except (RuntimeError, subprocess.TimeoutExpired):
            reports[u.pw_uid] = {"error": True}
    return {"users": reports, "issues": [uid for uid, r in reports.items() if r.get("error")]}


def pdf(j, apply):
    uid = pwd.getpwnam(j["user"]).pw_uid
    if not uid:
        raise ValueError("refuse UID 0")
    actions = []
    for p in Path("/proc").glob("[0-9]*"):
        try:
            if p.stat().st_uid != uid or (p / "comm").read_text().strip() != "wkhtmltopdf":
                continue
            fd = os.pidfd_open(int(p.name))
            try:
                age, owner, cmd = run("ps", "-p", p.name, "-o", "etimes=,uid=,comm=").split()
                if int(owner) != uid or cmd != "wkhtmltopdf" or int(age) <= j["term_seconds"]:
                    continue
                sig = signal.SIGKILL if int(age) > j["kill_seconds"] else signal.SIGTERM
                actions.append([p.name, sig.name])
                if apply:
                    signal.pidfd_send_signal(fd, sig)
            finally:
                os.close(fd)
        except (FileNotFoundError, ProcessLookupError):
            continue
    return {"signals": actions}


def tmp(j, apply):
    root = Path(j["directory"])
    if root.resolve() != root or root.stat().st_uid != 0:
        raise ValueError("untrusted tmp root")
    selected = []
    for p in root.iterdir():
        if (
            not re.fullmatch(re.escape(j["prefix"]) + r"\.[a-zA-Z0-9]{6}", p.name)
            or p.is_symlink()
            or not p.is_dir()
        ):
            continue
        st = p.lstat()
        if (
            st.st_uid
            and st.st_mtime < time.time() - 86400 * j["days"]
            and st.st_dev == root.stat().st_dev
        ):
            selected.append((p, st))
    if len(selected) > j["limit"]:
        raise ValueError("tmp limit exceeded")
    if apply:
        for path, st in selected:
            if path.lstat() != st:
                raise ValueError("tmp entry changed")
            run(
                "rm",
                "-rf",
                "--one-file-system",
                "--",
                str(path),
                user=pwd.getpwuid(st.st_uid).pw_name,
            )
    return {"directories": [p.name for p, _ in selected]}


def scan(entry, device):
    """Newest change and disk use of a file or tree. Links are not followed."""
    st = entry.lstat()
    newest, size = st.st_mtime, st.st_blocks * 512
    if stat.S_ISDIR(st.st_mode):
        if st.st_dev != device:
            raise OSError("mount point")
        for child in entry.iterdir():
            child_newest, child_size = scan(child, device)
            newest, size = max(newest, child_newest), size + child_size
    return newest, size


def retention(j, apply):
    report, issues, left = {}, [], j["limit"]
    for item in j["paths"]:
        root = Path(item["path"])
        try:
            if root.resolve() != root or not root.is_dir():
                raise OSError("not a real folder")
            info = root.stat()
            found, skipped = [], []
            for p in root.iterdir():
                if p.is_symlink() or not fnmatchcase(p.name, item.get("match", "*")):
                    continue
                try:
                    found.append((*scan(p, info.st_dev), p))
                except OSError:
                    skipped.append(p.name)  # unreadable or a mount: never delete it
        except OSError:
            issues.append(f"unreadable: {root}")
            continue
        found.sort(reverse=True)
        cutoff = time.time() - 86400 * item["days"]
        old = [f for f in reversed(found[item.get("keep", 0) :]) if f[0] < cutoff]
        selected, left = old[:left], max(0, left - len(old))
        done = []
        for newest, size, p in selected:
            if apply:
                try:
                    if scan(p, info.st_dev)[0] != newest:
                        continue  # changed since the scan
                    # Never as root inside a user folder: delete as the folder owner.
                    owner = pwd.getpwuid(info.st_uid).pw_name if info.st_uid else None
                    command = ["rm", "-rf", "--one-file-system", "--", str(p)]
                    run(*command, user=owner, timeout=600)
                except (KeyError, OSError, RuntimeError, subprocess.TimeoutExpired):
                    issues.append(f"not deleted: {p}")
                    continue
            done.append((p.name, size))
        report[str(root)] = {
            "delete": [n for n, _ in done],
            "mb": round(sum(s for _, s in done) / 2**20, 1),
            "waiting": len(old) - len(selected),
            "skipped": skipped,
        }
    return {"paths": report, "issues": issues}


def runner(j, apply):
    user = j["user"]
    uid = pwd.getpwnam(user).pw_uid
    if not uid:
        raise ValueError("refuse root runner")
    actions = []
    for repo in j["repositories"]:
        if any(
            line.split() == [str(uid), "Runner.Worker"]
            for line in run("ps", "-eo", "uid=,comm=").splitlines()
        ):
            return {"skip": "busy"}
        objects = Path(repo) / ".git/objects"
        if not objects.is_dir():
            continue
        size = int(run("du", "-sm", str(objects), user=user).split()[0])
        if size < j["min_mb"]:
            continue
        if shutil.disk_usage(repo).free // 2**20 <= size + 1024:
            raise ValueError("insufficient repack space")
        actions.append(repo)
        if apply:
            run("git", "-C", repo, "-c", "pack.threads=2", "gc", user=user, timeout=600)
    return {"repack": actions}


def perform(c, job, apply, protect):
    j = c["jobs"][job]
    if job == "docker":
        return docker.cleanup(j, run, apply, pressure(c)["disk"], protect)
    if job == "system":
        commands = [["journalctl", f"--vacuum-size={j['journal_mb']}M"]]
        commands += [cmd for cmd in PACKAGE_CACHE if shutil.which(cmd[0])]
        if apply:
            for cmd in commands:
                run(*cmd, timeout=120)
        return {"commands": commands}
    jobs = {"ide": ide, "pdf": pdf, "retention": retention, "runner": runner, "tmp": tmp}
    return jobs[job](j, apply)

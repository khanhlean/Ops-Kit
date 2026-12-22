import json
import os
import shutil
import socket
import sqlite3
import subprocess
import time
from http.client import HTTPException
from pathlib import Path

from .locks import lock
from .monitoring import probes, publish


def run(*args, timeout=30, user=None):
    env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C"}
    opts = {}
    if user:
        import pwd

        u = pwd.getpwnam(user)
        if not u.pw_uid:
            raise ValueError("root worker refused")
        opts = dict(user=u.pw_uid, group=u.pw_gid, extra_groups=[])
        env["HOME"] = u.pw_dir
    p = subprocess.run(
        args,
        cwd="/",
        env=env,
        timeout=timeout,
        capture_output=True,
        text=True,
        **opts,
    )
    if p.returncode:
        raise RuntimeError(f"{args[0]} exit={p.returncode}")
    return p.stdout.strip()


def pressure(c):
    s = os.statvfs(c["mount"])
    used = s.f_blocks - s.f_bfree
    return {
        "disk": round(100 * used / max(1, used + s.f_bavail), 1),
        "inode": round(100 * (s.f_files - s.f_ffree) / max(1, s.f_files), 1),
    }


def conflicts(c):
    found = set()
    for file in c["legacy_cron"]:
        p = Path(file)
        if not p.exists():
            continue
        for line in p.read_text().splitlines():
            line = line.partition("#")[0].strip()
            if not line:
                continue
            for m in c["legacy_markers"]:
                if m["match"] in line:
                    found.update(m["jobs"])
    return sorted(found)


def guard(c, job, hostname, blocked):
    if hostname != c["hostname"]:
        raise ValueError("host mismatch")
    if not c["jobs"][job]["enabled"]:
        raise ValueError("job disabled")
    if job != "health" and c["mode"] != "manage":
        raise ValueError("observe only")
    if job in blocked:
        raise ValueError(f"legacy schedule: {job}")


def status(c, doctor=False):
    m = pressure(c)
    issues = [k for k in m if m[k] >= c[k + "_warn"]]
    if c["hostname"] != socket.gethostname():
        issues.append("host mismatch")
    for unit in c["services"]:
        try:
            run("systemctl", "is-active", "--quiet", unit)
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            issues.append(unit)
    mem = {
        k.rstrip(":"): int(size)
        for k, size, *_ in map(str.split, Path("/proc/meminfo").read_text().splitlines())
    }
    m["memory_available"] = round(mem["MemAvailable"] * 100 / mem["MemTotal"], 1)
    if m["memory_available"] < c["memory_min"]:
        issues.append("memory")
    for port in c["postgres_ports"]:
        try:
            # As postgres: root over the socket fails peer auth and logs a FATAL line every run.
            run("pg_isready", "-q", "-t", "3", "-p", str(port), "-d", "postgres", user="postgres")
        except (KeyError, OSError, RuntimeError, subprocess.TimeoutExpired):
            issues.append(f"postgres:{port}")
        if c["postgres_stats"]:
            try:
                sql = """SELECT count(*) FILTER (WHERE state='active' AND now()-query_start>interval '5 minutes'),
                    count(*) FILTER (WHERE now()-xact_start>interval '15 minutes'),
                    count(*)*100/current_setting('max_connections')::int FROM pg_stat_activity"""
                active, tx, used = map(
                    int,
                    run(
                        "psql",
                        "-XAtq",
                        "-p",
                        str(port),
                        "-d",
                        "postgres",
                        "-c",
                        sql,
                        user="postgres",
                    ).split("|"),
                )
                if active or tx or used >= 85:
                    issues.append(f"pressure:{port}")
            except (KeyError, ValueError, OSError, RuntimeError, subprocess.TimeoutExpired):
                issues.append(f"stats:{port}")
    if c["check_certbot"]:
        try:
            if (
                run("systemctl", "show", c["certbot_unit"], "-p", "ActiveState", "--value")
                == "failed"
            ):
                issues.append("certbot")
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            issues.append("certbot")
    m["probes"] = probes(c["monitoring"], c["host"])
    issues.extend(k for k, v in m["probes"].items() if not v)
    if c["http_port"]:
        try:
            code = run(
                "curl",
                "-fsS",
                "--max-time",
                "10",
                "-o",
                "/dev/null",
                "-w",
                "%{http_code}",
                f"http://127.0.0.1:{c['http_port']}{c['http_path']}",
            )
            if code != "200":
                issues.append("http")
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            issues.append("http")
    if c["cert_directory"]:
        certs = list(Path(c["cert_directory"]).glob("*/cert.pem"))
        if not certs:
            issues.append("certificates missing or unreadable")
        for cert in certs:
            try:
                run(
                    "openssl",
                    "x509",
                    "-in",
                    str(cert),
                    "-noout",
                    "-checkend",
                    str(c["cert_days"] * 86400),
                )
            except (OSError, RuntimeError, subprocess.TimeoutExpired):
                issues.append("certificate:" + cert.parent.name)
    if c["backup_directory"]:
        threshold = time.time() - c["backup_hours"] * 3600
        try:
            if not any(
                f.is_file()
                and not f.is_symlink()
                and f.stat().st_size
                and f.stat().st_mtime > threshold
                for f in Path(c["backup_directory"]).glob(c["backup_glob"])
            ):
                issues.append("stale backup")
        except OSError:
            issues.append("backup unavailable")
    if doctor:
        for job, tools in {
            "system": ["journalctl"],
            "runner": ["git", "ps", "du"],
            "docker": ["docker"],
            "pdf": ["ps"],
        }.items():
            if c["jobs"][job]["enabled"]:
                issues.extend(t for t in tools if not shutil.which(t))
        issues.extend(
            "legacy:" + j for j in conflicts(c) if j in c["jobs"] and c["jobs"][j]["enabled"]
        )
        d = c["jobs"]["docker"]
        if d["enabled"]:
            for k in ("lock", "env_file"):
                if not os.access(d[k], os.R_OK):
                    issues.append(k)
    from .files import drift_issues

    issues.extend(
        drift_issues()
    )  # health timer and doctor both see a hook or config file that was edited or removed
    return dict(host=c["host"], mode=c["mode"], issues=issues, **m)


class History:
    def __init__(self, state):
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(state / "history.sqlite", timeout=5)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, host TEXT, job TEXT, started INTEGER, duration REAL, status TEXT, result TEXT)"
        )

    def rows(self, host):
        self.db.row_factory = sqlite3.Row
        return [
            dict(r)
            for r in self.db.execute(
                "SELECT * FROM runs WHERE host=? ORDER BY id DESC LIMIT 30", (host,)
            )
        ]

    def record(self, host, job, start, ok, result):
        with self.db:
            self.db.execute(
                "INSERT INTO runs VALUES(NULL,?,?,?,?,?,?)",
                (
                    host,
                    job,
                    int(start),
                    round(time.time() - start, 3),
                    "ok" if ok else "error",
                    json.dumps(result)[:4000],
                ),
            )
            self.db.execute("DELETE FROM runs WHERE id <= (SELECT max(id) FROM runs)-5000")


def execute(c, job, state, apply, protect=()):
    from .tasks import perform

    if c["hostname"] != socket.gethostname():
        raise ValueError("host mismatch")
    if not c["jobs"][job]["enabled"]:
        raise ValueError("job disabled")
    if not apply:
        if job == "health":
            return status(c)
        return perform(c, job, False, protect)
    guard(c, job, socket.gethostname(), conflicts(c))
    history = History(state)
    start = time.time()
    try:
        with lock(state / f"{job}.lock"):
            result = status(c) if job == "health" else perform(c, job, True, protect)
            if job == "health":
                try:
                    publish(c["monitoring"], result, c["namespace"])
                except (OSError, HTTPException):  # monitoring down: keep the result in the history
                    result["issues"].append("publish")
    except Exception as exc:
        history.record(c["host"], job, start, False, {"error": type(exc).__name__})
        raise
    history.record(c["host"], job, start, not result.get("issues"), result)
    return result

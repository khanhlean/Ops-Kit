import argparse
import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import contextmanager
from pathlib import Path

from .engine import History, execute, status
from .locks import lock
from .release import activate, drift
from .units import unit_drift, units


def parser():
    p = argparse.ArgumentParser(prog="opskit")
    p.add_argument("--host", help="<site>/<host> YAML, development only")
    p.add_argument("--config-dir", type=Path, help="folder with your sites, default config/sites")
    p.add_argument("--state", type=Path, help="default /var/lib/<namespace>")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in [
        "plan",
        "doctor",
        "status",
        "history",
        "rollback",
        "drift",
        "metrics",
        "dashboard",
    ]:
        sub.add_parser(name)
    for name in ["cleanup", "maintenance"]:
        a = sub.add_parser(name)
        a.add_argument("job", nargs="?", default="all")
        mode = a.add_mutually_exclusive_group()
        mode.add_argument("--apply", action="store_true")
        mode.add_argument("--dry-run", action="store_true")
        a.add_argument("--protect", action="append", default=[])
    sub.add_parser("render").add_argument("directory", type=Path)
    a = sub.add_parser("files", help="managed config files: diff (default) or apply")
    a.add_argument("action", nargs="?", choices=["diff", "apply"], default="diff")
    a = sub.add_parser("upgrade")
    a.add_argument("artifact", type=Path)
    a.add_argument("--sha256", required=True)
    return p


def configuration(args):
    if zipfile.is_zipfile(sys.argv[0]):
        if args.host or args.config_dir:
            raise ValueError("artifact is bound to one host")
        with zipfile.ZipFile(sys.argv[0]) as z:
            return json.loads(z.read("host.json"))
    from .config import load

    if not args.host:
        raise ValueError("choose --host")
    return load(site_folder(args), args.host.partition("/")[2])


def site_folder(args):
    from .config import name

    sites = args.config_dir or Path(__file__).resolve().parents[1] / "config/sites"
    return sites / name(args.host.partition("/")[0])


def dev_bundle(args, c):
    from .components import manifest

    meta, blobs = manifest(c, site_folder(args) / "templates")
    return json.loads(meta), blobs


@contextmanager
def active_release(root):
    """Writes run only from the installed release (digest and hostname checked), never during a switch."""
    with lock(root / "switch.lock", create=False, shared=True):
        if Path(sys.argv[0]).resolve() != root / "releases" / drift(root):
            raise ValueError(
                "inactive release: install this artifact first, then run the installed command"
            )
        yield


def dispatch(a, c, root):
    if a.cmd == "plan":
        return c
    if a.cmd == "render":
        return units(c, a.directory)
    if a.cmd == "files":
        from . import files

        meta, blobs = files.expand(
            *(files.bundle() if zipfile.is_zipfile(sys.argv[0]) else dev_bundle(a, c))
        )
        if a.action == "apply":
            if os.geteuid() != 0:
                raise ValueError("files apply requires root")
            with active_release(root):
                backups = Path("/var/lib", c["namespace"], "backups")
                return files.apply(meta, blobs, Path("/"), backups)
        changed = files.diff(meta, blobs)
        return {
            "changed": changed,
            "would_run": files.commands(meta, changed),
            "issues": files.secret_issues(meta),
        }
    if a.cmd == "drift":
        return {"release": drift(root), "issues": unit_drift(c)}
    if a.cmd == "upgrade":
        return activate(root, a.artifact, a.sha256)
    if a.cmd == "rollback":
        return activate(root)
    if a.cmd == "dashboard":
        from .report import dashboard

        rows = History(a.state).rows(c["host"]) if (a.state / "history.sqlite").exists() else []
        return dashboard(status(c), rows, c["org"])
    if a.cmd == "history":
        if not (a.state / "history.sqlite").exists():
            return []
        return History(a.state).rows(c["host"])
    if a.cmd in ("status", "doctor", "metrics"):
        report = status(c, a.cmd == "doctor")
        if a.cmd == "doctor" and (root / root.name).is_symlink():
            report["release"] = drift(root)
            report["issues"].extend("unit:" + name for name in unit_drift(c))
            from .engine import run
            from .units import render

            for unit in render(c):
                if unit.endswith(".timer"):
                    try:
                        run("systemctl", "is-active", "--quiet", unit)
                    except (OSError, RuntimeError, subprocess.TimeoutExpired):
                        report["issues"].append("inactive:" + unit)
        if a.cmd == "metrics":
            from .monitoring import metrics

            return metrics(report, c["namespace"])
        return report
    if a.apply:
        if os.geteuid() != 0:
            raise ValueError("apply requires installed root release")
        if a.state != Path("/var/lib", c["namespace"]):
            raise ValueError("state override only permitted for reads")
        if a.job == "all":
            raise ValueError("apply requires a single job")
    if a.protect and a.job != "docker":
        raise ValueError("protect is for docker")
    if a.job != "all":
        if a.job not in c["jobs"]:
            raise ValueError("unknown job")
        if a.apply:
            with active_release(root):
                return execute(c, a.job, a.state, True, a.protect)
        return execute(c, a.job, a.state, False, a.protect)
    results = {}
    for job, j in c["jobs"].items():
        if not j["enabled"] or (a.cmd == "cleanup" and job == "health"):
            continue
        try:
            results[job] = execute(c, job, a.state, False)
        except (ValueError, OSError, RuntimeError, subprocess.TimeoutExpired) as e:
            results[job] = {"error": str(e)}
    return {
        "jobs": results,
        "issues": [k for k, v in results.items() if v.get("error") or v.get("issues")],
    }


def main():
    a = parser().parse_args()
    try:
        c = configuration(a)
        a.state = a.state or Path("/var/lib", c["namespace"])
        report = dispatch(a, c, Path("/usr/local/lib", c["namespace"]))
        print(report if isinstance(report, str) else json.dumps(report, indent=2))
        return int(isinstance(report, dict) and bool(report.get("issues")))
    except (
        KeyError,
        ValueError,
        OSError,
        RuntimeError,
        subprocess.TimeoutExpired,
        sqlite3.Error,
        zipfile.BadZipFile,
    ) as e:
        print(f"opskit: {e}", file=sys.stderr)
        return 2

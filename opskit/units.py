from pathlib import Path

from .release import atomic


def render(c):
    result = {}
    for name, j in c["jobs"].items():
        if not j["enabled"] or (c["mode"] == "observe" and name != "health"):
            continue
        ns = c["namespace"]
        stem = f"{ns}-{name}"
        service = f"""[Unit]
Description={(c["org"] + " Ops").strip()} {name}
After=network.target
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I -S /usr/local/lib/{ns}/{ns} maintenance {name} --apply
TimeoutStartSec=900
UMask=0077
NoNewPrivileges=yes
"""
        timer = f"""[Unit]
Description={(c["org"] + " Ops").strip()} schedule {name}
[Timer]
OnCalendar={j["calendar"]} {c["timezone"]}
Persistent=false
AccuracySec=15s
[Install]
WantedBy=timers.target
"""
        for suffix, data in [("timer", timer), ("service", service)]:
            result[f"{stem}.{suffix}"] = data
    return result


def units(c, directory):
    directory.mkdir(parents=True, exist_ok=True)
    files = render(c)
    if any(directory.glob(c["namespace"] + "-*")):
        raise ValueError("render requires fresh output folder")
    for name, data in files.items():
        atomic(directory / name, data.encode(), 0o644)
    return list(files)


def unit_drift(c, directory=Path("/etc/systemd/system")):
    expected = render(c)
    found = {
        p.name for p in directory.glob(c["namespace"] + "-*") if p.suffix in (".service", ".timer")
    }
    return sorted(
        (found ^ set(expected))
        | {k for k in found.intersection(expected) if (directory / k).read_text() != expected[k]}
    )

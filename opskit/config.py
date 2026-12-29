"""Strict YAML overlay. No shell, interpolation or runtime plugin paths."""

import re
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


class Strict(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(k) for k, _ in node.value]
        require(
            all(isinstance(k, str) for k in keys) and len(set(keys)) == len(keys),
            "duplicate or non-string key",
        )
        return super().construct_mapping(node, deep)


def read(p):
    raw = p.read_text()
    require(len(raw) < 65536, "oversized configuration")
    try:
        require(
            not any(isinstance(t, yaml.tokens.AliasToken) for t in yaml.scan(raw)),
            "aliases disabled",
        )
        doc = yaml.load(raw, Loader=Strict)
    except yaml.YAMLError as e:
        raise ValueError(f"invalid YAML: {p}") from e
    require(isinstance(doc, dict), f"expected mapping: {p}")
    return doc


def overlay(dst, src):
    for k, v in src.items():
        require(k in dst and type(dst[k]) is type(v), f"unknown key or wrong type: {k}")
        if isinstance(v, dict):
            overlay(dst[k], v)
        else:
            dst[k] = v


def name(s):
    require(
        isinstance(s, str) and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]{0,100}", s), "invalid name"
    )
    return s


def path(s):
    require(
        isinstance(s, str)
        and s.startswith("/")
        and ".." not in Path(s).parts
        and not any(ord(x) < 32 for x in s),
        "invalid path",
    )


SYSTEM_ROOTS = {"bin", "boot", "dev", "etc", "lib", "lib64", "proc", "run", "sbin", "sys", "usr"}


def retention_entry(e):
    require(
        isinstance(e, dict) and {"path", "days"} <= set(e) <= {"path", "days", "keep", "match"},
        "retention.paths: {path, days, keep, match}",
    )
    path(e["path"])
    parts = Path(e["path"]).parts[1:]
    # Too broad: a top-level folder, a whole home folder, or anything of the system.
    require(
        len(parts) >= (3 if parts[:1] == ("home",) else 2) and parts[0] not in SYSTEM_ROOTS,
        f"retention path too broad or a system folder: {e['path']}",
    )
    require(type(e["days"]) is int and e["days"] > 0, "retention.days must be positive")
    keep = e.get("keep", 0)
    require(type(keep) is int and keep >= 0, "retention.keep must be 0 or more")
    match = e.get("match", "*")
    require(
        isinstance(match, str) and match and "/" not in match,
        "retention.match: a name pattern without /",
    )


DEFAULTS = Path(__file__).resolve().parents[1] / "config/defaults.yaml"


def load(root, host):
    """root = one site folder (config/sites/<site>) with hosts/ and profiles/."""
    c = read(DEFAULTS)
    h = read(root / "hosts" / f"{name(host)}.yaml")
    profile = name(h.pop("profile", None))
    c["hostname"] = ""
    overlay(c, read(root / "profiles" / f"{profile}.yaml"))
    overlay(c, h)
    c.update(host=host, profile=profile)
    name(c["hostname"])
    require(c["version"] == 1 and c["mode"] in ("observe", "manage"), "invalid version/mode")
    require(
        re.fullmatch(r"[a-z][a-z0-9-]{0,30}", c["namespace"]), "namespace: lowercase, digits, -"
    )
    require(re.fullmatch(r"[A-Za-z0-9 ]*", c["org"]), "org: letters, digits, spaces")
    try:
        ZoneInfo(c["timezone"])
    except ZoneInfoNotFoundError as e:
        raise ValueError("unknown timezone") from e
    mon = c["monitoring"]
    require(
        all(0 <= mon[k] <= 65535 for k in ("grafana", "victoria", "loki"))
        and (
            not mon["publish"]
            or mon["victoria"]
            or c["components"]["monitoring"]["remote"]["metrics_url"]
        ),
        "invalid monitoring port",
    )
    path(c["mount"])
    require(re.fullmatch(r"/[A-Za-z0-9._/-]*", c["http_path"]), "invalid http_path")
    for k in ("backup_directory", "cert_directory"):
        if c[k]:
            path(c[k])
    require(
        c["backup_hours"] > 0
        and c["cert_days"] > 0
        and c["backup_glob"]
        and "/" not in c["backup_glob"],
        "invalid health policy",
    )
    for p in c["legacy_cron"]:
        path(p)
    for m in c["legacy_markers"]:
        require(
            isinstance(m, dict)
            and set(m) == {"match", "jobs"}
            and isinstance(m["match"], str)
            and m["match"].strip()
            and isinstance(m["jobs"], list)
            and set(m["jobs"]) <= set(c["jobs"]),
            "legacy_markers: {match, jobs} with known jobs",
        )
    require(re.fullmatch(r"[\w.-]*", mon["loki_job"]), "invalid monitoring.loki_job")
    require(0 <= c["memory_min"] <= 100, "invalid memory threshold")
    require(
        all(type(port) is int and 0 < port <= 65535 for port in c["postgres_ports"]),
        "invalid database port",
    )
    for unit in [*c["services"], c["certbot_unit"]]:
        require(isinstance(unit, str) and re.fullmatch(r"[\w][\w.@-]*", unit), "invalid unit")
    require(
        0 <= c["http_port"] <= 65535 and all(1 <= c[k] <= 100 for k in ["disk_warn", "inode_warn"]),
        "invalid threshold",
    )
    require(
        set(c["jobs"])
        == {"health", "system", "docker", "ide", "pdf", "retention", "runner", "tmp"},
        "unexpected job set",
    )
    for key, j in c["jobs"].items():
        require(
            re.fullmatch(
                r"(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?\*-\*-\* (?:\*|[0-9,]+):[0-9/]+:[0-9]{2}",
                j["calendar"],
            ),
            "invalid calendar",
        )
        hour, minute, second = j["calendar"].split()[-1].split(":")
        if hour != "*":
            require(all(0 <= int(h) < 24 for h in hour.split(",")), "invalid hour")
        start, *step = map(int, minute.split("/"))
        require(
            start < 60 and int(second) < 60 and (not step or len(step) == 1 and 0 < step[0] < 60),
            "invalid minute/second",
        )
        for field, v in j.items():
            if type(v) is int:
                require(v > 0, f"{key}.{field} must be positive")
        if "user" in j and (j["enabled"] or j["user"]):
            require(
                re.fullmatch("[a-z_][a-z0-9_-]*", j["user"]) and j["user"] != "root", "unsafe user"
            )
    jobs = c["jobs"]
    require(jobs["pdf"]["kill_seconds"] > jobs["pdf"]["term_seconds"], "PDF deadlines reversed")
    require(
        jobs["ide"]["age_hours"] >= 24
        and jobs["ide"]["host_days"] >= 2
        and jobs["tmp"]["limit"] <= 100,
        "unsafe retention",
    )
    path(jobs["tmp"]["directory"])
    require(jobs["tmp"]["directory"] != "/", "unsafe temp root")
    if jobs["tmp"]["enabled"]:
        require(re.fullmatch(r"[A-Za-z0-9_-]+", jobs["tmp"]["prefix"]), "tmp.prefix required")
    r = jobs["retention"]
    require(r["limit"] <= 1000, "unsafe retention")
    for entry in r["paths"]:
        retention_entry(entry)
    require(not r["enabled"] or r["paths"], "retention needs paths")
    d = jobs["docker"]
    require(d["limit"] <= 50 and d["cache_threshold"] <= 100, "unsafe docker policy")
    if d["enabled"]:
        require(re.fullmatch("[a-z0-9][a-z0-9._/-]*", d["repository"]), "invalid repository")
        for k in ["env_file", "lock"]:
            path(d[k])
        require(
            d["image_keys"] and all(re.fullmatch(r"[A-Z_][A-Z0-9_]*", k) for k in d["image_keys"]),
            "docker.image_keys: env names of images in use",
        )
        require(Path(d["lock"]).parent == Path("/run"), "expected /run lock")
    for repo in jobs["runner"]["repositories"]:
        path(repo)
    require(
        not jobs["runner"]["enabled"] or jobs["runner"]["repositories"], "runner needs repositories"
    )
    return c

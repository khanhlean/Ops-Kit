"""Build-time rendering of managed files. Runs on the builder only (needs PyYAML); the zipapp
carries the rendered bytes plus a manifest, so the host never interprets templates."""

import json
import re
import shlex
from pathlib import Path
from string import Template
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from . import alerts, dashboards
from .config import path, require

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
NAME = r"[a-z][a-z0-9_-]{0,40}"
PORT_TARGET = r"127\.0\.0\.1:\d{2,5}"
PUSH_PASS = "/run/secrets/push.pass"
FORMATS = ("odoo", "postgresql", "nginx_access", "nginx_error", "timestamped", "gh_runner")


class Strict(Template):
    """Only ${name} is a placeholder; any other $ (regex anchors, Grafana, compose) is literal."""

    flags = 0  # Template defaults to IGNORECASE, which would capture ${DS_VM}

    pattern = r"\$(?:(?P<escaped>(?!))|\{(?P<braced>[a-z_][a-z0-9_]*)\}|(?P<named>(?!))|(?P<invalid>(?!)))"


def text(name, **values):
    return Strict((TEMPLATES / name).read_text()).substitute(values)


def labels(d):
    require(
        isinstance(d, dict)
        and all(re.fullmatch("[a-z_][a-z0-9_]*", k) and isinstance(v, str) for k, v in d.items()),
        "invalid labels",
    )
    return d


def entry(e, required, optional):
    require(
        isinstance(e, dict) and set(required) <= set(e) <= set(required) | set(optional),
        "invalid entry",
    )
    return {**optional, **e}


def dump(doc):
    return yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=1000)


def names(body, c):
    """${NS}, ${NS_METRIC}; title 'Org · X' and uid 'org-x', no org = plain 'X' and 'x'."""
    org = c["org"]
    slug = "-".join(org.lower().split())
    return (
        body.replace("${ORG_TITLE}", f"{org} · " if org else "")
        .replace("${ORG_UID}", f"{slug}-" if slug else "")
        .replace("${NS_METRIC}", c["namespace"].replace("-", "_"))
        .replace("${NS}", c["namespace"])
    )


def monitoring(c):
    m = c["components"]["monitoring"]
    ports = c["monitoring"]
    remote = m["remote"]
    if remote["metrics_url"]:
        require(
            all(
                re.fullmatch(r"https://[A-Za-z0-9.-]+(:\d+)?/[A-Za-z0-9/_.-]*", u)
                for u in (remote["metrics_url"], remote["logs_url"] or "https://x/")
            )
            and re.fullmatch(NAME, remote["username"]),
            "remote needs https urls and a username",
        )
        path(remote["password_file"])
    else:
        require(
            all(ports[k] for k in ("grafana", "victoria", "loki")),
            "monitoring needs grafana/victoria/loki ports",
        )
    for k in ("config_dir", "data_dir", "env_file"):
        path(m[k])
    require(
        re.fullmatch(NAME, m["project"])
        and all(re.fullmatch("[a-zA-Z0-9]+", m[k]) for k in ("datasource_uid", "loki_uid")),
        "invalid name",
    )
    require(m["compose_command"] in ("docker compose", "docker-compose"), "invalid compose command")
    require(
        all(re.fullmatch(r"[a-z0-9./_-]+:[A-Za-z0-9._-]+", i) for i in m["images"].values()),
        "invalid image",
    )
    require(
        re.fullmatch(r"\d+[sm]", m["scrape_interval"]) and m["retention_days"] > 0,
        "invalid interval",
    )
    cfg, data = m["config_dir"], m["data_dir"]
    write_url = remote["metrics_url"] or f"http://127.0.0.1:{ports['victoria']}/api/v1/write"

    scrape = [{"job_name": "node_exporter", "static_configs": [{"targets": ["127.0.0.1:9100"]}]}]
    services = {
        "victoriametrics": {
            "image": m["images"]["victoria"],
            "container_name": "victoriametrics",
            "ports": [f"127.0.0.1:{ports['victoria']}:8428"],
            "volumes": [f"{data}/victoriametrics:/victoria-metrics-data"],
            "command": [
                "-storageDataPath=/victoria-metrics-data",
                f"-retentionPeriod={m['retention_days']}d",
                "-httpListenAddr=:8428",
            ],
            "restart": "always",
        },
        "vmagent": {
            "image": m["images"]["vmagent"],
            "container_name": "vmagent",
            "network_mode": "host",
            "volumes": [f"{cfg}/vmagent.yml:/etc/vmagent.yml:ro", f"{data}/vmagent:/vmagent-data"],
            "command": [
                "-promscrape.config=/etc/vmagent.yml",
                f"-remoteWrite.url={write_url}",
                "-remoteWrite.tmpDataPath=/vmagent-data",
                "-httpListenAddr=127.0.0.1:8429",
            ],
            "restart": "always",
            "depends_on": ["victoriametrics"],
        },
        "node-exporter": {
            "image": m["images"]["node_exporter"],
            "container_name": "node-exporter",
            "network_mode": "host",
            "pid": "host",
            # Docker's default AppArmor profile blocks D-Bus, which --collector.systemd needs.
            "security_opt": ["apparmor=unconfined"],
            "volumes": [
                "/:/host:ro,rslave",
                "/run/dbus/system_bus_socket:/var/run/dbus/system_bus_socket:ro",
            ],
            "command": [
                "--path.rootfs=/host",
                "--web.listen-address=127.0.0.1:9100",
                "--collector.systemd",
            ],
            "restart": "always",
        },
        "grafana": {
            "image": m["images"]["grafana"],
            "container_name": "grafana",
            "user": "472",
            "ports": [f"127.0.0.1:{ports['grafana']}:3000"],
            "volumes": [
                f"{data}/grafana:/var/lib/grafana",
                f"{cfg}/grafana:/etc/grafana/provisioning:ro",
            ],
            "env_file": [m["env_file"]],
            "environment": {
                "TZ": m["display_timezone"],
                "GF_DATE_FORMATS_DEFAULT_TIMEZONE": m["display_timezone"],
                "GF_USERS_ALLOW_SIGN_UP": "false",
                **({"GF_SERVER_ROOT_URL": m["grafana_url"]} if m["grafana_url"] else {}),
                **(
                    {
                        "GF_SMTP_ENABLED": "true",
                        "GF_SMTP_HOST": m["smtp"]["host"],
                        "GF_SMTP_USER": m["smtp"]["user"],
                        "GF_SMTP_FROM_ADDRESS": m["smtp"]["from"],
                        "GF_SMTP_FROM_NAME": m["smtp"]["name"],
                    }
                    if m["smtp"]["host"]
                    else {}
                ),
            },
            "restart": "always",
        },
        "loki": {
            "image": m["images"]["loki"],
            "container_name": "loki",
            "user": "10001",
            "ports": [f"127.0.0.1:{ports['loki']}:3100"],
            "volumes": [f"{cfg}/loki.yaml:/etc/loki/local-config.yaml:ro", f"{data}/loki:/loki"],
            "command": ["-config.file=/etc/loki/local-config.yaml"],
            "restart": "always",
        },
    }
    dirs = {
        "victoriametrics": (0, 0o755),
        "vmagent": (0, 0o755),
        "grafana": (472, 0o755),
        "loki": (10001, 0o755),
    }

    if m["nginx_status"]:
        require(
            re.fullmatch(r"http://127\.0\.0\.1:\d+/[a-z_/]+", m["nginx_status"]),
            "invalid nginx_status",
        )
        services["nginx-exporter"] = {
            "image": m["images"]["nginx_exporter"],
            "container_name": "nginx-exporter",
            "network_mode": "host",
            "command": [
                f"--nginx.scrape-uri={m['nginx_status']}",
                "--web.listen-address=127.0.0.1:9113",
            ],
            "restart": "always",
        }
        scrape.append({"job_name": "nginx", "static_configs": [{"targets": ["127.0.0.1:9113"]}]})

    secrets = [remote["password_file"] if remote["metrics_url"] else m["env_file"]]
    for p in m["postgres"]:
        # Two ways in: peer auth over the local socket (no secret; the container runs as the OS
        # user whose name matches the DB role) or a root-only env file with DATA_SOURCE_NAME.
        p = entry(
            p,
            ["job", "exporter_port"],
            {
                "args": [],
                "labels": {},
                "env_file": "",
                "port": 0,
                "socket_uid": 0,
                "role": "postgres_exporter",
                "socket_dir": "/var/run/postgresql",
            },
        )
        require(
            re.fullmatch(NAME, p["job"]) and 1024 < p["exporter_port"] < 65536,
            "invalid postgres entry",
        )
        require(
            all(re.fullmatch(r"--[a-z][a-z0-9._-]*(=[A-Za-z0-9._-]+)?", a) for a in p["args"]),
            "invalid exporter arg",
        )
        service = {
            "image": m["images"]["postgres_exporter"],
            "container_name": f"postgres-exporter-{p['job']}",
            "network_mode": "host",
            "command": [f"--web.listen-address=127.0.0.1:{p['exporter_port']}", *p["args"]],
            "restart": "always",
        }
        if p["env_file"]:
            require(
                not p["port"] and not p["socket_uid"], f"{p['job']}: env_file or socket, not both"
            )
            path(p["env_file"])
            secrets.append(p["env_file"])
            service["env_file"] = [p["env_file"]]
        else:
            require(
                0 < p["port"] < 65536 and p["socket_uid"] > 0 and re.fullmatch(NAME, p["role"]),
                f"{p['job']}: socket mode needs port, socket_uid (non-root) and role",
            )
            path(p["socket_dir"])
            service["user"] = f"{p['socket_uid']}:{p['socket_uid']}"
            service["volumes"] = [f"{p['socket_dir']}:{p['socket_dir']}:ro"]
            service["environment"] = {
                "DATA_SOURCE_NAME": f"postgresql://{p['role']}@/postgres?host={p['socket_dir']}"
                f"&port={p['port']}&sslmode=disable"
            }
        services[f"postgres-exporter-{p['job']}"] = service
        target = {"targets": [f"127.0.0.1:{p['exporter_port']}"]}
        if p["labels"]:
            target["labels"] = labels(p["labels"])
        scrape.append({"job_name": p["job"], "static_configs": [target]})

    for s in m["scrape"]:
        s = entry(s, ["job", "target"], {"interval": "", "timeout": "", "labels": {}})
        require(
            re.fullmatch(NAME, s["job"]) and re.fullmatch(PORT_TARGET, s["target"]),
            "invalid scrape entry",
        )
        job = {"job_name": s["job"]}
        for k in ("interval", "timeout"):
            if s[k]:
                require(re.fullmatch(r"\d+[sm]", s[k]), "invalid scrape timing")
                job[f"scrape_{k}"] = s[k]
        target = {"targets": [s["target"]]}
        if s["labels"]:
            target["labels"] = labels(s["labels"])
        job["static_configs"] = [target]
        scrape.append(job)
    jobs = [j["job_name"] for j in scrape]
    targets = [t for j in scrape for s in j["static_configs"] for t in s["targets"]]
    require(
        len(set(jobs)) == len(jobs) and len(set(targets)) == len(targets),
        "duplicate scrape job or target",
    )

    try:
        ZoneInfo(m["log_timezone"])
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError("unknown log_timezone") from e
    formats = yaml.safe_load(
        (TEMPLATES / "monitoring/promtail-formats.yaml")
        .read_text()
        .replace("location: HOST", f"location: {m['log_timezone']}")
    )
    log_jobs, mounts = [], set()
    for i, lg in enumerate(m["logs"]):
        lg = entry(lg, ["job", "path", "format"], {"labels": {}})
        require(re.fullmatch(NAME, lg["job"]) and lg["format"] in FORMATS, "invalid log entry")
        path(lg["path"])
        parent = str(Path(lg["path"]).parent)
        require(parent != "/", "log needs a directory")
        mounts.add(parent)
        log_jobs.append(
            {
                "job_name": f"{lg['job']}-{i}",
                "static_configs": [
                    {
                        "targets": ["localhost"],
                        "labels": {
                            "job": lg["job"],
                            **labels(lg["labels"]),
                            "__path__": lg["path"],
                        },
                    }
                ],
                "pipeline_stages": formats[lg["format"]],
            }
        )
    if log_jobs:
        services["promtail"] = {
            "image": m["images"]["promtail"],
            "container_name": "promtail",
            "volumes": [
                f"{cfg}/promtail.yaml:/etc/promtail/config.yml:ro",
                f"{data}/promtail:/var/lib/promtail",
            ]
            + [f"{d}:{d}:ro" for d in sorted(mounts)],
            "command": ["-config.file=/etc/promtail/config.yml"],
            "restart": "always",
            "depends_on": ["loki"],
        }
        dirs["promtail"] = (0, 0o755)

    # Every series and log stream says which server it came from, on the central host too.
    tags = {"host": c["host"], "environment": c["profile"]}
    client = {"url": "http://loki:3100/loki/api/v1/push", "external_labels": tags}
    if remote["metrics_url"]:
        require(remote["logs_url"] or not log_jobs, "remote logs need logs_url")
        client = {
            "url": remote["logs_url"],
            "basic_auth": {"username": remote["username"], "password_file": PUSH_PASS},
            "external_labels": tags,
        }
        # Central stack lives elsewhere: drop the local one, authenticate the shippers.
        for s in ("victoriametrics", "grafana", "loki"):
            del services[s], dirs[s]
        mount = f"{remote['password_file']}:{PUSH_PASS}:ro"
        for s in ("vmagent", "promtail"):
            if s in services:
                services[s].pop("depends_on")
                services[s]["volumes"].append(mount)
        services["vmagent"]["command"] += [
            f"-remoteWrite.basicAuth.username={remote['username']}",
            f"-remoteWrite.basicAuth.passwordFile={PUSH_PASS}",
        ]
    uid = m["datasource_uid"]

    def fill_uids(body):
        return names(body, c).replace("${DS_VM}", uid).replace("${DS_LOKI}", m["loki_uid"])

    boards = dashboards.boards(c)
    grafana_files = {
        "datasources/datasources.yaml": dump(
            {
                "apiVersion": 1,
                "datasources": [
                    {
                        "name": "VictoriaMetrics",
                        "uid": uid,
                        "type": "prometheus",
                        "access": "proxy",
                        "url": "http://victoriametrics:8428",
                        "isDefault": True,
                        "jsonData": {"httpMethod": "POST", "timeInterval": m["scrape_interval"]},
                    },
                    {
                        "name": "Loki",
                        "uid": m["loki_uid"],
                        "type": "loki",
                        "access": "proxy",
                        "url": "http://loki:3100",
                        "jsonData": {"maxLines": 1000},
                    },
                ],
            }
        ),
        "dashboards/provider.yaml": dump(
            {
                "apiVersion": 1,
                "providers": [
                    {
                        "name": c["namespace"],
                        "type": "file",
                        "disableDeletion": True,
                        # Each directory below path is a Grafana folder of the same name.
                        "options": {
                            "path": "/etc/grafana/provisioning/dashboards/tree",
                            "foldersFromFilesStructure": True,
                        },
                    }
                ],
            }
        ),
        **{f"dashboards/tree/{p}": fill_uids(body) for p, body in boards.items()},
        # Grafana keeps $ in annotations as is: "$$labels" broke every mail text (seen in 11.1.0).
        f"alerting/{c['namespace']}.yaml": dump(alerts.document(c)).replace("${DS_VM}", uid),
    }

    files = {
        f"{cfg}/compose.yml": (dump({"services": services}), 0o644, "monitoring"),
        f"{cfg}/vmagent.yml": (
            dump(
                {
                    "global": {"scrape_interval": m["scrape_interval"], "external_labels": tags},
                    "scrape_configs": scrape,
                }
            ),
            0o644,
            "vmagent",
        ),
        f"{cfg}/loki.yaml": (
            text("monitoring/loki.yaml", retention_hours=str(24 * m["retention_days"])),
            0o644,
            "loki",
        ),
    }
    if log_jobs:
        files[f"{cfg}/promtail.yaml"] = (
            dump(
                {
                    "server": {"http_listen_port": 9080, "grpc_listen_port": 0},
                    "positions": {"filename": "/var/lib/promtail/positions.yaml"},
                    "clients": [client],
                    "scrape_configs": log_jobs,
                }
            ),
            0o644,
            "promtail",
        )
    for rel, body in grafana_files.items():
        files[f"{cfg}/grafana/{rel}"] = (body, 0o644, "grafana")
    if remote["metrics_url"]:
        del files[f"{cfg}/loki.yaml"]
        files = {f: v for f, v in files.items() if not f.startswith(f"{cfg}/grafana/")}
    dc = f"{m['compose_command']} -p {m['project']} -f {cfg}/compose.yml"
    if m["compose_command"] == "docker-compose":
        # Compose v1 cannot recreate containers on Docker >= 25 (KeyError 'ContainerConfig'):
        # remove, then create.
        stack, one = f"{dc} down && {dc} up -d", f"{dc} rm -sf {{s}} && {dc} up -d {{s}}"
    else:
        stack, one = f"{dc} up -d", f"{dc} up -d --force-recreate {{s}}"
    return {
        "files": files,
        "dirs": {f"{data}/{d}": v for d, v in dirs.items()},
        "secrets": secrets,
        # What to run after a changed file lands; opskit prints these, never runs them.
        "apply": {"monitoring": stack}
        | {s: one.format(s=s) for s in ("vmagent", "loki", "promtail", "grafana") if s in services},
    }


VAR = re.compile(r"@@([a-z_][a-z0-9_]*)@@")
SAFE_VALUE = re.compile(r"[A-Za-z0-9 _./:@=,+-]*")
SAFE_REGEX = re.compile(
    r"[A-Za-z0-9 _./:@|=,+*\\-]*"
)  # ai-guard rules only: escaped names joined by |
SAFE_ARG = re.compile(r"[A-Za-z0-9 _./:@=,+-]+")
UNIT = r"[a-z0-9][a-z0-9_.-]{0,60}"


def fill(name, values, safe=SAFE_VALUE, own=None):
    """@@var@@ placeholders: every placeholder needs a value and every value must be used."""
    source = TEMPLATES / name
    if own and (own / name).is_file():
        require(not source.exists(), f"{name}: a built-in template has this name, choose another")
        source = own / name
    body = source.read_text()
    used = set(VAR.findall(body))
    require(used == set(values), f"{name}: vars {sorted(used ^ set(values))} missing or unused")
    for k, v in values.items():
        require(isinstance(v, str) and safe.fullmatch(v), f"{name}: unsafe value for {k}")
    if name.endswith(".sh"):
        values = {k: shlex.quote(v) for k, v in values.items()}
    return VAR.sub(lambda m: values[m.group(1)], body)


def managed_files(c, own=None):
    """components.files: [{template, path, mode: '0755', vars: {}, restart: <unit or ''>, secrets: []}]
    -> ({path: (body, mode, group)}, [secret files the template reads, root 600 on the host])"""
    out, secrets = {}, []
    for f in c["components"]["files"]:
        f = entry(
            f, ["template", "path"], {"mode": "0644", "vars": {}, "restart": "", "secrets": []}
        )
        for s in f["secrets"]:
            path(s)
        secrets += f["secrets"]
        require(re.fullmatch(r"[a-z0-9_-]+/[a-z0-9_.-]+", f["template"]), "invalid template name")
        path(f["path"])
        require(re.fullmatch("0[0-7]{3}", f["mode"]), "invalid mode")
        require(not f["restart"] or re.fullmatch(UNIT, f["restart"]), "invalid restart unit")
        require(f["path"] not in out, "duplicate managed path")
        out[f["path"]] = (
            fill(f["template"], f["vars"], own=own),
            int(f["mode"], 8),
            "unit:" + f["restart"] if f["restart"] else "file",
        )
    return out, secrets


HARDENING = [
    "NoNewPrivileges=true",
    "ProtectSystem=strict",
    "ProtectHome=true",
    "PrivateTmp=true",
    "ProtectKernelTunables=true",
    "ProtectKernelModules=true",
    "ProtectControlGroups=true",
    "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
    "TasksMax=64",
]


def quote(arg):
    return f'"{arg}"' if " " in arg else arg


def managed_units(c):
    """components.units: services (restart: true) or timers (calendar). No shell: argv only."""
    files, commands = {}, {}
    for u in c["components"]["units"]:
        u = entry(
            u,
            ["name", "exec", "description"],
            {
                "user": "",
                "calendar": "",
                "restart": False,
                "after": [],
                "environment": {},
                "timeout": 0,
                "working_directory": "",
                "memory_max": "",
                "nice": 0,
                "restart_sec": 10,
                "hardening": False,
            },
        )
        name = u["name"]
        require(
            re.fullmatch(UNIT, name) and not name.startswith(c["namespace"] + "-"),
            "invalid unit name",
        )
        require(isinstance(u["exec"], list) and u["exec"], "exec must be argv")
        path(u["exec"][0])
        require(
            all(isinstance(a, str) and SAFE_ARG.fullmatch(a) for a in u["exec"][1:]),
            "unsafe exec arg",
        )
        require(re.fullmatch(r"[^\n]{1,120}", u["description"]), "invalid description")
        require(not u["user"] or re.fullmatch("[a-z_][a-z0-9_-]*", u["user"]), "invalid user")
        require(
            all(re.fullmatch(r"[a-z0-9@_.-]+\.(service|target)", a) for a in u["after"]),
            "invalid after",
        )
        require(
            all(
                re.fullmatch("[A-Z_]+", k) and SAFE_ARG.fullmatch(v)
                for k, v in u["environment"].items()
            ),
            "invalid environment",
        )
        if u["working_directory"]:
            path(u["working_directory"])
        require(
            not u["memory_max"] or re.fullmatch(r"\d+[KMG]", u["memory_max"]), "invalid memory_max"
        )
        require(-20 <= u["nice"] <= 19 and 0 < u["restart_sec"] <= 3600, "invalid nice/restart_sec")
        require(
            bool(u["calendar"]) != bool(u["restart"]),
            f"{name}: choose calendar (timer) or restart (service)",
        )
        if u["calendar"]:
            require(re.fullmatch(r"[A-Za-z0-9*:,./ -]{5,60}", u["calendar"]), "invalid calendar")
        after = " ".join(["network-online.target", *u["after"]])
        lines = [
            "[Unit]",
            f"Description={u['description']}",
            f"After={after}",
            "Wants=network-online.target",
            "[Service]",
        ]
        lines.append("Type=oneshot" if u["calendar"] else "Type=simple")
        if u["user"]:
            lines.append(f"User={u['user']}")
        lines += [f"Environment={k}={quote(v)}" for k, v in sorted(u["environment"].items())]
        if u["working_directory"]:
            lines.append(f"WorkingDirectory={u['working_directory']}")
        lines.append("ExecStart=" + " ".join(quote(a) for a in u["exec"]))
        if u["memory_max"]:
            lines.append(f"MemoryMax={u['memory_max']}")
        if u["nice"]:
            lines.append(f"Nice={u['nice']}")
        if u["hardening"]:  # read-only system, no home, loopback/unix sockets only
            lines += HARDENING
        if u["timeout"]:
            lines.append(f"TimeoutStartSec={u['timeout']}")
        if u["restart"]:
            lines += [
                "Restart=always",
                f"RestartSec={u['restart_sec']}",
                "[Install]",
                "WantedBy=multi-user.target",
            ]
            commands["unit:" + name] = (
                f"systemctl daemon-reload && systemctl enable {name}.service && systemctl restart {name}.service"
            )
        else:
            commands["unit:" + name] = (
                f"systemctl daemon-reload && systemctl enable --now {name}.timer"
            )
            files[f"/etc/systemd/system/{name}.timer"] = (
                "\n".join(
                    [
                        "[Unit]",
                        f"Description={u['description']} (schedule)",
                        "[Timer]",
                        f"OnCalendar={u['calendar']} {c['timezone']}",
                        "Persistent=false",
                        "[Install]",
                        "WantedBy=timers.target",
                    ]
                )
                + "\n",
                0o644,
                "unit:" + name,
            )
        files[f"/etc/systemd/system/{name}.service"] = (
            "\n".join(lines) + "\n",
            0o644,
            "unit:" + name,
        )
    return files, commands


def ai_guard(c):
    """components.ai_guard -> ({path: (body, mode, group)}, users). Per-user files use a ~/ path, resolved on the host."""
    g = c["components"]["ai_guard"]
    path(g["guard_path"])
    for k in ("prod_root", "docker_env"):
        if g[k]:
            path(g[k])
    path(g["config_dir"])
    require(re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", g["hook_name"]), "ai_guard.hook_name invalid")
    require(
        re.fullmatch(r"[A-Z][A-Z0-9_]*", g["allow_push_env"]), "ai_guard.allow_push_env invalid"
    )
    users = g["users"]
    require(
        isinstance(users, list)
        and all(isinstance(u, str) and re.fullmatch(r"\*|[a-z_][a-z0-9_-]*", u) for u in users)
        and (users == ["*"] or "*" not in users),
        "ai_guard.users: names, or exactly ['*']",
    )
    require(
        all(
            isinstance(u, str) and re.fullmatch(r"[A-Za-z0-9@._-]+", u)
            for k in ("prod_services", "secret_files", "deploy_commands")
            for u in g[k]
        ),
        "ai_guard: prod_services, secret_files, deploy_commands are plain names",
    )
    require(re.fullmatch(r"[A-Za-z0-9._/-]*", g["prod_branch"]), "ai_guard.prod_branch invalid")
    require(re.fullmatch(r"[a-z0-9_]*", g["prod_db"]), "ai_guard.prod_db invalid")
    never = r"\b\B"  # matches nothing: the rule of an empty setting is off

    def esc(*names):
        return "|".join(re.escape(n) for n in names) or never

    guard = {
        "prod_services": esc(*g["prod_services"]),
        "secret_files": esc(*g["secret_files"]),
        "deploy_commands": esc(*g["deploy_commands"]),
        "prod_branch_re": re.escape(g["prod_branch"]) or never,
        "prod_db": g["prod_db"] or never,
        "prod_root": re.escape(g["prod_root"]) or never,
        "docker_env_re": re.escape(g["docker_env"]) or never,
        "config_dir_re": esc(g["config_dir"].rstrip("/")),
        "guard_path_re": esc(g["guard_path"]),
        "allow_push_env": g["allow_push_env"],
    }
    hook = {"guard": g["guard_path"]}
    files = {
        g["guard_path"]: (fill("ai/ai-guard.py", guard, SAFE_REGEX), 0o755, "file"),
        "/etc/claude-code/managed-settings.json": (
            fill("ai/claude-managed-settings.json", hook),
            0o644,
            "file",
        ),
        "/etc/codex/hooks.json": (fill("ai/codex-hooks.json", hook), 0o644, "file"),
    }
    if users:
        files["~/.gemini/config/hooks.json"] = (
            fill("ai/agy-hooks.json", {**hook, "name": g["hook_name"]}),
            0o644,
            "file",
        )
    return files, users


def render(c, own=None):
    """{path: {content, mode, restart}} plus dirs/secrets/commands for every enabled component.
    own: the site's templates/ folder, looked up next to the built-in ones."""
    out = {"files": {}, "dirs": {}, "secrets": [], "commands": {}, "users": []}

    def add(files):
        for p, (body, mode, group) in files.items():
            require(p not in out["files"], f"{p} managed twice")
            out["files"][p] = {"content": body, "mode": mode, "restart": group}

    if c["components"]["monitoring"]["enabled"]:
        r = monitoring(c)
        add(r["files"])
        out["dirs"].update({p: {"uid": u, "mode": md} for p, (u, md) in r["dirs"].items()})
        out["secrets"] += r["secrets"]
        out["commands"].update(r["apply"])
    if c["components"]["ai_guard"]["enabled"]:
        guard_files, out["users"] = ai_guard(c)
        add(guard_files)
    file_out, file_secrets = managed_files(c, own)
    add(file_out)
    out["secrets"] += file_secrets
    unit_files, unit_commands = managed_units(c)
    add(unit_files)
    out["commands"].update(unit_commands)
    for p, f in out["files"].items():
        g = f["restart"]
        require(g in ("file",) or g in out["commands"], f"{p}: restart {g} is not a managed unit")
    return out


def manifest(c, own=None):
    r = render(c, own)
    meta = {
        "files": {p: {"mode": f["mode"], "restart": f["restart"]} for p, f in r["files"].items()},
        "dirs": r["dirs"],
        "secrets": r["secrets"],
        "commands": r["commands"],
        "users": r["users"],
    }
    return json.dumps(meta, sort_keys=True).encode(), {
        p: f["content"].encode() for p, f in r["files"].items()
    }

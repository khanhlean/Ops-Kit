"""Build-time Grafana dashboards: the same charts for every server, one folder per server.
Servers come from components.monitoring.servers, so a new host needs YAML only."""

import json
import re

from .config import require

# basic, full: templates/odoo/exporter-*.py. service: no exporter, systemd state only.
APPS = {"basic": "prefix", "full": "prefix", "service": "unit"}
VM = {"type": "prometheus", "uid": "${DS_VM}"}
LOKI = {"type": "loki", "uid": "${DS_LOKI}"}
GREEN, ORANGE, RED = "green", "orange", "red"


def servers(c):
    """Validated server list; without one, the host itself is the only server."""
    out = []
    for s in c["components"]["monitoring"]["servers"] or [{"name": "Server", "host": c["host"]}]:
        require(
            isinstance(s, dict)
            and {"name", "host"}
            <= set(s)
            <= {"name", "host", "unlabeled", "old_host", "hide_apps", "apps", "uids", "mail"},
            "servers: {name, host, mail, unlabeled, old_host, hide_apps, apps, uids}",
        )
        s = {
            "mail": True,
            "unlabeled": False,
            "old_host": "",
            "hide_apps": [],
            "apps": [],
            "uids": {},
            **s,
        }
        require(
            re.fullmatch(r"[A-Z][A-Za-z0-9 -]{0,40}", s["name"])
            and re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,60}", s["host"])
            and isinstance(s["unlabeled"], bool)
            and isinstance(s["mail"], bool)
            and re.fullmatch(r"[a-z0-9-]{0,60}", s["old_host"])
            and all(re.fullmatch(r"[a-z][a-z0-9_]*", a) for a in s["hide_apps"]),
            "servers: invalid name, host, old_host or hide_apps",
        )
        for a in s["apps"]:
            require(
                isinstance(a, dict)
                and a.get("kind") in APPS
                and set(a) == {APPS[a["kind"]], "label", "kind"}
                and re.fullmatch(r"[a-z][a-z0-9_.@-]*", a[APPS[a["kind"]]])
                and re.fullmatch(r"[A-Za-z0-9 .-]+", a["label"]),
                "servers.apps: {prefix, label, kind: basic|full} or {unit, label, kind: service}",
            )
        require(
            set(s["uids"]) <= {"server", "apps", "logs"}
            and all(re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", u) for u in s["uids"].values()),
            "servers.uids: server, apps, logs",
        )
        out.append(s)
    names = [s["name"].lower() for s in out]
    hosts = [s["host"] for s in out]
    require(
        len(set(names)) == len(names)
        and len(set(hosts)) == len(hosts)
        and not {"overview", "alerts"} & set(names),
        "servers: duplicate or reserved name",
    )
    require(sum(s["unlabeled"] for s in out) <= 1, "servers: only one may be unlabeled")
    return out


def selector(s):
    """Series written before host labels existed belong to the `unlabeled` server."""
    host = re.escape(s["host"]).replace("\\", "\\\\")
    own = f'host=~"{host}|"' if s["unlabeled"] else f'host="{s["host"]}"'
    return ",".join([own, *(f'app!="{a}"' for a in s["hide_apps"])])


def history(s, metric, window):
    """One series over a label change: rate functions need days of data under a single name."""
    hosts = "|".join([s["host"], *filter(None, [s["old_host"]]), *([""] if s["unlabeled"] else [])])
    return f'(max({metric}{{host=~"{hosts}",mountpoint="/"}}))[{window}:30m]'


class Board:
    """24-column grid, filled left to right."""

    def __init__(self, uid, title, tags, span="now-6h", refresh="1m"):
        self.panels, self.x, self.y, self.h = [], 0, 0, 0
        self.doc = {
            "uid": uid,
            "title": title,
            "tags": tags,
            "timezone": "browser",
            "schemaVersion": 39,
            "time": {"from": span, "to": "now"},
            "refresh": refresh,
            "editable": False,
            "templating": {"list": []},
        }

    def add(self, w, h, panel):
        if self.x + w > 24:
            self.x, self.y, self.h = 0, self.y + self.h, 0
        panel["id"] = len(self.panels) + 1
        panel["gridPos"] = {"h": h, "w": w, "x": self.x, "y": self.y}
        self.x, self.h = self.x + w, max(self.h, h)
        self.panels.append(panel)

    def row(self, title):
        self.x, self.y, self.h = 0, self.y + self.h, 0
        self.add(24, 1, {"type": "row", "title": title, "collapsed": False, "panels": []})

    @staticmethod
    def targets(ds, queries, instant=False):
        return [
            {
                "refId": chr(65 + i),
                "datasource": ds,
                "expr": expr,
                "legendFormat": legend,
                **(
                    {"queryType": "instant" if instant else "range"}
                    if ds is LOKI
                    else {"instant": instant, "range": not instant}
                ),
            }
            for i, (legend, expr) in enumerate(queries)
        ]

    def stat(
        self, title, queries, unit="none", steps=(), w=4, ds=VM, up=False, none="No data", over=None
    ):
        """steps: [(value, color)]; the first color applies below the first value.
        over: (value, text) shown instead of any larger number."""
        queries = [("", queries)] if isinstance(queries, str) else queries
        steps = steps or [(None, "blue")]
        if none == "No data":  # missing data must not look healthy
            steps = [(None, "#5a5a5a"), (0, steps[0][1]), *steps[1:]]
        defaults = {
            "unit": unit,
            "noValue": none,
            "color": {"mode": "thresholds"},
            "thresholds": {
                "mode": "absolute",
                "steps": [{"value": v, "color": col} for v, col in steps],
            },
        }
        if up:
            defaults["mappings"] = [
                {
                    "type": "value",
                    "options": {
                        "0": {"text": "DOWN", "color": RED},
                        "1": {"text": "UP", "color": GREEN},
                    },
                }
            ]
        if over:
            result = {"text": over[1], "color": GREEN}
            defaults["mappings"] = [
                {"type": "range", "options": {"from": over[0], "to": 1e15, "result": result}}
            ]
        self.add(
            w,
            4,
            {
                "type": "stat",
                "title": title,
                "datasource": ds,
                # Instant: a range query would also show series that ended (e.g. after a relabel).
                "targets": self.targets(ds, queries, instant=True),
                "options": {
                    "reduceOptions": {"calcs": ["lastNotNull"]},
                    "textMode": "value_and_name" if queries[0][0] else "auto",
                    "colorMode": "background" if len(steps) > 2 or up else "value",
                    "graphMode": "none",
                },
                "fieldConfig": {"defaults": defaults, "overrides": []},
            },
        )

    def chart(self, title, queries, unit="short", w=8, ds=VM, top=None, bars=False):
        custom = {"fillOpacity": 80 if bars else 10, "showPoints": "never"}
        if bars:
            custom.update(drawStyle="bars", stacking={"mode": "normal"})
        self.add(
            w,
            8,
            {
                "type": "timeseries",
                "title": title,
                "datasource": ds,
                "targets": self.targets(ds, queries),
                "options": {"tooltip": {"mode": "multi"}, "legend": {"displayMode": "list"}},
                "fieldConfig": {
                    "defaults": {
                        "unit": unit,
                        "min": 0,
                        **({"max": top} if top else {}),
                        "custom": custom,
                    },
                    "overrides": [],
                },
            },
        )

    def logs(self, title, expr, h=8, w=24):
        self.add(
            w,
            h,
            {
                "type": "logs",
                "title": title,
                "datasource": LOKI,
                "targets": self.targets(LOKI, [("", expr)]),
                "options": {"showTime": True, "sortOrder": "Descending", "wrapLogMessage": True},
            },
        )

    def choice(self, name, label, options):
        """options: [(text, value)], the first is the default."""
        opts = [{"text": t, "value": v, "selected": i == 0} for i, (t, v) in enumerate(options)]
        self.doc["templating"]["list"].append(
            {
                "name": name,
                "label": label,
                "type": "custom",
                "query": ",".join(f"{t} : {v}" for t, v in options),
                "current": opts[0],
                "options": opts,
            }
        )

    def json(self):
        return json.dumps({**self.doc, "panels": self.panels}, indent=1, ensure_ascii=False) + "\n"


OK_BAD = [(None, GREEN), (1, RED)]
DISK = [(None, GREEN), (80, ORANGE), (85, RED)]
PG_CONN = [(None, GREEN), (70, ORANGE), (85, RED)]
PG_CACHE = [(None, RED), (90, ORANGE), (97, GREEN)]
RAM_FREE = [(None, RED), (10, ORANGE), (20, GREEN)]
REAL_FS = 'fstype!~"tmpfs|overlay|squashfs|vfat|devtmpfs"'
NIC = 'device!~"lo|veth.*|br-.*|docker.*"'
DISKS = 'device!~"loop.*|sr.*|dm-.*"'


def health_issues(h):
    """The health job reports every 15 minutes; a plain query only looks back 5."""
    return f"last_over_time(${{NS_METRIC}}_issues{{{h}}}[20m])"


def disk_used(h):
    return (
        f'100 - 100 * node_filesystem_avail_bytes{{{h},mountpoint="/"}}'
        f' / node_filesystem_size_bytes{{{h},mountpoint="/"}}'
    )


def ram_free(h):
    return f"100 * node_memory_MemAvailable_bytes{{{h}}} / node_memory_MemTotal_bytes{{{h}}}"


def cpu(h):
    return f'100 - 100 * avg(rate(node_cpu_seconds_total{{{h},mode="idle"}}[5m]))'


def load_per_core(h):
    return f'sum(node_load1{{{h}}}) / count(node_cpu_seconds_total{{{h},mode="idle"}})'


def failed_units(h):
    return f'sum(node_systemd_unit_state{{{h},state="failed"}})'


def http_5xx(h, window):
    return f'sum(count_over_time({{app="nginx",{h}}} |~ "\\" 5[0-9][0-9] " [{window}]))'


def has_odoo(s):
    return any(a["kind"] != "service" for a in s["apps"])


def app_errors(h, window, app='=~"odoo.*"'):
    return f'sum(count_over_time({{app{app},job!="deploy",{h},level=~"error|critical"}}[{window}]))'


def days_to_full(s):
    """Linear trend of the last 7 days."""
    free = "node_filesystem_avail_bytes"
    return (
        f'max({free}{{{selector(s)},mountpoint="/"}})'
        f" / (clamp_min(-deriv({history(s, free, '7d')}), 0.001) * 86400)"
    )


def disk_forecast(s, days):
    free, size = "node_filesystem_avail_bytes", "node_filesystem_size_bytes"
    return (
        f"clamp(100 - 100 * predict_linear({history(s, free, '7d')}, {days} * 86400)"
        f' / max({size}{{{selector(s)},mountpoint="/"}}), 0, 100)'
    )


def capacity(b, s, h):
    b.row("System Overview & Capacity Forecast")
    for a in s["apps"]:
        b.stat(a["label"], app_up(a, h), up=True, w=3)
    b.stat("Nginx", f"nginx_up{{{h}}}", up=True, w=3)
    b.stat("PostgreSQL", f"min(pg_up{{{h}}})", up=True, w=3)
    for a in s["apps"]:
        if a["kind"] == "basic":
            b.stat("Active users", f"{a['prefix']}_active_websocket_connections{{{h}}}", w=3)
    b.stat(
        "Predicted days to full",
        days_to_full(s),
        "d",
        [(None, RED), (14, ORANGE), (30, GREEN)],
        w=5,
        over=(365, "Stable (> 1y)"),
    )
    b.stat("Disk free", f'node_filesystem_avail_bytes{{{h},mountpoint="/"}}', "bytes", w=4)
    b.chart(
        "Disk / forecast (7-day trend)",
        [
            ("used now", disk_used(h)),
            ("expected in 7 days", disk_forecast(s, 7)),
            ("expected in 30 days", disk_forecast(s, 30)),
        ],
        "percent",
        w=24,
        top=100,
    )


def red(b, s, h):
    b.row("RED Metrics: Traffic, Errors & Connections")
    b.chart(
        "Request rate (throughput)",
        [("requests", f"rate(nginx_http_requests_total{{{h}}}[5m])")],
        "reqps",
    )
    b.chart(
        "Error rate (5 minutes)",
        [("Odoo errors", app_errors(h, "5m"))] * has_odoo(s) + [("HTTP 5xx", http_5xx(h, "5m"))],
        ds=LOKI,
        bars=True,
    )
    b.chart(
        "Nginx connection states",
        [(k, f"nginx_connections_{k}{{{h}}}") for k in ("writing", "waiting", "reading")],
    )


def performance(b, s, h):
    b.row("Application & Database Performance")
    b.stat("PostgreSQL connections used", pg_connections(h), "percent", PG_CONN)
    b.chart(
        "PostgreSQL connection states",
        [("{{state}}", f'sum by (state) (pg_stat_activity_count{{{h},state!="disabled"}})')],
    )
    b.stat("Buffer cache hit ratio", pg_cache(h), "percent", PG_CACHE)
    for a in s["apps"]:
        if a["kind"] == "basic":
            b.chart(
                f"{a['label']} memory",
                [("RSS", f"{a['prefix']}_workers_memory_rss_bytes{{{h}}}")],
                "bytes",
            )


def app_up(a, h):
    if a["kind"] == "service":
        return f'node_systemd_unit_state{{{h},name="{a["unit"]}",state="active"}}'
    return f"{a['prefix']}_service_{'up' if a['kind'] == 'basic' else 'active'}{{{h}}}"


def pg_connections(h):
    return (
        f"100 * max(sum by (job) (pg_stat_activity_count{{{h}}})"
        f" / sum by (job) (pg_settings_max_connections{{{h}}}))"
    )


def pg_cache(h):
    hit, read = (f"sum(rate(pg_stat_database_blks_{k}{{{h}}}[1h]))" for k in ("hit", "read"))
    return f"100 * {hit} / ({hit} + {read})"


def server(s, uid, tags):
    h, b = selector(s), Board(uid, f"{s['name']} · Server", tags)
    capacity(b, s, h)
    red(b, s, h)
    performance(b, s, h)
    b.row("Status")
    b.stat("Health issues", health_issues(h), steps=OK_BAD)
    b.stat("Scrape targets down", f"count(up{{{h}}} == 0) or vector(0)", steps=OK_BAD)
    b.stat("Failed systemd units", failed_units(h), steps=OK_BAD)
    b.stat("Disk / used", disk_used(h), "percent", DISK)
    b.stat("Memory available", ram_free(h), "percent", RAM_FREE)
    b.stat("Uptime", f"node_time_seconds{{{h}}} - node_boot_time_seconds{{{h}}}", "s")
    b.row("CPU and memory")
    b.chart(
        "CPU usage by mode",
        [
            (
                "{{mode}}",
                f'100 * sum by (mode) (rate(node_cpu_seconds_total{{{h},mode!="idle"}}[5m]))'
                f' / scalar(count(node_cpu_seconds_total{{{h},mode="idle"}}))',
            )
        ],
        "percent",
    )
    mem = f"node_memory_MemTotal_bytes{{{h}}}"
    b.chart(
        "Memory",
        [
            ("used", f"{mem} - node_memory_MemAvailable_bytes{{{h}}}"),
            ("total", mem),
            (
                "swap used",
                f"node_memory_SwapTotal_bytes{{{h}}} - node_memory_SwapFree_bytes{{{h}}}",
            ),
        ],
        "bytes",
    )
    b.chart(
        "System load",
        [(f"{n}m", f"node_load{n}{{{h}}}") for n in (1, 5, 15)]
        + [("cores", f'count(node_cpu_seconds_total{{{h},mode="idle"}})')],
    )
    b.chart(
        "Pressure (time tasks waited)",
        [
            (r, f"100 * rate(node_pressure_{r}_waiting_seconds_total{{{h}}}[5m])")
            for r in ("cpu", "memory", "io")
        ],
        "percent",
    )
    b.chart(
        "Processes",
        [("running", f"node_procs_running{{{h}}}"), ("blocked", f"node_procs_blocked{{{h}}}")],
    )
    b.chart("OOM kills", [("kills", f"increase(node_vmstat_oom_kill{{{h}}}[5m])")], bars=True)
    b.row("Disk and network")
    b.chart(
        "Disk space used",
        [
            (
                "{{mountpoint}}",
                f"100 - 100 * node_filesystem_avail_bytes{{{h},{REAL_FS}}}"
                f" / node_filesystem_size_bytes{{{h},{REAL_FS}}}",
            )
        ],
        "percent",
        top=100,
    )
    b.chart(
        "Disk throughput",
        [
            (f"{{{{device}}}} {op}", f"rate(node_disk_{m}_bytes_total{{{h},{DISKS}}}[5m])")
            for op, m in (("read", "read"), ("write", "written"))
        ],
        "Bps",
    )
    b.chart(
        "Disk busy",
        [("{{device}}", f"100 * rate(node_disk_io_time_seconds_total{{{h},{DISKS}}}[5m])")],
        "percent",
    )
    b.chart(
        "Network traffic",
        [
            (f"{{{{device}}}} {d}", f"8 * rate(node_network_{d}_bytes_total{{{h},{NIC}}}[5m])")
            for d in ("receive", "transmit")
        ],
        "bps",
    )
    b.chart(
        "Network errors and drops",
        [
            (f"{{{{device}}}} {d} {k}", f"rate(node_network_{d}_{k}_total{{{h},{NIC}}}[5m])")
            for d in ("receive", "transmit")
            for k in ("errs", "drop")
        ],
    )
    b.chart(
        "Inodes used",
        [
            (
                "/",
                f'100 - 100 * node_filesystem_files_free{{{h},mountpoint="/"}}'
                f' / node_filesystem_files{{{h},mountpoint="/"}}',
            )
        ],
        "percent",
        top=100,
    )
    b.row("Services")
    b.chart(
        "Failed systemd units",
        [("{{name}}", f'node_systemd_unit_state{{{h},state="failed"}} == 1')],
        w=12,
    )
    b.chart("Scrape targets (1 = up)", [("{{job}}", f"up{{{h}}}")], w=12, top=1)
    return b


def apps(s, uid, tags):
    h, b = selector(s), Board(uid, f"{s['name']} · Applications & PostgreSQL", tags)
    for a in s["apps"]:
        b.row(a["label"])
        if a["kind"] == "service":
            b.stat("Service", app_up(a, h), up=True)
            b.chart("Service (1 = up)", [(a["unit"], app_up(a, h))], w=20, top=1)
            continue
        p = a["prefix"]
        if a["kind"] == "basic":
            b.stat("Service", app_up(a, h), up=True)
            b.stat("Live users (WebSocket)", f"{p}_active_websocket_connections{{{h}}}")
            b.stat("HTTP connections", f"{p}_active_http_connections{{{h}}}")
            b.stat("Processes running", f"{p}_workers_running_count{{{h}}}")
            b.stat("Memory", f"{p}_workers_memory_rss_bytes{{{h}}}", "bytes")
            b.stat("Filestore", f"{p}_filestore_size_bytes{{{h}}}", "bytes")
            b.chart(
                "Connections",
                [
                    ("WebSocket", f"{p}_active_websocket_connections{{{h}}}"),
                    ("HTTP", f"{p}_active_http_connections{{{h}}}"),
                ],
            )
            b.chart(
                "Memory of Odoo processes",
                [("RSS", f"{p}_workers_memory_rss_bytes{{{h}}}")],
                "bytes",
            )
        else:
            b.stat("Service", app_up(a, h), up=True)
            b.stat("Requests, last 5m", f"sum({p}_http_requests_last_5m{{{h}}})")
            b.stat("Processes", f"{p}_process_count{{{h}}}")
            b.stat("Memory", f"{p}_process_rss_bytes_sum{{{h}}}", "bytes")
            b.stat("Failed logins, last 5m", f"{p}_login_failed_last_5m{{{h}}}")
            b.stat(
                "Backup age",
                f"time() - min({p}_backup_last_timestamp_seconds{{{h}}})",
                "s",
                [(None, GREEN), (93600, RED)],
            )
            b.chart("Requests in 5 minutes", [("{{class}}", f"{p}_http_requests_last_5m{{{h}}}")])
            b.chart(
                "Memory of Odoo processes", [("RSS", f"{p}_process_rss_bytes_sum{{{h}}}")], "bytes"
            )
        b.chart(
            "Odoo errors in 5 minutes",
            [("errors", app_errors(h, "5m", f'="{p}"'))],
            ds=LOKI,
            bars=True,
        )
    b.row("Nginx")
    b.stat("Nginx", f"nginx_up{{{h}}}", up=True, w=8)
    b.stat("Active connections", f"nginx_connections_active{{{h}}}", w=8)
    b.stat(
        "5xx, last hour",
        http_5xx(h, "1h"),
        steps=[(None, GREEN), (20, ORANGE), (100, RED)],
        ds=LOKI,
        none="0",
        w=8,
    )
    b.chart(
        "Requests per second",
        [("requests", f"rate(nginx_http_requests_total{{{h}}}[5m])")],
        "reqps",
        w=8,
    )
    b.chart("5xx responses in 5 minutes", [("5xx", http_5xx(h, "5m"))], ds=LOKI, bars=True, w=8)
    b.chart(
        "Connection states",
        [(k, f"nginx_connections_{k}{{{h}}}") for k in ("reading", "writing", "waiting")],
        w=8,
    )
    b.row("PostgreSQL")
    b.stat("PostgreSQL", f"min(pg_up{{{h}}})", up=True)
    b.stat(
        "Connections used",
        pg_connections(h),
        "percent",
        PG_CONN,
    )
    b.stat(
        "Cache hit ratio",
        pg_cache(h),
        "percent",
        PG_CACHE,
    )
    b.stat(
        "Longest transaction",
        f"max(pg_stat_activity_max_tx_duration{{{h}}})",
        "s",
        [(None, GREEN), (300, ORANGE), (1800, RED)],
    )
    b.stat(
        "Deadlocks, last 24h",
        f"sum(increase(pg_stat_database_deadlocks{{{h}}}[24h]))",
        steps=OK_BAD,
    )
    b.stat("Database size", f"sum(pg_database_size_bytes{{{h}}})", "bytes")
    b.chart(
        "Connections by state",
        [("{{job}} {{state}}", f"sum by (job, state) (pg_stat_activity_count{{{h}}})")],
    )
    db = 'datname!~"template.*|postgres|"'
    b.chart(
        "Transactions per second",
        [("{{datname}}", f"sum by (datname) (rate(pg_stat_database_xact_commit{{{h},{db}}}[5m]))")],
    )
    b.chart(
        "Rows written per second",
        [
            (k, f"sum(rate(pg_stat_database_tup_{k}{{{h}}}[5m]))")
            for k in ("inserted", "updated", "deleted")
        ],
    )
    b.chart(
        "Database size", [("{{datname}}", f"pg_database_size_bytes{{{h},{db}}}")], "bytes", w=12
    )
    b.chart(
        "Temporary files written",
        [("{{datname}}", f"rate(pg_stat_database_temp_bytes{{{h},{db}}}[5m])")],
        "Bps",
        w=12,
    )
    return b


def logs(s, uid, tags):
    h, b = selector(s), Board(uid, f"{s['name']} · Logs", tags, "now-1h")
    b.choice(
        "app",
        "Application",
        [
            ("All", ".+"),
            *[("Odoo", "odoo.*")] * has_odoo(s),
            ("PostgreSQL", "postgresql"),
            ("Nginx", "nginx"),
        ],
    )
    b.choice(
        "match",
        "Show",
        [
            ("Errors", "(?i)(error|critical|fatal|panic|traceback)"),
            ("Warnings", "(?i)warn"),
            ("Everything", ".*"),
        ],
    )
    base = f'{{app=~"$app",{h}}}'
    b.chart(
        "Log lines by application",
        [("{{app}}", f"sum by (app) (count_over_time({base}[5m]))")],
        ds=LOKI,
        bars=True,
        w=12,
    )
    b.chart(
        "Matching lines by application",
        [("{{app}}", f"sum by (app) (count_over_time({base} |~ `$match` [5m]))")],
        ds=LOKI,
        bars=True,
        w=12,
    )
    b.logs("Logs", f"{base} |~ `$match`", h=22)
    return b


def overview(all_servers, uid, tags):
    b = Board(uid, "All Servers", tags)

    def each(fn):
        return [(s["name"], fn(selector(s))) for s in all_servers]

    b.row("Now")
    for title, fn, unit, steps in (
        ("Health issues", health_issues, "none", OK_BAD),
        (
            "Scrape targets down",
            lambda h: f"count(up{{{h}}} == 0) or (0 * count(up{{{h}}}))",
            "none",
            OK_BAD,
        ),
        ("Failed systemd units", failed_units, "none", OK_BAD),
        ("Disk / used", disk_used, "percent", DISK),
        ("Memory available", ram_free, "percent", RAM_FREE),
        ("Load per core", load_per_core, "percentunit", [(None, GREEN), (0.8, ORANGE), (1.2, RED)]),
    ):
        b.stat(title, each(fn), unit, steps, w=8)
    b.row("Trends")
    b.chart("CPU used", each(cpu), "percent", top=100)
    b.chart("Memory available", each(ram_free), "percent", top=100)
    b.chart("Disk / used", each(disk_used), "percent", top=100)
    odoo = [(s["name"], app_errors(selector(s), "5m")) for s in all_servers if has_odoo(s)]
    if odoo:
        b.chart("Odoo errors in 5 minutes", odoo, ds=LOKI, bars=True)
    b.chart("5xx responses in 5 minutes", each(lambda h: http_5xx(h, "5m")), ds=LOKI, bars=True)
    b.chart("PostgreSQL connections", each(lambda h: f"sum(pg_stat_activity_count{{{h}}})"))
    b.row("Monitoring stack")
    for name, title in (
        ("grafana", "Grafana database"),
        ("victoria", "Metric targets"),
        ("loki", "Log intake, last hour"),
    ):
        b.stat(
            title, f"max(last_over_time(${{NS_METRIC}}_{name}_ok[20m])) or vector(0)", up=True, w=8
        )
    return b


def boards(c):
    """{folder/file: json}. Folder names come from the directory (foldersFromFilesStructure)."""
    out = {}
    all_servers = servers(c)
    out["Overview/all-servers.json"] = overview(
        all_servers, "${ORG_UID}server-ops", ["${NS}"]
    ).json()
    for s in all_servers:
        slug = s["name"].lower().replace(" ", "-")
        for kind, make in (("server", server), ("apps", apps), ("logs", logs)):
            uid = s["uids"].get(kind, f"${{ORG_UID}}{slug}-{kind}")
            out[f"{s['name']}/{kind}.json"] = make(s, uid, ["${NS}", slug]).json()
    return out

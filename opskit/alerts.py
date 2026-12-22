"""Build-time Grafana alert rules: neutral ones for every site plus components.monitoring.alerts."""

import re

from .config import require
from .dashboards import servers

OPS = ("gt", "lt")
FIELDS = {
    "uid",
    "title",
    "source",
    "expr",
    "op",
    "threshold",
    "for",
    "severity",
    "summary",
    "description",
}


def core(ns, mailed, hosts):
    """Failed units and health issues mail for the `mailed` hosts; any known host (hosts) mails when
    its metrics stop."""

    def either(names):
        return "|".join(re.escape(h) for h in names).replace("\\", "\\\\")

    known, loud = either(hosts), either(mailed)
    metric = ns.replace("-", "_")

    def rule(name, title, expr, op, threshold, wait, severity, summary, description):
        return {
            "uid": f"{ns}-{name}", "title": title, "source": "metrics", "expr": expr, "op": op,
            "threshold": threshold, "for": wait, "severity": severity, "summary": summary,
            "description": description,
        }  # fmt: skip

    return [
        rule("health-issues", f"{ns} health issues", f'max by (host) (last_over_time({metric}_issues{{host=~"{loud}"}}[20m]))', "gt", 0, "30m", "warning",
             f"{ns} reports problems on {{{{ $labels.host }}}}",
             f"Run `sudo {ns} status` on the host for details (services, TLS, backup, PostgreSQL, monitoring)."),
        rule("target-down", "Scrape target down", "min by (host, job, instance) (up)", "lt", 1, "5m", "warning",
             "No metrics from {{ $labels.job }} on {{ $labels.host }}",
             "{{ $labels.instance }} (job {{ $labels.job }}) has not been scraped for 5 minutes."),
        rule("remote-silent", "Remote host silent",
             f'group by (host) (max_over_time(up{{host=~"{known}"}}[1d])) unless group by (host) (up)',
             "gt", 0, "5m", "warning", "No metrics received from {{ $labels.host }}",
             "{{ $labels.host }} stopped sending metrics 5 minutes ago (host off, network, or vmagent stopped)."),
        # The health job exits 1 when it finds problems; "health issues" already reports those.
        rule("unit-failed", "systemd unit failed",
             f'max by (host, name) (node_systemd_unit_state{{state="failed",host=~"{loud}",name!="{ns}-health.service"}})',
             "gt", 0, "2m", "critical", "Unit {{ $labels.name }} failed on {{ $labels.host }}",
             "Run `systemctl status {{ $labels.name }}` on the host."),
        # Without this collector every systemd alert is silent, because missing data counts as OK.
        rule("systemd-metrics-missing", "systemd metrics missing",
             'min by (host) (node_scrape_collector_success{collector="systemd"})', "lt", 1, "10m", "critical",
             "node_exporter cannot read systemd on {{ $labels.host }}",
             "Service-down alerts do not work until this is fixed. See `docker logs node-exporter`."),
    ]  # fmt: skip


def expression(ref, kind, **model):
    return {
        "refId": ref,
        "relativeTimeRange": {"from": 600, "to": 0},
        "datasourceUid": "__expr__",
        "model": {
            "type": kind,
            "refId": ref,
            "datasource": {"type": "__expr__", "uid": "__expr__"},
            **model,
        },
    }


def render(r, receiver, loki_uid):
    require(isinstance(r, dict) and set(r) == FIELDS, f"alerts: need exactly {sorted(FIELDS)}")
    require(
        re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", r["uid"])
        and r["source"] in ("metrics", "logs")
        and r["op"] in OPS
        and type(r["threshold"]) in (int, float)
        and re.fullmatch(r"\d+[smh]", r["for"])
        and r["severity"] in ("warning", "critical")
        and all(isinstance(r[k], str) and r[k] for k in ("title", "expr", "summary"))
        and "$" not in r["title"] + r["expr"],  # Grafana would expand it as a variable
        f"invalid alert: {r['uid']}",
    )
    require(r["source"] == "metrics" or loki_uid, "log alerts need loki_uid")
    logs = r["source"] == "logs"
    query = {"expr": r["expr"], "instant": True, "refId": "A"}
    return {
        "uid": r["uid"],
        "title": r["title"],
        "condition": "C",
        "data": [
            {
                "refId": "A",
                "relativeTimeRange": {"from": 600, "to": 0},
                "datasourceUid": loki_uid if logs else "${DS_VM}",
                "model": {**query, "queryType": "instant"} if logs else query,
            },
            expression("B", "reduce", expression="A", reducer="last"),
            expression("C", "threshold", expression="B",
                       conditions=[{"evaluator": {"type": r["op"], "params": [r["threshold"]]}}]),
        ],
        "noDataState": "OK",
        "execErrState": "Error",
        "for": r["for"],
        "annotations": {"summary": r["summary"], "description": r["description"]},
        "labels": {"severity": r["severity"]},
        **({"notification_settings": {"receiver": receiver}} if receiver else {}),
    }  # fmt: skip


def document(c):
    m = c["components"]["monitoring"]
    require(re.fullmatch(r"[A-Za-z0-9 _-]*", m["alert_receiver"]), "invalid alert_receiver")
    known = servers(c)
    rules = [
        render(r, m["alert_receiver"], m["loki_uid"])
        for r in core(
            c["namespace"],
            [s["host"] for s in known if s["mail"]],
            [s["host"] for s in known],
        )
        + m["alerts"]
    ]
    uids = [r["uid"] for r in rules]
    require(len(set(uids)) == len(uids), "duplicate alert uid")
    return {
        "apiVersion": 1,
        "groups": [
            {
                "orgId": 1,
                "name": c["namespace"],
                "folder": "Alerts",
                "interval": "1m",
                "rules": rules,
            }
        ],
    }

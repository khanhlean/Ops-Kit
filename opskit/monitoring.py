"""Local aggregate probes. Never request log lines or export labels from workloads."""

import json
from http.client import HTTPException
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener


def request(port, path, body=None):
    url = f"http://127.0.0.1:{port}{path}"
    req = Request(url, data=body, headers={"Content-Type": "text/plain"})
    with build_opener(ProxyHandler({})).open(req, timeout=6) as res:
        return json.load(res) if body is None else None


def query(port, path, expr):
    data = request(port, path + "?" + urlencode({"query": expr}))
    if data["status"] != "success":
        raise ValueError("query failed")
    return [float(row["value"][1]) for row in data["data"]["result"]]


VMAGENT = 8429  # accepts the same import path and forwards to the central stack


def probes(cfg, host):
    selector = f'{{job="{cfg["loki_job"]}"}}' if cfg["loki_job"] else '{job=~".+"}'
    checks = {
        "grafana": lambda port: request(port, "/api/health")["database"] == "ok",
        "victoria": lambda port: query(port, "/api/v1/query", f'min(up{{host="{host}"}})') == [1],
        "loki": lambda port: (
            sum(query(port, "/loki/api/v1/query", f"sum(count_over_time({selector}[1h]))")) > 0
        ),
    }
    results = {}
    for name, probe in checks.items():
        if cfg[name]:
            try:
                results[name] = int(probe(cfg[name]))
            except (URLError, OSError, HTTPException, KeyError, ValueError, TypeError, IndexError):
                results[name] = 0
    return results


def metrics(r, ns):
    values = {
        "disk_percent": r["disk"],
        "inode_percent": r["inode"],
        "memory_available_percent": r["memory_available"],
        "issues": len(r["issues"]),
    }
    values.update({key + "_ok": value for key, value in r.get("probes", {}).items()})
    return "".join(
        f'{ns.replace("-", "_")}_{key}{{host="{r["host"]}"}} {value}\n'
        for key, value in values.items()
    )


def publish(cfg, r, ns):
    if cfg["publish"]:
        request(cfg["victoria"] or VMAGENT, "/api/v1/import/prometheus", metrics(r, ns).encode())

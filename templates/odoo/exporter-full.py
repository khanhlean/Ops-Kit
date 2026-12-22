#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Full Prometheus exporter for one Odoo (@@host@@).

Standard library only, listens on 127.0.0.1, no database connection and no credentials.
Measures HTTP health per layer (Odoo, gevent/websocket, nginx on loopback, public URL), processes and memory,
systemd, backups, TLS expiry, errors / failed logins / HTTP codes in the Odoo log, disk.
Try once: python3 @@prefix@@-exporter.py --test
"""
import calendar
import http.client
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN = ("127.0.0.1", @@port@@)
ROOT = "@@odoo_root@@"
ODOO_LOG = ROOT + "/logs/odoo.log"
BACKUP_DIR = ROOT + "/backups"
BACKUP_LOG = ROOT + "/logs/backup.log"
HOST = "@@host@@"
ODOO_HTTP = ("127.0.0.1", @@http_port@@)
ODOO_GEVENT = ("127.0.0.1", @@websocket_port@@)
NGINX_TLS = ("127.0.0.1", 443)
UNIT = "@@unit@@"
MARK = "@@odoo_bin@@"
DB_PREFIX = "@@db_prefix@@"
WINDOW = 300                       # seconds of log counted
LOG_TAIL_BYTES = 3 * 1024 * 1024   # read at most the last 3 MB of odoo.log

_lock = threading.Lock()
_cache = {}                        # name -> (time, value, ok)
_errors = {}                       # name -> error count


def cached(name, ttl, fn):
    now = time.time()
    hit = _cache.get(name)
    if hit and now - hit[0] < ttl:
        return hit[1], hit[2]
    try:
        val, ok = fn(), 1
    except Exception as exc:       # one broken check must not break the scrape
        val, ok = None, 0
        _errors[name] = _errors.get(name, 0) + 1
        sys.stderr.write("check %s failed: %r\n" % (name, exc))
    _cache[name] = (now, val, ok)
    return val, ok


# ----- checks -----------------------------------------------------------------------------
def probe_http(addr, path, want):
    t = time.time()
    try:
        c = http.client.HTTPConnection(addr[0], addr[1], timeout=5)
        c.request("GET", path, headers={"Host": HOST, "User-Agent": "@@prefix@@-exporter"})
        r = c.getresponse()
        body = r.read(300)
        code = r.status
        c.close()
    except Exception:
        return {"up": 0, "code": 0, "sec": time.time() - t}
    return {"up": 1 if want(code, body) else 0, "code": code, "sec": time.time() - t}


def probe_https_loopback():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    t = time.time()
    try:
        with socket.create_connection(NGINX_TLS, timeout=5) as s:
            with ctx.wrap_socket(s, server_hostname=HOST) as ss:
                ss.sendall(("GET /web/health HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n"
                            "User-Agent: @@prefix@@-exporter\r\n\r\n" % HOST).encode())
                data = b""
                while len(data) < 2048:
                    chunk = ss.recv(2048)
                    if not chunk:
                        break
                    data += chunk
        code = int(data.split(b" ", 2)[1])
        return {"up": 1 if code == 200 and b"pass" in data else 0, "code": code, "sec": time.time() - t}
    except Exception:
        return {"up": 0, "code": 0, "sec": time.time() - t}


def probe_public():
    t = time.time()
    try:
        c = http.client.HTTPSConnection(HOST, 443, timeout=10, context=ssl.create_default_context())
        c.request("GET", "/web/health", headers={"User-Agent": "@@prefix@@-exporter"})
        r = c.getresponse()
        body = r.read(300)
        code = r.status
        c.close()
        return {"up": 1 if code == 200 and b"pass" in body else 0, "code": code, "sec": time.time() - t}
    except Exception:
        return {"up": 0, "code": 0, "sec": time.time() - t}


def tls_expiry():
    p1 = subprocess.run(["openssl", "s_client", "-connect", "%s:%d" % NGINX_TLS, "-servername", HOST],
                        input=b"", capture_output=True, timeout=10)
    p2 = subprocess.run(["openssl", "x509", "-noout", "-enddate"], input=p1.stdout, capture_output=True, timeout=5)
    m = re.search(rb"notAfter=(.*)", p2.stdout)
    return calendar.timegm(time.strptime(m.group(1).decode().strip(), "%b %d %H:%M:%S %Y GMT"))


def procs():
    out = subprocess.run(["ps", "-eo", "pid=,ppid=,rss=,etimes=,args="], capture_output=True, text=True, timeout=5).stdout
    rows = []
    for ln in out.splitlines():
        p = ln.split(None, 4)
        if len(p) == 5 and MARK in p[4]:
            rows.append((int(p[2]) * 1024, int(p[3]), " gevent" in p[4]))
    return {"count": len(rows), "gevent": sum(1 for r in rows if r[2]),
            "rss_sum": sum(r[0] for r in rows), "rss_max": max([r[0] for r in rows] or [0]),
            "uptime": max([r[1] for r in rows] or [0])}


def systemd():
    out = subprocess.run(["systemctl", "show", UNIT, "-p", "ActiveState", "-p", "SubState", "-p", "NRestarts"],
                         capture_output=True, text=True, timeout=5).stdout
    kv = dict(l.split("=", 1) for l in out.splitlines() if "=" in l)
    return {"active": 1 if kv.get("ActiveState") == "active" and kv.get("SubState") == "running" else 0,
            "restarts": int(kv.get("NRestarts", "0") or 0)}


def backups():
    dumps, stores = [], []
    for f in os.listdir(BACKUP_DIR):
        if not f.startswith(DB_PREFIX):
            continue
        st = os.stat(os.path.join(BACKUP_DIR, f))
        if f.endswith(".dump"):
            dumps.append((st.st_mtime, st.st_size))
        elif f.endswith("_filestore.tar.gz"):
            stores.append((st.st_mtime, st.st_size))
    res = {"dump_n": len(dumps), "fs_n": len(stores),
           "dump_ts": max([d[0] for d in dumps] or [0]), "fs_ts": max([d[0] for d in stores] or [0]),
           "dump_size": 0, "fs_size": 0, "log_ok": -1, "log_ts": 0}
    if dumps:
        res["dump_size"] = max(dumps)[1]
    if stores:
        res["fs_size"] = max(stores)[1]
    try:
        last = [l for l in open(BACKUP_LOG, encoding="utf-8", errors="replace").read().splitlines() if l.strip()][-1]
        m = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) UTC (\S+)", last)
        if m:
            res["log_ts"] = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
            res["log_ok"] = 1 if m.group(2).startswith("OK") else 0
    except Exception:
        pass
    return res


LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ \d+ (\w+) \S+ (\S+): (.*)$")
HTTPL = re.compile(r'"(?:GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH) (\S+) HTTP/[\d.]+" (\d{3}) ')


def logs():
    size = os.path.getsize(ODOO_LOG)
    with open(ODOO_LOG, "rb") as f:
        f.seek(max(0, size - LOG_TAIL_BYTES))
        text = f.read().decode("utf-8", "replace")
    cutoff = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - WINDOW))
    lv = {"WARNING": 0, "ERROR": 0, "CRITICAL": 0}
    http_c = {"1xx": 0, "2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
    login_failed = ws_bad = 0
    for ln in text.splitlines():
        m = LINE.match(ln)
        if not m or m.group(1) < cutoff:
            continue
        level, logger, msg = m.group(2), m.group(3), m.group(4)
        if logger.endswith("bus.websocket") and msg.startswith("400 Bad Request"):
            ws_bad += 1                       # bots and scanners: not a system error
            continue
        if level in lv:
            lv[level] += 1
        if "Login failed for login:" in msg:
            login_failed += 1
        h = HTTPL.search(msg)
        if h and not h.group(1).startswith("/web/health"):
            http_c[h.group(2)[0] + "xx"] += 1
    return {"levels": lv, "http": http_c, "login_failed": login_failed, "ws_bad": ws_bad}


def disk():
    st = os.statvfs(ROOT)
    return {"free": st.f_bavail * st.f_frsize, "total": st.f_blocks * st.f_frsize}


# ----- output ------------------------------------------------------------------------------
class Out:
    def __init__(self):
        self.lines, self.seen = [], set()

    def m(self, name, helptext, typ, value, labels=None):
        if name not in self.seen:
            self.lines.append("# HELP %s %s" % (name, helptext))
            self.lines.append("# TYPE %s %s" % (name, typ))
            self.seen.add(name)
        lab = ""
        if labels:
            lab = "{%s}" % ",".join('%s="%s"' % (k, str(v).replace("\\", "\\\\").replace('"', '\\"')) for k, v in labels.items())
        self.lines.append("%s%s %s" % (name, lab, value))


def render():
    t0 = time.time()
    o = Out()
    checks = {}
    now = time.time()

    probes = {
        "odoo_http": cached("odoo_http", 10, lambda: probe_http(ODOO_HTTP, "/web/health", lambda c, b: c == 200 and b"pass" in b)),
        "odoo_gevent": cached("odoo_gevent", 10, lambda: probe_http(ODOO_GEVENT, "/websocket", lambda c, b: c in (400, 426))),
        "nginx_loopback": cached("nginx_loopback", 30, probe_https_loopback),
        "public": cached("public", 60, probe_public),
    }
    for name, (v, ok) in probes.items():
        checks[name] = ok
        if v:
            o.m("@@prefix@@_probe_up", "1 if the HTTP probe succeeded", "gauge", v["up"], {"target": name})
    for name, (v, ok) in probes.items():
        if v:
            o.m("@@prefix@@_probe_http_status_code", "HTTP status of the last probe (0 = no connection)", "gauge", v["code"], {"target": name})
    for name, (v, ok) in probes.items():
        if v:
            o.m("@@prefix@@_probe_duration_seconds", "HTTP probe duration", "gauge", "%.4f" % v["sec"], {"target": name})

    v, ok = cached("tls", 3600, tls_expiry)
    checks["tls"] = ok
    if v:
        o.m("@@prefix@@_tls_cert_expiry_timestamp_seconds", "TLS certificate expiry of the vhost (through nginx on loopback)", "gauge", v, {"host": HOST})
        o.m("@@prefix@@_tls_cert_days_left", "Days left on the TLS certificate", "gauge", "%.2f" % ((v - now) / 86400.0), {"host": HOST})

    v, ok = cached("procs", 15, procs)
    checks["procs"] = ok
    if v:
        o.m("@@prefix@@_process_count", "Odoo processes (master, workers, cron, gevent)", "gauge", v["count"])
        o.m("@@prefix@@_process_gevent_count", "gevent/websocket processes", "gauge", v["gevent"])
        o.m("@@prefix@@_process_rss_bytes_sum", "Total RSS of Odoo processes", "gauge", v["rss_sum"])
        o.m("@@prefix@@_process_rss_bytes_max", "Largest RSS of one Odoo process", "gauge", v["rss_max"])
        o.m("@@prefix@@_process_uptime_seconds", "Age of the oldest Odoo process (master)", "gauge", v["uptime"])

    v, ok = cached("systemd", 15, systemd)
    checks["systemd"] = ok
    if v:
        o.m("@@prefix@@_service_active", "1 if " + UNIT + " is running", "gauge", v["active"])
        o.m("@@prefix@@_service_restarts", "Automatic restarts by systemd (NRestarts)", "gauge", v["restarts"])

    v, ok = cached("backups", 60, backups)
    checks["backups"] = ok
    if v:
        o.m("@@prefix@@_backup_files", "Backup files present", "gauge", v["dump_n"], {"kind": "dump"})
        o.m("@@prefix@@_backup_files", "Backup files present", "gauge", v["fs_n"], {"kind": "filestore"})
        o.m("@@prefix@@_backup_last_timestamp_seconds", "Time of the newest backup file", "gauge", int(v["dump_ts"]), {"kind": "dump"})
        o.m("@@prefix@@_backup_last_timestamp_seconds", "Time of the newest backup file", "gauge", int(v["fs_ts"]), {"kind": "filestore"})
        o.m("@@prefix@@_backup_last_size_bytes", "Size of the newest backup file", "gauge", v["dump_size"], {"kind": "dump"})
        o.m("@@prefix@@_backup_last_size_bytes", "Size of the newest backup file", "gauge", v["fs_size"], {"kind": "filestore"})
        o.m("@@prefix@@_backup_job_ok", "Last line of logs/backup.log: 1 = OK, 0 = failed, -1 = unknown", "gauge", v["log_ok"])
        o.m("@@prefix@@_backup_job_last_timestamp_seconds", "Time of the last line of logs/backup.log", "gauge", v["log_ts"])

    v, ok = cached("logs", 30, logs)
    checks["logs"] = ok
    if v:
        for lvl, n in v["levels"].items():
            o.m("@@prefix@@_log_lines_last_5m", "Log lines per level in the last 5 minutes", "gauge", n, {"level": lvl})
        for cls, n in v["http"].items():
            o.m("@@prefix@@_http_requests_last_5m", "HTTP requests (without /web/health) per status class in the last 5 minutes", "gauge", n, {"class": cls})
        o.m("@@prefix@@_login_failed_last_5m", "Failed logins in the last 5 minutes", "gauge", v["login_failed"])
        o.m("@@prefix@@_websocket_bad_handshake_last_5m", "Rejected websocket handshakes (400) in the last 5 minutes", "gauge", v["ws_bad"])

    v, ok = cached("disk", 60, disk)
    checks["disk"] = ok
    if v:
        o.m("@@prefix@@_disk_free_bytes", "Free space on the project disk", "gauge", v["free"])
        o.m("@@prefix@@_disk_total_bytes", "Size of the project disk", "gauge", v["total"])

    for name, ok in sorted(checks.items()):
        o.m("@@prefix@@_exporter_check_success", "1 if the check ran (not its result)", "gauge", ok, {"check": name})
    for name, n in sorted(_errors.items()):
        o.m("@@prefix@@_exporter_check_errors_total", "Check errors since the exporter started", "counter", n, {"check": name})
    o.m("@@prefix@@_exporter_collect_duration_seconds", "Time to build this scrape", "gauge", "%.4f" % (time.time() - t0))
    return "\n".join(o.lines) + "\n"


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0] == "/metrics":
            with _lock:
                body = render().encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
        else:
            body = b"@@prefix@@-exporter: /metrics\n"
            self.send_response(200 if self.path == "/" else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    if "--test" in sys.argv:
        sys.stdout.write(render())
        sys.exit(0)
    srv = ThreadingHTTPServer(LISTEN, H)
    srv.daemon_threads = True
    srv.serve_forever()

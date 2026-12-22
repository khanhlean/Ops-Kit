#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Basic Prometheus exporter for one Odoo (@@prefix@@), on 127.0.0.1:@@port@@:
state of @@unit@@, WebSocket connections (live users/tabs), HTTP connections,
workers and their memory, filestore size (cached for 10 minutes).
"""
import os
import subprocess
import sys
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LISTEN = ("127.0.0.1", @@port@@)
FILESTORE_DIR = "@@filestore@@"

_cache = {}
_lock = threading.Lock()

def get_filestore_size():
    now = time.time()
    if "filestore" in _cache and now - _cache["filestore"]["time"] < 600:
        return _cache["filestore"]["val"]
    total = 0
    try:
        if os.path.exists(FILESTORE_DIR):
            for root, dirs, files in os.walk(FILESTORE_DIR):
                for f in files:
                    fp = os.path.join(root, f)
                    try:
                        total += os.path.getsize(fp)
                    except:
                        pass
    except:
        pass
    _cache["filestore"] = {"time": now, "val": total}
    return total

def render():
    t0 = time.time()
    lines = []
    
    def m(name, help_text, type_str, val, labels=None):
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {type_str}")
        lbl_str = ""
        if labels:
            items = ['%s="%s"' % (k, str(v).replace('"', '\\"')) for k, v in labels.items()]
            lbl_str = "{" + ",".join(items) + "}"
        lines.append(f"{name}{lbl_str} {val}")

    # 1. Service Up
    res = subprocess.run(["systemctl", "is-active", "@@unit@@"], stdout=subprocess.PIPE, text=True)
    is_up = 1 if res.stdout.strip() == "active" else 0
    m("@@prefix@@_service_up", "1 if @@unit@@ is active", "gauge", is_up)

    # 2. Connections
    p_ws = subprocess.run(["ss", "-tn", "state", "established", "sport", "=", ":@@websocket_port@@"], stdout=subprocess.PIPE, text=True)
    ws_conns = max(0, len(p_ws.stdout.strip().split("\n")) - 1) if p_ws.stdout.strip() else 0
    m("@@prefix@@_active_websocket_connections", "Live WebSocket connections (open tabs)", "gauge", ws_conns)

    p_http = subprocess.run(["ss", "-tn", "state", "established", "sport", "=", ":@@http_port@@"], stdout=subprocess.PIPE, text=True)
    http_conns = max(0, len(p_http.stdout.strip().split("\n")) - 1) if p_http.stdout.strip() else 0
    m("@@prefix@@_active_http_connections", "Open HTTP connections to the Odoo backend", "gauge", http_conns)

    # 3. Workers & Memory
    # Python processes only: skip `docker run` and docker-init when Odoo runs in a container
    p_pgrep = subprocess.run(["pgrep", "-f", r"^\S*python\S* @@odoo_bin@@"], stdout=subprocess.PIPE, text=True)
    pids = [int(p) for p in p_pgrep.stdout.strip().split() if p.isdigit()]
    workers_count = len(pids)
    m("@@prefix@@_workers_running_count", "Running odoo-bin processes of @@label@@", "gauge", workers_count)
    m("@@prefix@@_workers_configured_count", "HTTP workers configured in odoo.conf", "gauge", @@workers@@)

    total_rss = 0
    for pid in pids:
        try:
            with open(f"/proc/{pid}/statm") as f:
                rss_pages = int(f.read().split()[1])
                total_rss += rss_pages * os.sysconf("SC_PAGE_SIZE")
        except:
            pass
    m("@@prefix@@_workers_memory_rss_bytes", "Total RSS of the Odoo processes", "gauge", total_rss)

    # 4. Filestore size
    fs_bytes = get_filestore_size()
    m("@@prefix@@_filestore_size_bytes", "Filestore size of @@label@@", "gauge", fs_bytes)

    duration = time.time() - t0
    m("@@prefix@@_exporter_duration_seconds", "Scrape duration of @@prefix@@-exporter", "gauge", f"{duration:.4f}")

    return "\n".join(lines) + "\n"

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

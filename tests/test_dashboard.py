import json
import re
import unittest
from pathlib import Path

import yaml

from opskit import alerts, dashboards
from opskit.components import render
from opskit.config import load
from opskit.monitoring import metrics

SITE = Path("config/sites/example-odoo")
TREE = "/etc/acme/monitoring/grafana/dashboards/tree/"


def exprs(board):
    return [t["expr"] for p in board["panels"] for t in p.get("targets", [])]


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.config = load(SITE, "production")
        self.files = render(self.config)["files"]
        self.boards = {
            p[len(TREE) :]: json.loads(f["content"])
            for p, f in self.files.items()
            if p.startswith(TREE)
        }

    def test_one_folder_per_server_with_the_same_charts(self):
        self.assertEqual(
            {p.split("/")[0] for p in self.boards}, {"Overview", "Production", "Staging"}
        )

        def titles(server, kind):
            return [p["title"] for p in self.boards[f"{server}/{kind}.json"]["panels"]]

        # The legacy app only exists on Production.
        shared = [t for t in titles("Production", "server") if t != "Odoo legacy"]
        self.assertEqual(shared, titles("Staging", "server"))
        self.assertEqual(titles("Production", "logs"), titles("Staging", "logs"))
        self.assertLessEqual(set(titles("Staging", "apps")), set(titles("Production", "apps")))

    def test_owner_rows_stay_on_top_of_the_server_board(self):
        for server in ("Production", "Staging"):
            panels = self.boards[f"{server}/server.json"]["panels"]
            rows = [p["title"] for p in panels if p["type"] == "row"]
            self.assertEqual(
                rows[:3],
                [
                    "System Overview & Capacity Forecast",
                    "RED Metrics: Traffic, Errors & Connections",
                    "Application & Database Performance",
                ],
            )
            self.assertIn("Predicted days to full", [p["title"] for p in panels])

    def test_apps_shown_and_hidden(self):
        b = json.dumps(self.boards, ensure_ascii=False)
        self.assertIn("odoo-legacy.service", b)
        for path in ("Production/server.json", "Production/apps.json", "Production/logs.json"):
            for e in exprs(self.boards[path]):
                if "[7d:30m]" not in e:
                    self.assertEqual(e.count("host="), e.count('app!="demo"'), e)

    def test_uids_and_panel_ids_unique(self):
        uids = [b["uid"] for b in self.boards.values()]
        self.assertEqual(len(set(uids)), len(uids))
        for b in self.boards.values():
            ids = [p["id"] for p in b["panels"]]
            self.assertEqual(len(set(ids)), len(ids))

    def test_no_query_mixes_servers(self):
        """Both hosts scrape 127.0.0.1:9100, so every selector on a server board names its host."""
        for path, b in self.boards.items():
            if path.startswith("Overview/"):
                continue
            other = "production" if path.startswith("Staging") else "staging"
            for e in exprs(b):
                with self.subTest(path=path, expr=e):
                    selectors = e.count("{")
                    self.assertGreater(selectors, 0)
                    self.assertEqual(e.count("host="), selectors)
                    self.assertNotIn(other, e)

    def test_panels_do_not_overlap(self):
        for path, b in self.boards.items():
            seen = set()
            for p in b["panels"]:
                g = p["gridPos"]
                self.assertLessEqual(g["x"] + g["w"], 24, path)
                cells = {
                    (x, y)
                    for x in range(g["x"], g["x"] + g["w"])
                    for y in range(g["y"], g["y"] + g["h"])
                }
                self.assertFalse(cells & seen, f"{path}: {p['title']}")
                seen |= cells

    def test_grafana_text_is_english_and_filled(self):
        for p, f in self.files.items():
            if "/grafana/" in p:
                body = f["content"]
                with self.subTest(p=p):
                    self.assertNotIn("${", body)
                    self.assertFalse(
                        [ch for ch in body if "\u1ea0" <= ch <= "\u1ef9" or ch in "ăâđêôơư"]
                    )

    def test_overview_shows_every_published_probe(self):
        report = dict(
            host="production", disk=1, inode=1, memory_available=1, issues=[],
            probes=dict(grafana=1, victoria=1, loki=1),
        )  # fmt: skip
        published = {line.split("{")[0] for line in metrics(report, "acme-ops").splitlines()}
        shown = " ".join(exprs(self.boards["Overview/all-servers.json"]))
        for name in published:
            if name.endswith("_ok") or name.endswith("_issues"):
                self.assertIn(name, shown)

    def test_site_without_servers_gets_its_own_host(self):
        c = load(Path("config/sites/example"), "web-01")
        self.assertEqual([s["host"] for s in dashboards.servers(c)], ["web-01"])

    def test_no_odoo_charts_without_an_odoo_app(self):
        for s in self.config["components"]["monitoring"]["servers"]:
            s["apps"] = []
        self.assertNotIn("odoo", json.dumps(dashboards.boards(self.config)).lower())

    def test_bad_servers_rejected(self):
        for bad in [
            {"name": "Alerts", "host": "a"},
            {"name": "A", "host": 'a"}'},
            {"name": "A", "host": "a", "apps": [{"prefix": "x", "label": "X", "kind": "other"}]},
            {"name": "A", "host": "a", "color": "red"},
        ]:
            self.config["components"]["monitoring"]["servers"] = [bad]
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dashboards.servers(self.config)


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.config = load(SITE, "production")

    def test_all_rules_in_one_folder_with_a_receiver(self):
        doc = alerts.document(self.config)
        self.assertEqual([g["folder"] for g in doc["groups"]], ["Alerts"])
        rules = doc["groups"][0]["rules"]
        self.assertEqual(len(rules), 9)
        self.assertTrue(all(r["notification_settings"]["receiver"] == "On-call" for r in rules))

    def test_mail_text_reaches_grafana_unescaped(self):
        body = render(self.config)["files"]["/etc/acme/monitoring/grafana/alerting/acme-ops.yaml"]
        self.assertIn("{{ $labels.host }}", body["content"])
        self.assertNotIn("$$", body["content"])

    def test_systemd_alerts_have_a_working_source(self):
        """AppArmor blocked D-Bus, so service-down alerts had no data and stayed quiet."""
        compose = yaml.safe_load(
            render(self.config)["files"]["/etc/acme/monitoring/compose.yml"]["content"]
        )
        self.assertIn("apparmor=unconfined", compose["services"]["node-exporter"]["security_opt"])
        self.assertIn(
            "acme-ops-systemd-metrics-missing",
            [r["uid"] for r in alerts.core("acme-ops", ["production"], ["production"])],
        )

    def test_health_metric_survives_its_15_minute_interval(self):
        files = render(self.config)["files"]
        for p, f in files.items():
            if "/grafana/" in p:
                for m in re.finditer(r"acme_ops_\w+(\{[^}]*\})?(.{5})", f["content"]):
                    with self.subTest(p=p):
                        self.assertEqual(m.group(2), "[20m]")

    def test_staging_outages_wait_five_minutes(self):
        """A test server going down is normal: only over 5 minutes counts."""
        rules = {r["uid"]: r for r in alerts.document(self.config)["groups"][0]["rules"]}
        for uid in (
            "staging-odoo-down",
            "acme-ops-target-down",
            "acme-ops-remote-silent",
        ):
            self.assertEqual(rules[uid]["for"], "5m")

        def expr(uid):
            return rules[uid]["data"][0]["model"]["expr"]

        # `mail: false` on Staging: its unit failures stay on the dashboard.
        for uid in ("acme-ops-unit-failed", "acme-ops-health-issues"):
            self.assertIn('host=~"production"', expr(uid))
        self.assertIn('host=~"production|staging"', expr("acme-ops-remote-silent"))

    def test_every_server_mails_by_default(self):
        for s in self.config["components"]["monitoring"]["servers"]:
            s.pop("mail", None)
        rules = {r["uid"]: r for r in alerts.document(self.config)["groups"][0]["rules"]}
        for uid in ("acme-ops-unit-failed", "acme-ops-health-issues"):
            self.assertIn('host=~"production|staging"', rules[uid]["data"][0]["model"]["expr"], uid)

    def test_bad_rules_rejected(self):
        good = dict(self.config["components"]["monitoring"]["alerts"][0])
        for change in (
            {"op": "eq"},
            {"for": "soon"},
            {"severity": "x"},
            {"extra": 1},
            {"source": "sql"},
        ):
            self.config["components"]["monitoring"]["alerts"] = [{**good, **change}]
            with self.subTest(change=change), self.assertRaises(ValueError):
                alerts.document(self.config)

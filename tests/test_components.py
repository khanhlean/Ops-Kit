import json
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from opskit import files
from opskit.components import Strict, manifest, render
from opskit.config import load

MON = "/etc/acme/monitoring"


class ComponentTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.tmp = Path(t.name)
        self.root = self.tmp / "config"
        shutil.copytree("config/sites/example-odoo", self.root)

    def host(self, monitoring):
        body = (
            "profile: production\nhostname: new-node\n"
            "monitoring: {grafana: 3000, victoria: 8428, loki: 3100, publish: true}\n"
        )
        (self.root / "hosts/new.yaml").write_text(
            body + "components:\n  monitoring:\n" + monitoring
        )
        return load(self.root, "new")

    def test_new_server_needs_only_yaml(self):
        r = render(self.host("    enabled: true\n"))
        self.assertIn(f"{MON}/compose.yml", r["files"])
        self.assertNotIn(f"{MON}/promtail.yaml", r["files"])  # no logs declared, no promtail
        self.assertEqual(r["secrets"], ["/etc/acme/monitoring.env"])

    def test_disabled_renders_nothing(self):
        (self.root / "hosts/bare.yaml").write_text("profile: staging\nhostname: bare-node\n")
        meta, blobs = manifest(load(self.root, "bare"))
        self.assertEqual(blobs, {})
        self.assertEqual(json.loads(meta)["files"], {})

    def test_production_keeps_job_names_and_single_targets(self):
        r = render(load(Path("config/sites/example-odoo"), "production"))
        vm = r["files"][f"{MON}/vmagent.yml"]["content"]
        for job in [
            "node_exporter",
            "nginx",
            "postgres_exporter",
            "odoo",
        ]:
            self.assertIn(f"job_name: {job}\n", vm)
        self.assertIn("-httpListenAddr=127.0.0.1:8429", r["files"][f"{MON}/compose.yml"]["content"])

    def test_bad_entries_rejected(self):
        for bad in [
            "    scrape: [{job: x, target: '0.0.0.0:80'}]\n",
            "    scrape: [{job: node_exporter, target: '127.0.0.1:9100'}]\n",
            "    postgres: [{job: pg, exporter_port: 9000, env_file: /e, args: ['--x; id']}]\n",
            "    logs: [{job: a, path: /x.log, format: odoo}]\n",
            "    logs: [{job: a, path: /var/log/a.log, format: syslog}]\n",
            "    compose_command: 'sh -c x'\n",
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                render(self.host("    enabled: true\n" + bad))

    def test_mode_rules(self):
        for bad in [
            "    postgres: [{job: pg, exporter_port: 9000}]\n",  # neither
            "    postgres: [{job: pg, exporter_port: 9000, port: 5432, socket_uid: 0}]\n",  # root
            "    postgres: [{job: pg, exporter_port: 9000, env_file: /e, port: 5432, socket_uid: 9}]\n",
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                render(self.host("    enabled: true\n" + bad))

    def test_compose_v1_commands_avoid_recreate(self):
        r = render(self.host("    enabled: true\n    compose_command: docker-compose\n"))
        self.assertNotIn("force-recreate", " ".join(r["commands"].values()))
        self.assertIn("rm -sf vmagent && ", r["commands"]["vmagent"])

    def test_template_only_braced_lowercase(self):
        self.assertEqual(Strict("a$ ${x} ${DS} $y").substitute(x="1"), "a$ 1 ${DS} $y")

    def test_apply_backs_up_writes_and_reports(self):
        meta, blobs = manifest(self.host("    enabled: true\n"))
        meta = json.loads(meta)
        live = self.tmp / "live"
        first = files.apply(meta, blobs, live, self.tmp / "bk")
        self.assertIsNone(first["backup"])
        self.assertTrue(first["run"][0].endswith("compose.yml up -d"))
        self.assertIn("secret-missing:/etc/acme/monitoring.env", first["issues"])
        self.assertEqual(files.diff(meta, blobs, live), {})
        (live / MON.lstrip("/") / "vmagent.yml").write_text("edited")
        again = files.apply(meta, blobs, live, self.tmp / "bk")
        self.assertEqual(again["changed"], {f"{MON}/vmagent.yml": "content"})
        self.assertEqual(len(again["run"]), 1)
        saved = Path(again["backup"]) / MON.lstrip("/") / "vmagent.yml"
        self.assertEqual(saved.read_text(), "edited")

    def test_secret_mode(self):
        meta = {"secrets": ["/s.env"]}
        (self.tmp / "s.env").write_text("X=1")
        (self.tmp / "s.env").chmod(0o644)
        self.assertEqual(files.secret_issues(meta, self.tmp), ["secret-mode:/s.env"])
        (self.tmp / "s.env").chmod(stat.S_IRUSR | stat.S_IWUSR)
        self.assertEqual(files.secret_issues(meta, self.tmp), [])


class ManagedFilesAndUnitsTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name) / "config"
        shutil.copytree("config/sites/example-odoo", self.root)
        templates = Path(t.name) / "templates"
        shutil.copytree("templates", templates)
        (templates / "tasks/demo.sh").write_text("#!/bin/bash\nROOT=@@odoo_root@@\n")
        p = patch("opskit.components.TEMPLATES", templates)
        p.start()
        self.addCleanup(p.stop)

    def host(self, components):
        body = "profile: production\nhostname: new-node\ncomponents:\n" + components
        (self.root / "hosts/new.yaml").write_text(body)
        return load(self.root, "new")

    def test_template_vars_must_match(self):
        ok = "  files:\n    - {template: tasks/demo.sh, path: /usr/local/lib/x.sh, vars: {odoo_root: /opt/o}}\n"
        self.assertIn(
            "ROOT=/opt/o\n", render(self.host(ok))["files"]["/usr/local/lib/x.sh"]["content"]
        )
        for bad in [
            "{odoo_root: /opt/o, extra: x}",  # unused value
            "{}",  # missing value
            "{odoo_root: '/opt/o; id'}",  # shell metacharacter
            '{odoo_root: "/opt/\\"o"}',  # quote
            "{odoo_root: '/opt/o | id'}",  # pipe
            "{odoo_root: '/opt/*'}",  # glob
            "{odoo_root: '/opt/o\\'}",  # escape
        ]:
            line = f"  files:\n    - {{template: tasks/demo.sh, path: /usr/local/lib/x.sh, vars: {bad}}}\n"
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                render(self.host(line))

    def test_shell_template_values_are_quoted(self):
        line = "  files:\n    - {template: tasks/demo.sh, path: /x.sh, vars: {odoo_root: '/opt/a id'}}\n"
        self.assertIn("ROOT='/opt/a id'\n", render(self.host(line))["files"]["/x.sh"]["content"])

    def test_timer_and_service_units(self):
        c = self.host(
            "  units:\n"
            "    - {name: nightly, description: N, calendar: '*-*-* 01:00:00', exec: [/usr/bin/true]}\n"
            "    - {name: svc, description: S, restart: true, user: nobody, exec: [/usr/bin/sleep, '1 2']}\n"
        )
        r = render(c)
        timer = r["files"]["/etc/systemd/system/nightly.timer"]["content"]
        self.assertIn("OnCalendar=*-*-* 01:00:00 UTC", timer)
        svc = r["files"]["/etc/systemd/system/svc.service"]["content"]
        self.assertIn('ExecStart=/usr/bin/sleep "1 2"', svc)
        self.assertIn("Restart=always", svc)
        self.assertIn("enable --now nightly.timer", r["commands"]["unit:nightly"])

    def test_unit_rejections(self):
        for bad in [
            "{name: x, description: X, exec: [/bin/true]}",  # neither timer nor service
            "{name: x, description: X, restart: true, calendar: daily, exec: [/bin/true]}",  # both
            "{name: x, description: X, restart: true, exec: [/bin/sh, '-c', 'a;b']}",
            "{name: x, description: X, restart: true, exec: [bin/true]}",
            "{name: acme-ops-health, description: X, restart: true, exec: [/bin/true]}",
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                render(self.host(f"  units:\n    - {bad}\n"))

    def test_file_restart_must_name_a_managed_unit(self):
        line = "  files:\n    - {template: tasks/demo.sh, path: /x/y, restart: ghost, vars: {odoo_root: /o}}\n"
        with self.assertRaises(ValueError):
            render(self.host(line))

    def test_production_calendars_parse(self):
        if not shutil.which("systemd-analyze"):
            self.skipTest("no systemd-analyze")
        import subprocess

        for u in load(Path("config/sites/example-odoo"), "production")["components"]["units"]:
            if u.get("calendar"):
                subprocess.run(
                    ["systemd-analyze", "calendar", u["calendar"]], check=True, capture_output=True
                )

    def test_production_rendered_scripts_parse(self):
        import subprocess

        both = [
            render(load(Path("config/sites/example-odoo"), h)) for h in ("production", "staging")
        ]
        for p, f in [i for r in both for i in r["files"].items()]:
            body = f["content"]
            with self.subTest(p=p):
                if p.endswith(".py") or body.startswith("#!/usr/bin/env python3"):
                    compile(body, p, "exec")
                elif p.endswith(".sh"):
                    subprocess.run(["bash", "-n", "/dev/stdin"], input=body.encode(), check=True)

    def test_postgres_socket_mode_has_no_secret(self):
        r = render(load(Path("config/sites/example-odoo"), "production"))
        compose = r["files"]["/etc/acme/monitoring/compose.yml"]["content"]
        self.assertIn("host=/var/run/postgresql&port=5432", compose)
        self.assertIn("user: 996:996", compose)
        self.assertEqual(r["secrets"], ["/etc/acme/monitoring.env"])

    def test_remote_ships_to_central_stack(self):
        (self.root / "hosts/edge.yaml").write_text(
            "profile: staging\nhostname: edge-node\ncomponents:\n  monitoring:\n    enabled: true\n"
            "    remote: {metrics_url: 'https://mon.example/api/v1/write',"
            " logs_url: 'https://mon.example/loki/api/v1/push', username: edge,"
            " password_file: /etc/acme/monitoring-push.pass}\n"
            "    logs: [{job: odoo, path: /opt/odoo/odoo.log, format: odoo}]\n"
        )
        r = render(load(self.root, "edge"))
        compose = yaml.safe_load(r["files"][f"{MON}/compose.yml"]["content"])
        self.assertEqual(
            set(compose["services"]), {"vmagent", "node-exporter", "promtail"}
        )  # no local VictoriaMetrics, Grafana, Loki
        vm = " ".join(compose["services"]["vmagent"]["command"])
        self.assertIn("-remoteWrite.url=https://mon.example/api/v1/write", vm)
        self.assertIn("-remoteWrite.basicAuth.passwordFile=/run/secrets/push.pass", vm)
        self.assertNotIn("depends_on", compose["services"]["promtail"])
        vmagent = yaml.safe_load(r["files"][f"{MON}/vmagent.yml"]["content"])
        self.assertEqual(
            vmagent["global"]["external_labels"], {"host": "edge", "environment": "staging"}
        )
        promtail = yaml.safe_load(r["files"][f"{MON}/promtail.yaml"]["content"])
        client = promtail["clients"][0]
        self.assertEqual(client["url"], "https://mon.example/loki/api/v1/push")
        self.assertEqual(client["external_labels"]["host"], "edge")
        self.assertEqual(client["basic_auth"]["password_file"], "/run/secrets/push.pass")
        self.assertNotIn(f"{MON}/loki.yaml", r["files"])
        self.assertFalse(any("/grafana/" in f for f in r["files"]))
        self.assertEqual(r["secrets"], ["/etc/acme/monitoring-push.pass"])

    def test_log_timezone_and_postgres_prefixes(self):
        """Staging logs local time; read as UTC, Loki rejects lines as "too new"."""
        import re

        body = render(load(self.root, "staging"))["files"][f"{MON}/promtail.yaml"]["content"]
        jobs = {j["job_name"].rsplit("-", 1)[0]: j for j in yaml.safe_load(body)["scrape_configs"]}

        def stage(job, key):
            return next(s[key] for s in jobs[job]["pipeline_stages"] if key in s)

        for job, zone in [
            ("nginx-staging", "Asia/Ho_Chi_Minh"),
            ("postgresql-staging", "Asia/Ho_Chi_Minh"),
            ("odoo-staging", "UTC"),
            ("ci", "UTC"),
        ]:
            if job != "nginx-staging":
                self.assertEqual(stage(job, "timestamp")["location"], zone)
            else:
                self.assertIn(f"location: {zone}", body)
        rx = stage("postgresql-staging", "regex")["expression"]
        for line in [
            "2026-12-22 15:42:30.978 +07 [410] odoo@db ERROR:  boom",
            "2026-12-22 08:42:30.978 UTC [410] LOG:  checkpoint",
            "2026-12-22 08:42:30.978 UTC [410] [unknown]@[unknown] FATAL:  no",
        ]:
            self.assertIsNotNone(re.match(rx, line), line)

    def test_remote_needs_https(self):
        (self.root / "hosts/edge.yaml").write_text(
            "profile: staging\nhostname: edge-node\ncomponents:\n  monitoring:\n    enabled: true\n"
            "    remote: {metrics_url: 'http://mon.example/api/v1/write', username: edge,"
            " password_file: /etc/p}\n"
        )
        with self.assertRaises(ValueError):
            render(load(self.root, "edge"))

    def test_prod_watch_mails_once_on_down_and_once_on_recovery(self):
        body = (Path("templates/tasks/prod-watch.py")).read_text()
        ns = {"__name__": "watch"}
        exec(compile(body, "prod-watch.py", "exec"), ns)
        step = ns["step"]
        events, fails = [], 0
        for ok in [True, False, False, False, True, True]:
            fails, event = step(fails, ok)
            events.append(event)
        self.assertEqual(events, [None, None, "down", None, "up", None])
        self.assertEqual(fails, 0)


class OrgNameTests(unittest.TestCase):
    def test_org_names(self):
        from opskit.components import names

        body = '"${ORG_TITLE}Ops" "${ORG_UID}ops" ${NS} ${NS_METRIC}_up'
        c = {"org": "Acme Corp", "namespace": "acme-ops"}
        self.assertEqual(names(body, c), '"Acme Corp · Ops" "acme-corp-ops" acme-ops acme_ops_up')
        c = {"org": "", "namespace": "opskit"}
        self.assertEqual(names(body, c), '"Ops" "ops" opskit opskit_up')

    def test_defaults_carry_no_company(self):
        text = Path("config/defaults.yaml").read_text().lower()
        self.assertNotIn("acme", text)

    def test_namespace_from_config(self):
        from opskit.units import render as units

        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / "config"
            shutil.copytree("config/sites/example-odoo", root)
            (root / "profiles/plain.yaml").write_text("mode: observe\n")
            (root / "hosts/plain.yaml").write_text("profile: plain\nhostname: plain-01\n")
            self.assertEqual(
                sorted(units(load(root, "plain"))), ["opskit-health.service", "opskit-health.timer"]
            )
            (root / "hosts/plain.yaml").write_text(
                "profile: plain\nhostname: plain-01\nnamespace: Bad/ns\n"
            )
            with self.assertRaises(ValueError):
                load(root, "plain")

    def test_odoo_free_host(self):
        """A site with no Odoo: neutral defaults load, Odoo-only jobs ask for their values."""
        with tempfile.TemporaryDirectory() as t:
            root = Path(t) / "site"
            (root / "profiles").mkdir(parents=True)
            (root / "hosts").mkdir()
            (root / "profiles/web.yaml").write_text("mode: manage\n")
            host = root / "hosts/web.yaml"
            host.write_text("profile: web\nhostname: web-01\njobs: {system: {enabled: true}}\n")
            c = load(root, "web")
            self.assertEqual(c["legacy_markers"], [])
            self.assertNotIn("odoo", json.dumps(c).lower())
            self.assertEqual(c["http_path"], "/")
            for job in [
                "pdf: {enabled: true}",
                "tmp: {enabled: true}",
                "docker: {enabled: true, repository: app, env_file: /etc/app.env, lock: /run/app.lock}",
            ]:
                host.write_text(f"profile: web\nhostname: web-01\njobs: {{{job}}}\n")
                with self.assertRaises(ValueError, msg=job):
                    load(root, "web")

    def test_file_secrets_reach_doctor(self):
        """A template that reads a password file declares it; files/doctor then report it missing."""
        c = load(Path("config/sites/example-odoo"), "staging")
        r = render(c)
        self.assertIn("/etc/acme/prod-watch.env", r["secrets"])
        meta = json.loads(manifest(c)[0])
        with tempfile.TemporaryDirectory() as t:
            self.assertIn(
                "secret-missing:/etc/acme/prod-watch.env", files.secret_issues(meta, Path(t))
            )

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from opskit.config import load
from opskit.docker import cleanup
from opskit.engine import History, conflicts, execute, guard, status
from opskit.ide import stale
from opskit.locks import lock
from opskit.tasks import pdf, perform, tmp


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.root = Path(tmpdir.name)
        self.c = load(Path("config/sites/example-odoo"), "staging")
        self.c["hostname"] = "test"
        self.j = self.c["jobs"]["docker"]
        self.lock = self.root / "lock"
        self.lock.touch()
        self.env = self.root / "env"
        self.env.write_text("ODOO_IMAGE=runtime\nODOO_TEST_IMAGE=test\n")
        self.j.update(lock=str(self.lock), env_file=str(self.env))
        self.calls = []

    def fake(self, *args, **kw):
        self.calls.append(args)
        if args[1:3] == ("image", "ls"):
            return "\n".join(
                f"sha-{str(i) * 12} sha256:{str(i) * 64} 2026-12-0{i} 12:00" for i in range(1, 6)
            )
        if args[1:3] == ("image", "inspect"):
            self.assertEqual(args[-3:], ("runtime", "test", "odoo-runtime:sha-" + "3" * 12))
            return "\n".join("sha256:" + str(i) * 64 for i in (1, 2, 3))
        return ""

    def clean(self, apply=True, disk=90):
        return cleanup(
            self.j,
            self.fake,
            apply,
            disk,
            ["odoo-runtime:sha-" + "3" * 12, "odoo-runtime:test-sha-" + "6" * 12],
        )

    def test_dry_run_matches_actions_without_writes(self):
        plan = self.clean(False)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(plan, self.clean())
        self.assertEqual(self.calls[-2], ("docker", "image", "rm", "odoo-runtime:sha-" + "4" * 12))
        self.assertEqual(self.calls[-1][1:3], ("builder", "prune"))

    def test_no_cache_prune_at_normal_pressure(self):
        self.assertFalse(self.clean(disk=10)["cache_prune"])
        self.assertFalse(any("prune" in cmd for cmd in self.calls))

    def test_bad_image_inspection_aborts(self):
        def incomplete(*args):
            if "inspect" in args:
                return ""
            return self.fake(*args)

        with self.assertRaises(ValueError):
            cleanup(self.j, incomplete, True, 90, [])
        self.assertEqual(len(self.calls), 1)

    def test_unknown_or_duplicate_env_aborts(self):
        for env in [
            "",
            "ODOO_IMAGE=x\nODOO_TEST_IMAGE=y\nODOO_IMAGE=z",
            "ODOO_IMAGE=$(id)\nODOO_TEST_IMAGE=x",
        ]:
            self.env.write_text(env)
            with self.assertRaises(ValueError):
                self.clean()
        self.assertFalse(any("rm" in cmd or "prune" in cmd for cmd in self.calls))

    def test_lock_contention(self):
        with lock(self.lock), self.assertRaises(BlockingIOError):
            self.clean()
        self.assertFalse(self.calls)

    def test_cron_aliases(self):
        cron = self.root / "cron"
        cron.write_text(
            "0 3 * * 0 root /usr/local/bin/cleanup-wkhtmltopdf.sh\n# old-weekly-cleanup\n"
        )
        self.c["legacy_cron"] = [str(cron)]
        self.assertEqual(conflicts(self.c), ["pdf"])
        with self.assertRaises(ValueError):
            guard(self.c, "pdf", "test", conflicts(self.c))

    def test_observe_guard_survives_enabled_job(self):
        self.c["mode"] = "observe"
        with self.assertRaises(ValueError):
            guard(self.c, "system", self.c["hostname"], [])

    @patch("socket.gethostname", return_value="test")
    def test_dry_run_does_not_create_database(self, _hostname):
        target = self.root / "state"
        execute(self.c, "system", target, False)
        self.assertFalse(target.exists())

    def test_failures_visible_without_command_output(self):
        self.c["legacy_cron"] = []
        with (
            patch("socket.gethostname", return_value="test"),
            patch("opskit.tasks.perform", side_effect=RuntimeError("sensitive")),
        ):
            with self.assertRaises(RuntimeError):
                execute(self.c, "system", self.root, True)
        rows = History(self.root).rows("staging")
        self.assertEqual(rows[0]["status"], "error")
        self.assertNotIn("sensitive", str(rows))

    def health(self):
        with patch("socket.gethostname", return_value="test"):
            result = execute(self.c, "health", self.root, True)
        return result, History(self.root).rows("staging")[0]

    @patch("opskit.engine.publish", side_effect=URLError("vmagent restarting"))
    @patch("opskit.engine.status", side_effect=lambda c: {"disk": 42, "issues": ["nginx"]})
    def test_health_result_survives_a_failed_publish(self, _status, _publish):
        result, row = self.health()
        self.assertEqual(result["issues"], ["nginx", "publish"])
        self.assertIn('"disk": 42', row["result"])
        self.assertEqual(row["status"], "error")

    @patch("opskit.engine.probes", return_value={})
    def test_one_broken_probe_does_not_hide_the_others(self, _probes):
        self.c.update(services=[], http_port=0, cert_directory="", postgres_ports=[5432])
        self.c.update(postgres_stats=True, check_certbot=True)

        def broken(*args, user=None, **kw):
            if user:
                raise KeyError("getpwnam(): name not found")  # PostgreSQL in a container
            raise RuntimeError("systemctl exit=1")

        with patch("opskit.engine.run", side_effect=broken):
            issues = status(self.c)["issues"]
        for issue in ["postgres:5432", "stats:5432", "certbot"]:
            self.assertIn(issue, issues)

    def test_health_path_comes_from_the_host(self):
        self.c.update(services=[], cert_directory="", postgres_ports=[], http_path="/healthz")
        calls = []
        with (
            patch("opskit.engine.probes", return_value={}),
            patch("opskit.engine.run", side_effect=lambda *a, **k: calls.append(a) or "200"),
        ):
            self.assertNotIn("http", status(self.c)["issues"])
        self.assertIn("http://127.0.0.1:8069/healthz", [a[-1] for a in calls])

    def test_package_cache_follows_the_distribution(self):
        for tool in ("apt-get", "dnf"):
            with patch("shutil.which", side_effect=lambda t, tool=tool: t if t == tool else None):
                commands = perform(self.c, "system", False, ())["commands"]
            self.assertEqual([c[0] for c in commands], ["journalctl", tool])

    def test_extension_versions(self):
        for name in ["a.b-1.2.0", "a.b-1.3.0", "a.b-1.10.0"]:
            (self.root / name).mkdir()
        self.assertEqual(list(stale(self.root.iterdir(), {"a.b-1.3.0"})), [self.root / "a.b-1.2.0"])

    def test_root_workers_refused(self):
        with self.assertRaises(ValueError):
            pdf({"user": "root"}, True)

    def test_no_delete_outside_temp_root(self):
        outside = self.root / "outside"
        outside.mkdir()
        directory = self.root / "cache"
        directory.mkdir()
        (directory / "odoo-check.abcdef").symlink_to(outside)
        with patch("opskit.tasks.run") as run:
            if os.getuid():
                with self.assertRaises(ValueError):
                    tmp({"directory": str(directory), "days": 3, "limit": 1}, True)
            else:
                self.assertEqual(
                    tmp({"directory": str(directory), "days": 3, "limit": 1}, True)["directories"],
                    [],
                )
            run.assert_not_called()

    def test_limit_blocks_entire_batch_including_cache(self):
        self.j["limit"] = 1

        def listing(*args, **kwargs):
            result = self.fake(*args, **kwargs)
            if "ls" in args:
                result += "\nsha-" + "6" * 12 + " sha256:" + "6" * 64 + " 2026-12-06 12:00"
            return result

        with self.assertRaisesRegex(ValueError, "limit"):
            cleanup(self.j, listing, True, 92, ["odoo-runtime:sha-" + "3" * 12])
        self.assertEqual(len(self.calls), 2)

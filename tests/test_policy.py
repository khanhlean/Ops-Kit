import shutil
import tempfile
import unittest
from pathlib import Path

from opskit.config import load
from opskit.docker import candidates
from opskit.engine import guard


class PolicyTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name) / "config"
        shutil.copytree("config/sites/example-odoo", self.root)

    def host(self, extra=""):
        (self.root / "hosts/new.yaml").write_text("profile: staging\nhostname: new-node\n" + extra)
        return load(self.root, "new")

    def test_add_host_no_code(self):
        c = self.host("jobs:\n  ide:\n    enabled: false\n")
        self.assertFalse(c["jobs"]["ide"]["enabled"])
        self.assertEqual(c["jobs"]["ide"]["age_hours"], 24)

    def test_bad_yaml(self):
        for data in [
            "hostname: once-again",
            "typo: true",
            "jobs: {ide: {enabled: 1}}",
            'jobs: {system: {calendar: "daily\\nExecStart=foo"}}',
            "jobs: {docker: {keep: 0}}",
            "jobs: {pdf: {user: root}}",
            'certbot_unit: "x; rm -rf /"',
        ]:
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.host(data)

    def test_certbot_unit_per_host(self):
        self.assertEqual(self.host()["certbot_unit"], "certbot.service")
        self.assertEqual(
            load(self.root, "production")["certbot_unit"], "snap.certbot.renew.service"
        )

    def test_fail_closed(self):
        c = load(self.root, "production")
        with self.assertRaises(ValueError):
            guard(c, "docker", c["hostname"], [])
        c = load(self.root, "staging")
        with self.assertRaises(ValueError):
            guard(c, "docker", "wrong", [])
        with self.assertRaises(ValueError):
            guard(c, "ide", c["hostname"], ["ide"])

    def test_protect_active_aliases_and_cached_build(self):
        rows = [("sha-" + str(i) * 12, str(i), i) for i in range(1, 6)]
        rows.append(("test-sha-" + "a" * 12, "6", 1))
        rows.append(("latest", "1", 2))
        self.assertEqual(candidates(rows, {"1", "3"}, 1), ["sha-" + "2" * 12, "sha-" + "4" * 12])

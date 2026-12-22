import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from build import build
from opskit.cli import configuration, dispatch, parser
from opskit.config import load
from opskit.locks import lock
from opskit.release import activate, drift
from opskit.units import units


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.project = Path(t.name)
        self.root = self.project / "install"
        self.root.mkdir(mode=0o700)
        shutil.copytree("config/sites/example-odoo", self.project / "config/sites/example-odoo")
        shutil.copytree("opskit", self.project / "opskit")

    def package(self, host="one", hostname=None, extra=""):
        path = self.project / "config/sites/example-odoo/hosts" / f"{host}.yaml"
        path.write_text(
            f"profile: production\nhostname: {hostname or socket.gethostname()}\n" + extra
        )
        return build(self.project, "example-odoo/" + host, self.project / "dist")

    def test_atomic_and_idempotent(self):
        p, key = self.package()
        self.assertEqual(self.package()[1], key)
        self.assertTrue(activate(self.root, p, key)["changed"])
        self.assertFalse(activate(self.root, p, key)["changed"])
        other, new = self.package("two")
        activate(self.root, other, new)
        self.assertEqual(drift(self.root), new)
        activate(self.root)
        self.assertEqual(drift(self.root), key)
        (self.root / self.root.name).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            drift(self.root)

    def test_bad_digest_and_host_cannot_switch(self):
        p, key = self.package()
        activate(self.root, p, key)
        q, h = self.package("two", "not-this-machine")
        for expected in [h, key]:
            with self.assertRaises(ValueError):
                activate(self.root, q, expected)
            self.assertEqual(drift(self.root), key)

    def test_files_apply_only_from_the_installed_release(self):
        """A stray artifact (old build, other host) must not write this host's configuration."""
        p, key = self.package()
        stray, _ = self.package("two", "not-this-machine")
        args = parser().parse_args(["files", "apply"])

        def apply_from(artifact):
            with (
                patch("sys.argv", [str(artifact)]),
                patch("os.geteuid", return_value=0),
                patch("opskit.files.apply", return_value={"changed": {}}) as write,
            ):
                try:
                    return dispatch(args, configuration(args), self.root)
                finally:
                    self.wrote = write.called

        for artifact in (p, stray):  # nothing installed yet
            with self.assertRaises((ValueError, OSError)):
                apply_from(artifact)
            self.assertFalse(self.wrote)
        activate(self.root, p, key)
        for artifact in (p, stray):  # same bytes, but not the installed path; other host
            with self.assertRaisesRegex(ValueError, "inactive release"):
                apply_from(artifact)
            self.assertFalse(self.wrote)
        self.assertEqual(apply_from(self.root / self.root.name), {"changed": {}})
        with lock(self.root / "switch.lock"), self.assertRaises(BlockingIOError):
            apply_from(self.root / self.root.name)

    def test_standalone_without_site_packages(self):
        p, key = self.package()
        for cmd in ["plan", "history", "dashboard", "metrics"]:
            r = subprocess.run(
                [sys.executable, "-I", "-S", p, "--state", self.project / "state", cmd],
                capture_output=True,
                cwd="/",
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(r.stdout)
        self.assertFalse((self.project / "state").exists())

    def test_systemd_production_profile_only_health(self):
        root = self.project / "watch-config"
        shutil.copytree("config/sites/example-odoo", root)
        (root / "hosts/watch.yaml").write_text("profile: production\nhostname: watch-01\n")
        self.assertEqual(len(units(load(root, "watch"), self.project / "observe")), 2)
        self.assertTrue((self.project / "observe/acme-ops-health.timer").is_file())

    def test_systemd_production_host_migrated_jobs(self):
        units(load(Path("config/sites/example-odoo"), "production"), self.project / "units")
        timers = sorted(p.name for p in (self.project / "units").glob("*.timer"))
        self.assertEqual(
            timers, [f"acme-ops-{j}.timer" for j in ("health", "ide", "pdf", "system")]
        )

    def test_bad_release_permissions(self):
        self.root.chmod(0o777)
        with self.assertRaises(ValueError):
            activate(self.root, *self.package())

    def test_drift_for_missing_extra_and_modified_units(self):
        from opskit.units import unit_drift

        c = load(Path("config/sites/example-odoo"), "production")
        folder = self.project / "units"
        units(c, folder)
        self.assertEqual(unit_drift(c, folder), [])
        (folder / "acme-ops-health.timer").write_text("changed")
        (folder / "acme-ops-health.service").unlink()
        (folder / "acme-ops-old.service").touch()
        self.assertEqual(len(unit_drift(c, folder)), 3)

    def test_switch_excludes_running_jobs(self):
        from opskit.locks import lock

        artifact, key = self.package()
        activate(self.root, artifact, key)
        with (
            lock(self.root / "switch.lock", create=False, shared=True),
            self.assertRaises(BlockingIOError),
        ):
            activate(self.root, artifact, key)

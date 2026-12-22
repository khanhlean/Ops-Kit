import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import zipfile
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

    def private_config(self):
        """A site kept in another folder (a private repository), with a template of its own."""
        site = self.project / "private/acme"
        for d in ("hosts", "profiles", "templates/tasks"):
            (site / d).mkdir(parents=True)
        (site / "profiles/web.yaml").write_text("mode: observe\n")
        (site / "templates/tasks/hello.sh").write_text("#!/bin/bash\necho @@name@@\n")
        (site / "hosts/web.yaml").write_text(
            f"profile: web\nhostname: {socket.gethostname()}\ncomponents:\n  files:\n"
            "    - {template: tasks/hello.sh, path: /usr/local/bin/hello.sh, vars: {name: web}}\n"
            "    - {template: nginx/stub-status.conf, path: /etc/nginx/x.conf, vars: {port: '8080'}}\n"
        )
        return self.project / "private"

    def test_config_dir_outside_the_repository(self):
        sites, repo = self.private_config(), Path.cwd()
        r = subprocess.run(
            [sys.executable, repo / "build.py", "--config-dir", "private", "acme/web"],
            capture_output=True,
            cwd=self.project,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        p = self.project / "dist/opskit-acme-web.pyz"
        with zipfile.ZipFile(p) as z:
            self.assertEqual(z.read("files/usr/local/bin/hello.sh"), b"#!/bin/bash\necho web\n")
            self.assertIn(b"127.0.0.1:8080", z.read("files/etc/nginx/x.conf"))  # built-in template
            for name in z.namelist():  # the path on the build machine stays out of the artifact
                self.assertNotIn(str(sites).encode(), z.read(name))
        cli = [sys.executable, "-m", "opskit", "--config-dir", sites, "--host", "acme/web"]
        r = subprocess.run([*cli, "files"], capture_output=True, cwd=repo, text=True)
        self.assertIn("/usr/local/bin/hello.sh", r.stdout, r.stderr)
        r = subprocess.run([p, "--config-dir", sites, "plan"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 2)

    def test_site_template_cannot_replace_a_built_in_one(self):
        sites = self.private_config()
        (sites / "acme/templates/nginx").mkdir()
        (sites / "acme/templates/nginx/stub-status.conf").write_text("@@port@@")
        with self.assertRaisesRegex(ValueError, "built-in"):
            build(Path.cwd(), "acme/web", self.project / "dist", sites)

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

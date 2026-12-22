import json
import os
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from opskit.ide import children, clean, idle_hosts


class IDETests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name).resolve()
        self.ext = self.home / ".vscode-server/extensions"
        self.old = self.ext / "a.b-1.0.0"
        self.old.mkdir(parents=True)
        (self.ext / "a.b-2.0.0").mkdir()
        self.manifest = self.ext / "extensions.json"
        self.manifest.write_text("[]")
        if os.getuid() == 0:
            self.skipTest("IDE requires ordinary user fixture")

    def test_sigterm_threshold_and_deferred_removal(self):
        for seconds, dry, expected in [
            (86399, False, False),
            (86400, True, False),
            (86400, False, True),
        ]:
            with (
                patch("opskit.ide.using", return_value=[(123, seconds)]),
                patch("os.pidfd_open", side_effect=lambda _: os.open("/dev/null", os.O_RDONLY)),
                patch("signal.pidfd_send_signal") as send,
            ):
                clean(self.home, not dry, 86400, 7 * 86400)
                self.assertEqual(send.called, expected)
                if expected:
                    self.assertEqual(send.call_args.args[1], signal.SIGTERM)
                self.assertTrue(self.old.exists())

    def test_installed_version_is_kept(self):
        self.manifest.write_text(json.dumps([{"relativeLocation": self.old.name}]))
        clean(self.home, True, 86400, 7 * 86400)
        self.assertTrue(self.old.exists())

    def test_manifest_symlink_refused(self):
        self.manifest.unlink()
        self.manifest.symlink_to("/dev/null")
        with self.assertRaises(ValueError):
            clean(self.home, True, 86400, 7 * 86400)
        self.assertTrue(self.old.exists())


class IdleHostTests(unittest.TestCase):
    """Real processes that only carry the name of a VS Code agent host."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.home = Path(t.name).resolve()
        self.root = self.home / ".vscode-server"
        self.root.mkdir()

    def host(self, script="read x", tail=("agent", "host"), stdin=subprocess.PIPE):
        name = str(self.root / ("code-" + "a" * 40))
        p = subprocess.Popen([name, "-c", script, *tail], executable="/bin/sh", stdin=stdin)

        def stop():
            p.kill()
            p.wait()
            if p.stdin:
                p.stdin.close()

        self.addCleanup(stop)
        time.sleep(0.2)
        return p

    def test_idle_host_found_and_stopped(self):
        p = self.host()
        self.assertEqual(idle_hosts(self.root, 0), [p.pid])
        self.assertEqual(clean(self.home, False, 86400, 0)["idle_hosts"], 1)
        self.assertIsNone(p.poll())
        clean(self.home, True, 86400, 0)
        self.assertEqual(p.wait(5), -signal.SIGTERM)

    def test_young_host_kept(self):
        self.host()
        self.assertEqual(idle_hosts(self.root, 7 * 86400), [])

    def test_host_with_a_session_kept(self):
        p = self.host("sleep 5 & wait")
        for pid in children(p.pid):
            self.addCleanup(os.kill, pid, signal.SIGKILL)
        self.assertEqual(idle_hosts(self.root, 0), [])

    def test_host_with_a_client_kept(self):
        server = socket.create_server(("127.0.0.1", 0))
        client = socket.create_connection(server.getsockname())
        conn, _ = server.accept()
        for s in (server, client, conn):
            self.addCleanup(s.close)
        self.host(stdin=conn)
        self.assertEqual(idle_hosts(self.root, 0), [])

    def test_other_commands_kept(self):
        self.host(tail=("command-shell",))
        self.assertEqual(idle_hosts(self.root, 0), [])

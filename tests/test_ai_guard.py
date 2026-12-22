import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from collections import namedtuple
from pathlib import Path

from opskit import files
from opskit.components import render
from opskit.config import load

GUARD = "/usr/local/lib/acme/ai-guard.py"
HOOKS = {
    "/etc/claude-code/managed-settings.json": "claude",
    "/etc/codex/hooks.json": "codex",
    "~/.gemini/config/hooks.json": "agy",
}
PUSH_PROD = "git push origin release"
RESTART = "systemctl restart nginx"


class GuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rendered = {
            p: (f["content"],)
            for p, f in render(load(Path("config/sites/example-odoo"), "production"))[
                "files"
            ].items()
        }
        cls.tmp = tempfile.TemporaryDirectory()
        cls.guard = Path(cls.tmp.name) / "ai-guard.py"
        cls.guard.write_text(cls.rendered[GUARD][0])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_guard(self, fmt, payload, raw=None):
        p = subprocess.run(
            [sys.executable, "-I", str(self.guard), "--format", fmt],
            input=raw if raw is not None else json.dumps(payload),
            capture_output=True,
            text=True,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout) if p.stdout.strip() else None

    def claude(self, tool, **inp):
        out = self.run_guard("claude", {"tool_name": tool, "tool_input": inp})
        return out and out["hookSpecificOutput"]["permissionDecision"]

    def codex(self, tool, **inp):
        out = self.run_guard("codex", {"tool_name": tool, "tool_input": inp})
        return out and out["hookSpecificOutput"]

    def agy(self, name, **args):
        return self.run_guard("agy", {"toolCall": {"name": name, "args": args}})

    def test_claude_decisions(self):
        self.assertEqual(self.claude("Bash", command=PUSH_PROD), "deny")
        self.assertEqual(self.claude("Bash", command=RESTART), "ask")
        self.assertIsNone(self.claude("Bash", command="ls -la"))
        self.assertEqual(self.claude("Edit", file_path="/etc/nginx/nginx.conf"), "ask")

    def test_secret_files_never_read(self):
        conf, env = "/opt/odoo-prod/odoo.conf", "/etc/acme/prod-watch.env"
        for cmd in [f"cat {conf}", f"grep pass {env}", "sudo less .env", f"cp {env} /tmp/x"]:
            self.assertEqual(self.claude("Bash", command=cmd), "deny", cmd)
            self.assertEqual(self.codex("Bash", command=cmd)["permissionDecision"], "deny", cmd)
        self.assertEqual(self.claude("Read", file_path=conf), "deny")
        self.assertEqual(self.claude("Grep", pattern="pass", path=env), "deny")
        self.assertEqual(self.claude("Edit", file_path=conf), "deny")
        self.assertEqual(self.agy("view_file", AbsolutePath=env)["decision"], "deny")
        for ok in ["cat .env.example", "echo $PATH", "ls /etc/acme", "python -c 'os.environ'"]:
            self.assertIsNone(self.claude("Bash", command=ok), ok)
        for path in ["/opt/odoo-prod/README.md", "/etc/nginx/nginx.conf"]:
            self.assertIsNone(self.claude("Read", file_path=path))
            self.assertIsNone(self.agy("view_file", AbsolutePath=path))
            self.assertEqual(self.claude("Edit", file_path=path), "ask")
            self.assertEqual(self.agy("write_to_file", TargetFile=path)["decision"], "deny")

    def test_default_format_is_claude(self):
        p = subprocess.run(
            [sys.executable, "-I", str(self.guard)],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": RESTART}}),
            capture_output=True,
            text=True,
        )
        self.assertEqual(json.loads(p.stdout)["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_codex_cannot_ask_so_it_denies(self):
        out = self.codex("Bash", command=RESTART)
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("Codex", out["permissionDecisionReason"])
        self.assertEqual(self.codex("Bash", command=PUSH_PROD)["permissionDecision"], "deny")
        self.assertIsNone(self.codex("Bash", command="ls -la"))

    def test_codex_apply_patch_checks_paths_not_text(self):
        patch = "*** Begin Patch\n*** Update File: /etc/nginx/nginx.conf\n@@\n-a\n+b\n*** End Patch"
        self.assertEqual(self.codex("apply_patch", command=patch)["permissionDecision"], "deny")
        move = "*** Begin Patch\n*** Update File: /tmp/a\n*** Move to: /etc/codex/hooks.json\n*** End Patch"
        self.assertEqual(self.codex("apply_patch", command=move)["permissionDecision"], "deny")
        docs = f"*** Begin Patch\n*** Add File: /tmp/notes.md\n+run: {PUSH_PROD}\n*** End Patch"
        self.assertIsNone(
            self.codex("apply_patch", command=docs)
        )  # text of a note is not a command

    def test_agy_decisions_use_agy_schema(self):
        out = self.agy("run_command", CommandLine=PUSH_PROD)
        self.assertEqual(set(out), {"decision", "reason"})  # strict protojson: no other keys
        self.assertEqual(out["decision"], "deny")
        self.assertEqual(self.agy("run_command", CommandLine=RESTART)["decision"], "deny")
        self.assertIn("agy cannot ask", self.agy("run_command", CommandLine=RESTART)["reason"])
        self.assertIsNone(self.agy("run_command", CommandLine="ls -la"))
        self.assertEqual(self.agy("write_to_file", TargetFile="/etc/nginx/x")["decision"], "deny")
        self.assertIsNone(self.agy("view_file", AbsolutePath="/tmp/x"))

    def test_equivalent_destructive_commands_ask(self):
        prod = "/opt/odoo-prod"
        for cmd in [
            "systemctl disable --now nginx",
            "sudo systemctl mask nginx.service",
            "service nginx restart",
            "docker compose down",
            "docker compose -f /etc/x/compose.yml restart grafana",
            "docker-compose stop",
            "docker container rm -f odoo",
            "docker volume rm data",
            "docker volume prune -f",
            f"rm -rf {prod}/odoo_backups",
            f"rm -rf {prod}",
            f"rm -rf '{prod}/odoo_backups'",
            "rm -rf /opt",
            "rm -rf /opt/*",
            "rm -rf /",
            f"find {prod}/odoo_backups -name '*.zip' -delete",
            f"mv {prod}/odoo_backups /tmp/",
            "echo x > /etc/nginx/nginx.conf",
            "echo x | sudo tee -a /etc/nginx/nginx.conf",
            "sed -i s/a/b/ /etc/postgresql/14/main/postgresql.conf",
            "cp x /etc/systemd/system/a.service",
            "rm -f ~/.gemini/config/hooks.json",
            f"rm {GUARD}",
            'psql odoo_prod -c "DELETE FROM res_partner"',
            "psql odoo_prod -c 'update res_partner set name = 1'",
        ]:
            with self.subTest(cmd=cmd):
                self.assertEqual(self.claude("Bash", command=cmd), "ask")
                self.assertEqual(self.codex("Bash", command=cmd)["permissionDecision"], "deny")

    def test_deploy_command_asks_unless_dry_run(self):
        self.assertEqual(self.claude("Bash", command="./deploy-odoo.sh prod"), "ask")
        self.assertIsNone(self.claude("Bash", command="./deploy-odoo.sh prod --dry-run"))

    def test_server_without_app_settings_keeps_the_generic_rules(self):
        """Any server can enable the guard: rules of empty settings are off, the rest still work."""
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "hosts").mkdir()
            (Path(t) / "profiles").mkdir()
            (Path(t) / "profiles/web.yaml").write_text("mode: observe\n")
            (Path(t) / "hosts/web.yaml").write_text(
                "profile: web\nhostname: web-01\ncomponents: {ai_guard: {enabled: true}}\n"
            )
            c = load(Path(t), "web")
            guard = Path(t) / "guard.py"
            guard.write_text(
                render(c)["files"][c["components"]["ai_guard"]["guard_path"]]["content"]
            )

            def stopped(cmd):
                args = [sys.executable, "-I", guard, "--check", cmd]
                return subprocess.run(args, capture_output=True).returncode == 2

            for cmd in [RESTART, "cat /srv/.env", "dropdb shop", "rm -rf /etc", "git push"]:
                self.assertTrue(stopped(cmd), cmd)
            for cmd in ["ls /", "cat README.md", "systemctl status app", "rm /srv/x", "echo a > b"]:
                self.assertFalse(stopped(cmd), cmd)

    def test_reading_and_unrelated_writes_stay_free(self):
        for cmd in [
            "systemctl status nginx",
            "systemctl is-active nginx",
            "service nginx status",
            "docker compose ps",
            "docker compose logs --tail 50 grafana",
            "docker ps -a",
            "docker volume ls",
            "cat /etc/nginx/nginx.conf",
            "cp /etc/nginx/nginx.conf /tmp/nginx.conf",
            "grep -r listen /etc/nginx > /tmp/out",
            "ls /opt/odoo-prod/odoo_backups 2>/dev/null",
            "find /opt/odoo-prod -name '*.py'",
            "rm -rf /tmp/build",
            "rm -rf /opt/other/cache",
            'psql odoo_prod -c "SELECT count(*) FROM res_partner"',
        ]:
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.claude("Bash", command=cmd))

    def test_paths_are_normalized(self):
        for path in ["//etc/nginx/nginx.conf", "/tmp/../etc/nginx/nginx.conf", "/etc/./nginx/x"]:
            self.assertEqual(self.claude("Edit", file_path=path), "ask", path)
            self.assertEqual(self.agy("write_to_file", TargetFile=path)["decision"], "deny", path)
        self.assertEqual(self.agy("view_file", AbsolutePath="odoo.conf")["decision"], "deny")
        out = self.run_guard(
            "claude",
            {"tool_name": "Edit", "tool_input": {"file_path": "nginx.conf"}, "cwd": "/etc/nginx"},
        )
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "ask")

    def test_guard_protects_its_own_wiring(self):
        for path in HOOKS:
            self.assertEqual(self.claude("Write", file_path=path), "ask", path)
        self.assertEqual(self.claude("Write", file_path=GUARD), "ask")

    def test_bad_input_and_bad_format(self):
        self.assertIsNone(self.run_guard("claude", None, raw="not json"))
        p = subprocess.run(
            [sys.executable, "-I", str(self.guard), "--format", "x"], capture_output=True, text=True
        )
        self.assertNotEqual(p.returncode, 0)

    def test_check_mode_exit_code(self):
        def check(cmd):
            return subprocess.run(
                [sys.executable, "-I", str(self.guard), "--check", cmd],
                capture_output=True,
                text=True,
            ).returncode

        self.assertEqual(check(RESTART), 2)
        self.assertEqual(check("ls"), 0)

    def test_hook_files_call_guard_with_matching_format(self):
        for path, fmt in HOOKS.items():
            body = self.rendered[path][0]
            cfg = json.loads(body)
            self.assertIn(f"{GUARD} --format {fmt}", body, path)
            self.assertNotIn("@@", body)
            self.assertTrue(cfg, path)

    def test_claude_hook_fails_closed(self):
        hook = json.loads(self.rendered["/etc/claude-code/managed-settings.json"][0])["hooks"][
            "PreToolUse"
        ][0]["hooks"][0]
        self.assertEqual(hook["onFailure"], "block")


class UsersTests(unittest.TestCase):
    """`users: ['*']` is resolved on the host, and never creates a directory in a home."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        for name in ("ann", "bob", "cy"):
            (self.root / "home" / name).mkdir(parents=True)
        (self.root / "home/ann/.gemini/config").mkdir(parents=True)
        (self.root / "home/bob/.gemini/config").mkdir(parents=True)  # cy never used agy
        acct = namedtuple("acct", "pw_name pw_uid pw_dir pw_shell")
        self.passwd = [
            acct("root", 0, "/root", "/bin/bash"),
            acct("ann", 1000, "/home/ann", "/bin/bash"),
            acct("bob", 1001, "/home/bob", "/bin/zsh"),
            acct("cy", 1002, "/home/cy", "/bin/bash"),
            acct("svc", 1003, "/home/svc", "/usr/sbin/nologin"),
        ]
        (self.root / "home/svc/.gemini/config").mkdir(parents=True)
        self.meta = {
            "files": {"~/.gemini/config/hooks.json": {"mode": 0o644, "restart": "file"}},
            "secrets": [],
            "dirs": {},
            "commands": {},
            "users": ["*"],
        }
        self.blobs = {"~/.gemini/config/hooks.json": b"{}"}

    def expand(self, users):
        meta = {**self.meta, "users": users}
        return files.expand(meta, self.blobs, self.root, self.passwd)

    def test_star_covers_login_users_that_already_have_the_config_dir(self):
        meta, blobs = self.expand(["*"])
        self.assertEqual(
            sorted(meta["files"]),
            ["/home/ann/.gemini/config/hooks.json", "/home/bob/.gemini/config/hooks.json"],
        )  # not cy (no dir), not svc (nologin), not root (uid 0)
        self.assertEqual(meta["issues"], [])
        self.assertEqual(set(blobs), set(meta["files"]))

    def test_apply_never_creates_a_home_directory(self):
        meta, blobs = self.expand(["*"])
        result = files.apply(meta, blobs, self.root, self.root / "backups")
        self.assertEqual(len(result["changed"]), 2)
        self.assertTrue((self.root / "home/ann/.gemini/config/hooks.json").is_file())
        self.assertFalse((self.root / "home/cy/.gemini").exists())
        self.assertEqual(files.diff(meta, blobs, self.root), {})

    def test_user_cannot_aim_root_at_another_file(self):
        secret = self.root / "etc/shadow"
        secret.parent.mkdir()
        secret.write_text("SECRET")
        hooks = self.root / "home/ann/.gemini/config/hooks.json"
        hooks.symlink_to(secret)  # the file itself
        config = self.root / "home/bob/.gemini/config"
        config.rmdir()
        config.symlink_to(self.root / "etc")  # its directory
        meta, blobs = self.expand(["*"])
        self.assertEqual(set(files.diff(meta, blobs, self.root).values()), {"unsafe"})
        result = files.apply(meta, blobs, self.root, self.root / "state/backups")
        self.assertEqual(result["changed"], {})
        self.assertEqual(sorted(result["issues"]), sorted("unsafe:" + p for p in meta["files"]))
        self.assertEqual(secret.read_text(), "SECRET")
        self.assertEqual([p.name for p in secret.parent.iterdir()], ["shadow"])
        self.assertFalse(any(p.is_file() for p in (self.root / "state").rglob("*")))

    def test_special_file_in_a_home_does_not_block(self):
        os.mkfifo(self.root / "home/ann/.gemini/config/hooks.json")
        meta, blobs = self.expand(["ann"])
        self.assertEqual(list(files.diff(meta, blobs, self.root).values()), ["unsafe"])

    def test_backups_are_private(self):
        hooks = self.root / "home/ann/.gemini/config/hooks.json"
        hooks.write_text("old")
        meta, blobs = self.expand(["ann"])
        state = self.root / "state"
        (state / "backups").mkdir(parents=True, mode=0o755)
        saved = files.apply(meta, blobs, self.root, state / "backups")["backup"]
        copy = Path(saved) / "home/ann/.gemini/config/hooks.json"
        self.assertEqual(copy.read_text(), "old")
        self.assertEqual(hooks.read_text(), "{}")
        for p, mode in [(state, 0o700), (state / "backups", 0o700), (copy, 0o600)]:
            self.assertEqual(p.stat().st_mode & 0o777, mode, p)

    def test_named_user_without_config_dir_is_reported(self):
        meta, _ = self.expand(["cy", "ann", "ghost"])
        self.assertEqual(list(meta["files"]), ["/home/ann/.gemini/config/hooks.json"])
        self.assertEqual(
            sorted(meta["issues"]),
            ["user-dir-missing:/home/cy/.gemini/config/hooks.json", "user-missing:ghost"],
        )
        self.assertEqual(sorted(files.secret_issues(meta, self.root)), sorted(meta["issues"]))

    def test_no_per_user_file_means_nothing_changes(self):
        meta = {"files": {"/etc/x": {"mode": 0o644, "restart": "file"}}, "users": []}
        self.assertEqual(
            files.expand(meta, {"/etc/x": b""}, self.root, self.passwd), (meta, {"/etc/x": b""})
        )

    def test_component_rejects_bad_users(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        root = Path(t.name) / "config"
        shutil.copytree("config/sites/example-odoo", root)
        for bad in ("[ann, '*']", "['A b']", "['*', '*x']"):
            text = (
                (root / "hosts/production.yaml")
                .read_text()
                .replace("users: ['*']", f"users: {bad}")
            )
            (root / "hosts/bad.yaml").write_text(text)
            with self.assertRaises(ValueError, msg=bad):
                render(load(root, "bad"))


class DriftTests(unittest.TestCase):
    """The 15-minute health check reports a managed file that was edited or removed."""

    def test_drift_issues_from_a_built_bundle(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        tmp = Path(t.name)
        pyz = tmp / "acme-ops.pyz"
        meta = {
            "files": {"/etc/x.json": {"mode": 0o644, "restart": "file"}},
            "dirs": {},
            "secrets": [],
            "commands": {},
            "users": [],
        }
        with zipfile.ZipFile(pyz, "w") as z:
            z.writestr("files.json", json.dumps(meta))
            z.writestr("files/etc/x.json", "{}")
        root = tmp / "root"
        (root / "etc").mkdir(parents=True)
        self.assertEqual(files.drift_issues(str(pyz), root, []), ["file:/etc/x.json"])  # missing
        (root / "etc/x.json").write_text("{}")
        (root / "etc/x.json").chmod(0o644)
        self.assertEqual(files.drift_issues(str(pyz), root, []), [])
        (root / "etc/x.json").write_text('{"hooks": {}}')  # someone emptied the hook
        self.assertEqual(files.drift_issues(str(pyz), root, []), ["file:/etc/x.json"])

    def test_no_bundle_no_issues(self):
        self.assertEqual(files.drift_issues("/nonexistent.pyz"), [])


if __name__ == "__main__":
    unittest.main()

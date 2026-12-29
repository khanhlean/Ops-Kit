import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from opskit.config import retention_entry
from opskit.tasks import retention


class RetentionTests(unittest.TestCase):
    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.root = Path(tmpdir.name).resolve() / "data"
        self.root.mkdir()

    def make(self, name, age, child_age=None):
        p = self.root / name
        p.mkdir()
        stamp = time.time() - 86400 * age
        if child_age is not None:
            (p / "file").write_text("x")
            child = time.time() - 86400 * child_age
            os.utime(p / "file", (child, child))
        os.utime(p, (stamp, stamp))
        return p

    def clean(self, apply=True, keep=0, limit=10, **extra):
        job = {
            "limit": limit,
            "paths": [{"path": str(self.root), "days": 7, "keep": keep, **extra}],
        }

        def remove(*args, **kwargs):
            path = Path(args[-1])
            shutil.rmtree(path) if path.is_dir() else path.unlink()

        with patch("opskit.tasks.run", remove):
            return retention(job, apply)

    def names(self):
        return sorted(p.name for p in self.root.iterdir())

    def test_preview_deletes_nothing(self):
        self.make("old", 30)
        report = self.clean(apply=False)
        self.assertEqual(report["paths"][str(self.root)]["delete"], ["old"])
        self.assertEqual(self.names(), ["old"])

    def test_age_keep_and_recent_content(self):
        self.make("older", 30)
        self.make("old", 20)
        self.make("changed-inside", 30, child_age=1)
        self.clean(keep=2)
        self.assertEqual(self.names(), ["changed-inside", "old"])

    def test_limit_takes_oldest_first(self):
        self.make("older", 30)
        self.make("old", 20)
        report = self.clean(limit=1)
        self.assertEqual(report["paths"][str(self.root)]["waiting"], 1)
        self.assertEqual(self.names(), ["old"])

    def test_match_limits_names_and_keep(self):
        for name, age in [("a.log.gz", 30), ("b.log.gz", 20), ("app.log", 30), ("C.LOG.GZ", 30)]:
            (self.root / name).write_text("x")
            stamp = time.time() - 86400 * age
            os.utime(self.root / name, (stamp, stamp))
        self.clean(keep=1, match="*.log.gz")
        self.assertEqual(self.names(), ["C.LOG.GZ", "app.log", "b.log.gz"])

    def test_links_are_left_alone(self):
        target = self.root.parent / "outside"
        target.mkdir()
        os.utime(target, (0, 0))
        (self.root / "link").symlink_to(target)
        self.clean()
        self.assertTrue(target.exists())
        self.assertEqual(self.names(), ["link"])

    def test_missing_folder_is_an_issue(self):
        self.root.rmdir()
        self.assertTrue(self.clean()["issues"])

    def test_broad_or_bad_entries_refused(self):
        for bad in ["/", "/home", "/home/alice", "/tmp", "/etc/nginx", "relative/x", "/srv/a/.."]:
            with self.assertRaises(ValueError, msg=bad):
                retention_entry({"path": bad, "days": 7})
        for bad in [
            {"days": 0},
            {"days": 7, "keep": -1},
            {"days": 7, "extra": 1},
            {"days": 7, "match": "a/*"},
        ]:
            with self.assertRaises(ValueError):
                retention_entry({"path": "/srv/app/data", **bad})
        retention_entry({"path": "/home/alice/backups", "days": 7})

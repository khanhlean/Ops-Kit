import re
import subprocess
import unittest
from pathlib import Path

LIST = Path(".private-names")  # git-ignored: one regular expression per line


@unittest.skipUnless(LIST.exists(), "no .private-names on this machine")
class PrivateNamesTests(unittest.TestCase):
    """Company names, domains and hosts must not reach the public repository. The list itself stays local."""

    def test_no_private_name_in_the_repository(self):
        names = [n for n in LIST.read_text().splitlines() if n.strip()]
        pattern = re.compile("|".join(names), re.I)
        listing = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        paths = [p for p in listing.split("\0") if p and Path(p).is_file()]
        self.assertTrue(paths)
        found = [
            f"{p}:{i}: {line.strip()[:80]}"
            for p in paths
            for i, line in enumerate(Path(p).read_text(errors="replace").splitlines(), 1)
            if pattern.search(line) or pattern.search(p)
        ]
        self.assertEqual(found, [])

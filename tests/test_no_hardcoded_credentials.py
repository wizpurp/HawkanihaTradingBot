import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERNS = {
    "Tradier-style token": re.compile(rb"""["'](?=[A-Za-z0-9]*[a-z])(?=[A-Za-z0-9]*[A-Z])(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]{28}["']"""),
    "Tradier account": re.compile(rb"\bVA\d{8}\b"),
    "GitHub token": re.compile(rb"\b(?:gh[pousr]_|github_pat_)\w{20,}"),
    "private key": re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY"),
}


class HardcodedCredentialTests(unittest.TestCase):
    def test_source_has_no_credentials(self):
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True)
        if listed.returncode == 0:
            paths = [ROOT / name for name in listed.stdout.decode().split("\0") if name]
        else:  # tests/run_isolated.py uses an exported copy without .git.
            paths = [p for p in ROOT.rglob("*") if p.name != ".env"]
        for path in paths:
            if not path.is_file():
                continue
            content = path.read_bytes()
            for label, pattern in PATTERNS.items():
                # Never print the matched value.
                self.assertIsNone(pattern.search(content), f"{label} in {path.relative_to(ROOT)}")


if __name__ == "__main__":
    unittest.main()

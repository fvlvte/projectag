"""Verify repository resolution and reject hard-coded legacy repository URLs."""

import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / ".github/scripts"))

from github_repository import repository_slug

# Include URL and regex spellings without embedding a literal slug.
LEGACY_OWNER = "fvlvte"
LEGACY_REPO = "projectag"
POLICY_PATH = b".github/public-guard.json"
LEGACY_PATTERN = LEGACY_OWNER + r"(/|\\/|%2f)" + LEGACY_REPO


def legacy_references(root):
    # A CI carrier branch holds encrypted copies of .github files in .claude-ci under other names.
    result = subprocess.run(
        ["git", "grep", "-IilzE", LEGACY_PATTERN, "--", ".", ":!.claude-ci"],
        cwd=root, capture_output=True, check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(f"git grep failed with exit code {result.returncode}")
    paths = result.stdout.rstrip(b"\0").split(b"\0") if result.stdout else []
    if POLICY_PATH in paths:
        # The guard selects its explicit repository policy by this key.
        # Every other occurrence in that file is still subject to this check.
        policy = json.loads((root / os.fsdecode(POLICY_PATH)).read_text())
        policy.get("repositories", {}).pop(f"{LEGACY_OWNER}/{LEGACY_REPO}", None)
        if not re.search(LEGACY_PATTERN, json.dumps(policy), re.IGNORECASE):
            paths.remove(POLICY_PATH)
    return paths


class RepositoryGuard(unittest.TestCase):
    def test_tracked_tree_uses_repository_context(self):
        paths = legacy_references(ROOT)
        self.assertFalse(paths, f"{len(paths)} tracked files hard-code the legacy repository")

    def test_detects_new_literal_url_and_escaped_fixture(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            subprocess.run(["git", "init", "-q", root], check=True)
            urls = root / "urls.txt"
            for separator in ("/", r"\/", "%2F"):
                with self.subTest(separator=separator):
                    urls.write_text(f"https://github.com/{LEGACY_OWNER.upper()}{separator}{LEGACY_REPO}")
                    subprocess.run(["git", "add", urls.name], cwd=root, check=True)
                    self.assertEqual(legacy_references(root), [b"urls.txt"])
            (root / ".claude-ci").mkdir()
            urls.rename(root / ".claude-ci/00001")
            subprocess.run(["git", "add", "-A"], cwd=root, check=True)
            self.assertEqual(legacy_references(root), [])
            urls.write_text("https://github.com/<owner>/<repo>")
            subprocess.run(["git", "add", urls.name], cwd=root, check=True)
            self.assertEqual(legacy_references(root), [])


class RepositoryContext(unittest.TestCase):
    def test_actions_precedes_origin_and_empty_context_uses_origin(self):
        with tempfile.TemporaryDirectory() as scratch:
            subprocess.run(["git", "init", "-q", scratch], check=True)
            subprocess.run(
                ["git", "remote", "add", "origin", "git@github.com:example-org/origin-game.git"],
                cwd=scratch, check=True,
            )
            with patch.dict(os.environ, {"GITHUB_REPOSITORY": "example-org/actions-game"}):
                self.assertEqual(repository_slug(scratch), "example-org/actions-game")
            with patch.dict(os.environ, {"GITHUB_REPOSITORY": ""}):
                self.assertEqual(repository_slug(scratch), "example-org/origin-game")
                subprocess.run(
                    ["git", "remote", "set-url", "origin", "https://example.invalid/x/y.git"],
                    cwd=scratch, check=True,
                )
                with self.assertRaisesRegex(ValueError, "configure a GitHub origin"):
                    repository_slug(scratch)
            with patch.dict(os.environ, {"GITHUB_REPOSITORY": "https://github.com/x/y"}):
                with self.assertRaisesRegex(ValueError, "Set GITHUB_REPOSITORY"):
                    repository_slug(scratch)


if __name__ == "__main__":
    unittest.main()

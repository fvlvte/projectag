"""Exercise the public guard against objects in disposable Git repositories."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
MAGIC = b"\0GITCRYPT\0"
ATTRIBUTES = "**/* filter=git-crypt\n.github/** !filter\n.gitattributes !filter\n"


class GitCryptGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="public-guard-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        scripts = self.repo / ".github/scripts"
        scripts.mkdir(parents=True)
        for name in ("public-guard.py", "guard_common.py", "check-gitcrypt.py"):
            shutil.copyfile(SCRIPTS / name, scripts / name)
        self.entry = scripts / "public-guard.py"
        policy = {
            "plaintext_paths": [
                {"path": ".gitattributes", "reason": "Public attributes for this fixture."},
                {"path": ".github/**", "reason": "GitHub reads these fixtures."},
            ],
            "checks": {"gitcrypt": {}},
        }
        self.write(".github/public-guard.json", json.dumps(policy))
        self.write(".gitattributes", ATTRIBUTES)
        self.write("private.txt", MAGIC + b"fixture ciphertext")
        self.base = self.commit()

    def git(self, *args):
        command = ["git", "-C", str(self.repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, path, content):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode() if isinstance(content, str) else content)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "Fixture change")
        return self.git("rev-parse", "HEAD")

    def guard(self, *args, stdin=None, extra_env=None):
        env = {**os.environ, **(extra_env or {})}
        env.pop("GITCRYPT_KEY_B64", None)
        return subprocess.run(
            [sys.executable, "-B", str(self.entry), *args],
            input=stdin, env=env, text=True, capture_output=True,
        )

    def assert_finding(self, result, rule):
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(rule, result.stderr)

    def test_clean_ciphertext_and_plaintext_exception_pass(self):
        self.write("nested/covered.txt", MAGIC + b"another ciphertext")
        self.write(".github/metadata.txt", "public content")
        self.commit()
        result = self.guard("--range", f"{self.base}..HEAD")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1 commits clean", result.stdout)

    def test_repaired_tip_still_rejects_intermediate_plaintext_without_echo(self):
        self.write("synthetic-private-label.txt", "synthetic-private-body")
        bad = self.commit()
        self.write("synthetic-private-label.txt", MAGIC + b"ciphertext")
        self.commit()
        result = self.guard("--range", f"{self.base}..HEAD")
        self.assert_finding(result, "plaintext where ciphertext is required")
        self.assertIn(bad[:12], result.stderr)
        self.assertNotIn("synthetic-private", result.stdout + result.stderr)

    def test_attribute_edit_uncovers_unchanged_ciphertext(self):
        self.write(".gitattributes", ATTRIBUTES + "private.txt !filter\n")
        self.commit()
        self.assert_finding(self.guard("--range", f"{self.base}..HEAD"), "file uncovered by git-crypt")

    def test_local_attributes_cannot_hide_the_committed_filter(self):
        self.write(".gitattributes", ATTRIBUTES + "private.txt -filter\n")
        self.commit()
        self.write(".git/info/attributes", "private.txt filter=git-crypt\n")
        self.write(".gitattributes", ATTRIBUTES)
        self.assert_finding(self.guard("--range", f"{self.base}..HEAD"), "file uncovered by git-crypt")

    def test_inherited_plaintext_is_rejected_even_without_a_change_to_the_file(self):
        self.write("private.txt", "fixture plaintext")
        bad_base = self.commit()
        self.write(".github/metadata.txt", "public content")
        self.commit()
        self.assert_finding(self.guard("--range", f"{bad_base}..HEAD"), "plaintext where ciphertext is required")

    def test_empty_blob_must_be_encrypted(self):
        self.write("empty.txt", b"")
        self.commit()
        self.assert_finding(self.guard("--range", f"{self.base}..HEAD"), "plaintext where ciphertext is required")

    def test_encrypted_empty_file_is_refused(self):
        nonce = b"n" * 12
        self.write("nearly-empty.txt", MAGIC + nonce + b"x")
        self.commit()
        clean = self.guard("--range", f"{self.base}..HEAD")
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.write("empty.txt", MAGIC + nonce)
        self.commit()
        self.assert_finding(self.guard("--range", f"{self.base}..HEAD"), "empty file cannot be stored encrypted")

    def test_symlink_cannot_claim_encryption(self):
        (self.repo / "link.txt").symlink_to("private.txt")
        self.commit()
        self.assert_finding(self.guard("--range", f"{self.base}..HEAD"), "plaintext where ciphertext is required")

    def test_ciphertext_in_public_exception_is_refused(self):
        self.write(".github/unreadable.txt", MAGIC + b"ciphertext")
        self.commit()
        self.assert_finding(self.guard("--range", f"{self.base}..HEAD"), "ciphertext where GitHub needs plaintext")

    def test_git_pre_push_uses_advertised_destination_and_checks_new_ref(self):
        remote = self.root / "empty.git"
        self.git("init", "-q", "--bare", str(remote))
        self.write("private.txt", "fixture plaintext")
        head = self.commit()
        self.git("update-ref", "refs/remotes/origin/main", head)
        update = f"refs/heads/main {head} refs/heads/main {'0' * len(head)}\n"
        result = self.guard("--pre-push", str(remote), stdin=update)
        self.assert_finding(result, "plaintext where ciphertext is required")

    def test_git_pre_push_handles_existing_commit_tag_and_deletion(self):
        remote = self.root / "published.git"
        self.git("clone", "-q", "--bare", str(self.repo), str(remote))
        self.git("tag", "-a", "-m", "Milestone", "milestone")
        tag = self.git("rev-parse", "milestone")
        zeros = "0" * len(tag)
        updates = (
            f"refs/tags/milestone {tag} refs/tags/milestone {zeros}\n"
            f"(delete) {zeros} refs/heads/old {self.base}\n"
        )
        result = self.guard("--pre-push", str(remote), stdin=updates)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 commits clean", result.stdout)

    def test_workflow_event_scans_every_commit_and_redacts_ref(self):
        self.write("private.txt", "fixture plaintext")
        self.commit()
        self.write("private.txt", MAGIC + b"ciphertext")
        head = self.commit()
        event = self.root / "event.json"
        event.write_text(json.dumps({"before": self.base, "after": head}))
        result = self.guard(
            "--event", str(event), extra_env={"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/synthetic-label"},
        )
        self.assert_finding(result, "plaintext where ciphertext is required")
        self.assertNotIn("synthetic-label", result.stderr)


if __name__ == "__main__":
    unittest.main()

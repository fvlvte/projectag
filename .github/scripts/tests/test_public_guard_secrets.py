"""Exercise whole committed file versions and path-scoped constant review."""

from __future__ import annotations

import hashlib
import importlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import guard_common as common

guard = importlib.import_module("check-plaintext-secrets")


class SecretTests(unittest.TestCase):
    def setUp(self):
        self.policy = common.load_policy(SCRIPTS.parents[1])

    def test_provider_shapes_and_entropy(self):
        # Assemble synthetic samples so the fixture itself stays publishable.
        value = hashlib.sha256(b"public fixture").hexdigest()
        for payload, expected in [
            ("-----BEGIN " + "OPENSSH PRIVATE KEY-----", "private-key"),
            ("ASIA" + "Z" * 16, "aws-key-id"), ("ghp_" + "x" * 24, "github-token"),
            ("sk-proj-" + "X" * 30, "model-provider-key"), ("xoxb-" + "X" * 30, "slack-token"),
            ("npm_" + "A" * 32, "registry-token"), ("{\u0022password\u0022: \u0022" + value + "\u0022}", "secret-assignment"),
            ("api_token: |-\n    " + value, "secret-assignment"), ("KEY=" + value, "secret-assignment"),
            ('api_secret: str = "' + value + '"', "secret-assignment"),
        ]:
            for encoding in ("utf-8", "utf-16"):
                self.assertIn(expected, guard.scan(payload.encode(encoding), ".github/job", self.policy))
        self.assertEqual(guard.scan(b"token: ${{ secrets.TEST_TOKEN }}", ".github/job", self.policy), set())

    def test_allowlist_is_scoped_to_exact_value_path_and_rule(self):
        value = hashlib.sha256(b"").hexdigest()
        text = ("key=" + value).encode()
        path = ".github/scripts/r2_client.py"
        self.assertEqual(guard.scan(text, path, self.policy), set())
        self.assertIn("secret-assignment", guard.scan(text, ".github/workflows/job.yml", self.policy))
        self.assertIn("secret-assignment", guard.scan(text[:-1] + b"0", path, self.policy))

    def test_range_catches_removed_workflow_key_and_scans_root_commit(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            def git(*args):
                return subprocess.run(["git", "-c", "user.name=Person", "-c",
                                       "user.email=person@users.noreply.github.com", "-c", "commit.gpgsign=false", *args],
                                      cwd=repo, capture_output=True, check=True, text=True).stdout.strip()
            git("init", "-q")
            workflow = repo / ".github/workflows/work.yml"
            workflow.parent.mkdir(parents=True)
            token = "ghp_" + "X" * 24
            title = "Unannounced Example"
            code = "example-codename"
            rules = repo / self.policy.needles_file
            rules.parent.mkdir(parents=True, exist_ok=True)
            rules.write_text(f"private-title\t{title}\nprivate-title-code\traw:{code}\n")
            workflow.write_text(f"name: {title.upper()}\nenv:\n  TEST_TOKEN: {token}")
            named_workflow = workflow.with_name(f"{code}.yml")
            named_workflow.write_text("name: Scheduled checks\n")
            encrypted = repo / "payloads" / f"prefix-{code}suffix.bin"
            encrypted.parent.mkdir()
            encrypted.write_bytes(common.CRYPT_MAGIC + token.encode() + title.encode())
            self.assertFalse(self.policy.is_plaintext(encrypted.relative_to(repo).as_posix()))
            git("add", ".")
            git("commit", "-qm", "first")
            first = git("rev-parse", "HEAD")
            workflow.unlink()
            named_workflow.unlink()
            git("commit", "-qam", "second")
            last = git("rev-parse", "HEAD")
            # The encrypted file was inherited unchanged by this commit.
            self.assertEqual(guard.check([], [last], self.policy, repo, None), [
                common.Finding("repository path", "private-title-code"),
            ])
            found = guard.check([], [first, last], self.policy, repo, None)
            self.assertIn(common.Finding("plaintext file", "github-token"), found)
            self.assertIn(common.Finding("plaintext file", "private-title"), found)
            self.assertIn(common.Finding("repository path", "private-title-code"), found)
            for private_value in (token, title, code):
                self.assertNotIn(private_value, str(found))
            self.assertNotIn(workflow.name, str(found))


if __name__ == "__main__":
    unittest.main()

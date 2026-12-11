"""Test the registered text guard on real commit, ref and tag objects."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import guard_common as common

guard = importlib.import_module("check-public-text")
ADDRESS = "person@users.noreply.github.com"
SUBJECT = "lane(ci): test public metadata"


class TextTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "-q")
        self.policy = common.load_policy(SCRIPTS.parents[1])
        self.rules = common.parse_needles("private-host\tfixturehost\nprivate-lane\tfixturelane")
        self.needles = common.Needles(True, self.rules)
        path = self.repo / self.policy.needles_file
        path.parent.mkdir(parents=True)
        path.write_text("private-host\tfixturehost\nprivate-lane\tfixturelane")

    def git(self, *args, **identity):
        env = {**os.environ, "GIT_AUTHOR_NAME": "Person", "GIT_COMMITTER_NAME": "Person",
               "GIT_AUTHOR_EMAIL": ADDRESS, "GIT_COMMITTER_EMAIL": ADDRESS, **identity}
        return subprocess.run(["git", "-C", str(self.repo), "-c", "commit.gpgsign=false", *args],
                              capture_output=True, check=True, text=True, env=env).stdout.strip()

    def commit(self, message=SUBJECT, **identity):
        self.git("commit", "-qm", message, "--allow-empty", **identity)
        return self.git("rev-parse", "HEAD")

    def check(self, ref, oid, commits, slug="strict/repo"):
        return guard.check([common.Update(ref, oid)], commits, self.policy, self.repo, slug)

    def test_safe_commit_and_ref(self):
        sha = self.commit(SUBJECT + "\n\nCite <" + ADDRESS + ">.\n127.0.4.5\n0.0.0.0")
        self.assertEqual(self.check("refs/heads/topic", sha, [sha]), [])

    def test_every_commit_and_identity_checked_with_fixed_labels(self):
        personal = "personal" + "@example.invalid"
        first = self.commit(SUBJECT + "\n\n" + "/Us" + "ers/person", GIT_AUTHOR_EMAIL=personal,
                            GIT_COMMITTER_NAME="fixturehost", GIT_COMMITTER_EMAIL=personal)
        last = self.commit()
        found = self.check("refs/heads/topic-fixturelane", last, [first, last])
        for field, rule in [("author email", "github-noreply-required"), ("committer email", "github-noreply-required"),
                            ("committer name", "private-host"), ("branch name", "private-lane"),
                            ("commit message", "local-path")]:
            self.assertIn(common.Finding(field, rule), found)
        for forbidden in (personal, "fixturehost", "fixturelane", "/Us" + "ers/person"):
            self.assertNotIn(forbidden, str(found))

    def test_generic_with_locked_needles(self):
        path = self.repo / self.policy.needles_file
        path.write_bytes(common.CRYPT_MAGIC + bytes(40))
        sha = self.commit(SUBJECT + "\n\n" + "203.0." + "113.33")
        with mock.patch.object(common, "crypt_key", return_value=None):
            self.assertIn(common.Finding("commit message", "ipv4-address"), self.check("refs/heads/tmp", sha, [sha]))

    def test_text_rules(self):
        for text, rule in [(r"C:\Users\person", "local-path"), ("/ho" + "me/person", "local-path"),
                           ("x" + "@example.invalid", "email-address"),
                           ("ghp_" + "X" * 24, "github-token"), ("ref/fixturehost", "private-host")]:
            with self.subTest(rule=rule):
                self.assertIn(common.Finding("label", rule), guard.public_field("label", text, self.needles, True))

    def test_limits_count_internal_blank_lines(self):
        short = SUBJECT + "x" * (72 - len(SUBJECT))
        def rules(msg):
            return {f.rule for f in guard.message_fields(msg, self.needles, True, True, False)}
        self.assertFalse(rules(short + "\n\none\n\nthree\n"))
        self.assertIn("subject-length", rules(short + "x"))
        self.assertIn("body-lines", rules(SUBJECT + "\n\none\n\nthree\nfour\n"))
        self.assertIn("subject-format", rules("bad subject"))

    def test_ci_subject_exception_only_on_synthetic_tip(self):
        first = self.commit("ci: run checks")
        last = self.commit("ci-shards-8: check gates")
        ref = "refs/heads/claude/ci/lane"
        self.assertEqual(self.check(ref, last, [last]), [])
        for branch in ("refs/heads/main", "refs/heads/claude/ci-other/lane", "refs/tags/claude/ci/lane"):
            self.assertIn(common.Finding("commit subject", "subject-format"), self.check(branch, last, [last]))
        self.assertIn(common.Finding("commit subject", "subject-format"), self.check(ref, last, [first, last]))
        self.assertIn(common.Finding("commit subject", "subject-format"), guard.message_fields(
            "ci-shards-9: check gates", self.needles, True, True, True))

    def test_agent_attribution_is_repository_scoped(self):
        bot = "helper[bot]@users.noreply.github.com"
        sha = self.commit(SUBJECT + "\n\nCo-Authored-By: Codex <" + ADDRESS + ">", GIT_AUTHOR_EMAIL=bot)
        older_repo, = (
            slug for slug in self.policy.repositories if not self.policy.no_agent_trailers(slug)
        )
        self.assertEqual(self.check("refs/heads/topic", sha, [sha], older_repo), [])
        found = self.check("refs/heads/topic", sha, [sha])
        self.assertIn(common.Finding("commit message", "agent-coauthor"), found)
        self.assertIn(common.Finding("author email", "agent-address"), found)
        for name in ("Claude", "Cursor", "Paperclip", "Copilot", "Grok", "helper[bot]"):
            msg = SUBJECT + "\n\nCo-authored-by: " + name + " <" + ADDRESS + ">"
            self.assertIn(common.Finding("commit message", "agent-coauthor"),
                          guard.message_fields(msg, self.needles, True, True, False))

    def test_nested_annotated_tag_and_lightweight_tag(self):
        sha = self.commit()
        self.git("tag", "-a", "fixturelane", "-m", "one\ntwo", sha)
        self.git("tag", "-a", "outer", "-m", "short", "fixturelane")
        outer = self.git("rev-parse", "refs/tags/outer")
        found = self.check("refs/tags/outer", outer, [])
        self.assertIn(common.Finding("tag name", "private-lane"), found)
        self.assertIn(common.Finding("tag message", "tag-message-lines"), found)
        self.assertEqual(self.check("refs/tags/v1", sha, []), [])

    def test_release_publisher_stdin_contract_and_redacted_output(self):
        def release(title, body):
            return subprocess.run([sys.executable, "-B", str(SCRIPTS / "check-public-text.py"), "--release-json",
                                   "--repository", "strict/repo"], text=True, input=json.dumps(dict(title=title, body=body)),
                                  capture_output=True)
        self.assertEqual(release("v1", "").returncode, 0)
        for title, body, rule in [("v1", " ", "empty-body-required"), ("v1\nv2", "", "short-title-required"),
                                  ("v1", "ghp_" + "X" * 24, "github-token")]:
            result = release(title, body)
            self.assertEqual(result.returncode, 1)
            self.assertIn(rule, result.stderr)
            self.assertNotIn("X" * 24, result.stderr)


if __name__ == "__main__":
    unittest.main()

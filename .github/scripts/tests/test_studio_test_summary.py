"""Exercise the public projection of a private Studio test log."""

import os
import subprocess
import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "studio-test-summary.py"


def report(log, *, suite=None):
    env = os.environ.copy()
    if suite is None:
        env.pop("SUITE", None)
    else:
        env["SUITE"] = suite
    done = subprocess.run(
        [sys.executable, "-B", "-W", "error", str(SCRIPT)],
        input=log, capture_output=True, env=env, check=True,
    )
    return done.stdout.decode("ascii").splitlines()


class StudioTestSummaryTests(unittest.TestCase):
    def test_compile_errors_and_linker_warning_have_fixed_output(self):
        self.assertEqual(report(
            b'\x1b[33mwarning\x1b[0m: linker output: ld: warning: __eh_frame section too large, in /private/suite\n'
            b'error: could not compile `harmony-studio` (lib test) due to 1 previous error\n'
            b'error: could not compile `studio-runner` (bin "studio-runner") due to 2 previous errors\n'
            b'\x1b[1;31merror\x1b[0m: could not compile `studio-runner` (bin "studio-runner" test)\n'
            b'error: linking with cc failed: exit status: 1\n'
            b'  = note: /private/objects and asset names\n'
            b'warning: some new warning\n'
        ), [
            "Linker warning: __eh_frame section too large",
            "error: could not compile `harmony-studio` (lib test)",
            "error: could not compile `studio-runner` (bin)",
            "error: could not compile `studio-runner` (bin test)",
            "3 further lines of the compiler are hidden",
        ])

    def test_window_closes_every_suite_explicitly(self):
        for outcome, count in (("passed with 12 tests", 12), ("failed with 2 tests", 2), ("failed with 0 tests", 0)):
            with self.subTest(outcome=outcome):
                block = [
                    "studio.window.process: window::assets::tests::installed did not build",
                    f"studio.window.process: studio_e2e {outcome}",
                    f"studio.window.process: {count} tests ran on Darwin; left out: scripted_todo_on_the_mac, "
                    "which needs a visible window",
                ]
                log = "\r\n".join(["studio.window.process: outcomes", *block]).encode()
                self.assertEqual(report(log, suite="studio.window.process"), block)
        builder_failed = [
            "studio.window.process: the builder did not build, so no test ran",
            "studio.window.process: window::assets::tests::installed did not build",
            "studio.window.process: studio_e2e did not build",
        ]
        log = "\n".join(["studio.window.process: outcomes", *builder_failed]).encode()
        self.assertEqual(report(log, suite="studio.window.process"), builder_failed)

    def test_foreign_suite_and_private_details_remain_hidden(self):
        self.assertEqual(report(
            b"studio.window.process: other_suite passed with 12 tests\n"
            b"studio.window.process: studio_e2e failed with 1 tests /private/project\n"
            b"studio.window.process: studio_e2e passed with 0 tests\n"
            b"error: could not compile `/private/project` (lib)\n"
            b"error: could not compile `ghp_example0123456789` (lib)\n"
            b"error: could not compile `harmony-studio` (test \"/private/suite\")\n"
        ), ["6 further lines of the compiler are hidden"])

    def test_unknown_crate_names_are_hidden_after_a_plausible_footer(self):
        self.assertEqual(report(
            b"running 1 test\n"
            b"test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
            b"error: could not compile `sk_live_synthetic_fixture` (lib)\n"
            b"error: could not compile `unlisted-fixture-package` (lib)\n"
            b"error: could not compile `serde` (lib)\n"
        ), [
            "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out",
            "error: could not compile `serde` (lib)",
            "2 further lines of the compiler are hidden",
        ])

    def test_abort_does_not_hide_the_next_build_or_the_closing_block(self):
        self.assertEqual(report(
            b"studio.window.process: building suite\n"
            b"running 14 tests\n"
            b"studio.window.process: studio_e2e passed with 99 tests\n"
            b"studio.window.process: building suite\n"
            b'error: could not compile `harmony-studio` (test "studio_e2e")\n'
            b"studio.window.process: outcomes\n"
            b"studio.window.process: window::assets::tests::installed failed with 14 tests\n"
            b"studio.window.process: studio_e2e did not build\n"
            b"studio.window.process: 14 tests ran on Darwin; left out: scripted_todo_on_the_mac, "
            b"which needs a visible window\n",
            suite="studio.window.process",
        ), [
            "error: could not compile `harmony-studio` (test)",
            "studio.window.process: window::assets::tests::installed failed with 14 tests",
            "studio.window.process: studio_e2e did not build",
            "studio.window.process: 14 tests ran on Darwin; left out: scripted_todo_on_the_mac, "
            "which needs a visible window",
        ])

    def test_test_stdout_cannot_publish_compiler_or_window_lines(self):
        self.assertEqual(report(
            b"running 1 test\n"
            b"test suite::fixture ... FAILED\n"
            b"failures:\n"
            b"---- suite::fixture stdout ----\n"
            b"studio.window.process: studio_e2e failed with 1 tests\n"
            b"error: could not compile `harmony-studio` (lib)\n"
            b"failures:\n"
            b"    suite::fixture\n"
            b"test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n"
        ), [
            "suite::fixture",
            "test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out",
        ])

    def test_runner_and_worker_ignore_wrapper_markers_in_test_output(self):
        result = b"test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out\n"
        log = (
            b"running 1 test\n"
            b"test suite::fixture ... FAILED\n"
            b"failures:\n"
            b"---- suite::fixture stdout ----\n"
            b"studio.window.process: outcomes\n"
            b"studio.window.process: window::assets::tests::installed did not build\n"
            b"studio.window.process: studio_e2e did not build\n"
            b"studio.window.process: 0 tests ran on Darwin; left out: scripted_todo_on_the_mac, "
            b"which needs a visible window\n"
            b"studio.window.process: building suite\n"
            b"running 1 test\n"
            b"test synthetic_private_fixture ... FAILED\n"
            b"failures:\n"
            b"    synthetic_private_fixture\n"
            + result + b"failures:\n    suite::fixture\n" + result
        )
        for suite in ("test.studio-runner", "test.studio-worker", None):
            with self.subTest(suite=suite):
                self.assertEqual(report(log, suite=suite), ["suite::fixture", result.decode("ascii").rstrip()])


if __name__ == "__main__":
    unittest.main()

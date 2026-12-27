"""Exercise the public projection of a private Studio test log."""

import importlib.util
import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "studio-test-summary.py"
SPEC = importlib.util.spec_from_file_location("studio_test_summary", SCRIPT)
summary = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(summary)


def report(log):
    output = io.StringIO()
    with redirect_stdout(output):
        summary.report(io.BytesIO(log))
    return output.getvalue().splitlines()


class StudioTestSummaryTests(unittest.TestCase):
    def test_compile_errors_and_linker_warning_have_fixed_output(self):
        self.assertEqual(report(
            b'warning: linker output: ld: warning: __eh_frame section too large, in /private/suite\n'
            b'error: could not compile `harmony-studio` (lib test) due to 1 previous error\n'
            b'error: could not compile `studio-runner` (bin "studio-runner") due to 2 previous errors\n'
            b'error: linking with cc failed: exit status: 1\n'
            b'  = note: /private/objects and asset names\n'
            b'warning: some new warning\n'
        ), [
            "Linker warning: __eh_frame section too large",
            "error: could not compile `harmony-studio` (lib test)",
            "error: could not compile `studio-runner` (bin)",
            "3 further lines of the compiler are hidden",
        ])

    def test_window_closes_every_suite_explicitly(self):
        self.assertEqual(report(
            b"studio.window.process: window::assets::tests::installed did not build\r\n"
            b"studio.window.process: studio_e2e passed with 12 tests\n"
            b"studio.window.process: studio_e2e failed with 2 tests\n"
            b"studio.window.process: studio_e2e failed with 0 tests\n"
            b"studio.window.process: the builder did not build, so no test ran\n"
            b"studio.window.process: 12 tests ran on Darwin; left out: scripted_todo_on_the_mac, "
            b"which needs a visible window\n"
        ), [
            "studio.window.process: window::assets::tests::installed did not build",
            "studio.window.process: studio_e2e passed with 12 tests",
            "studio.window.process: studio_e2e failed with 2 tests",
            "studio.window.process: studio_e2e failed with 0 tests",
            "studio.window.process: the builder did not build, so no test ran",
            "studio.window.process: 12 tests ran on Darwin; left out: scripted_todo_on_the_mac, "
            "which needs a visible window",
        ])

    def test_foreign_suite_and_private_details_remain_hidden(self):
        self.assertEqual(report(
            b"studio.window.process: other_suite passed with 12 tests\n"
            b"studio.window.process: studio_e2e failed with 1 tests /private/project\n"
            b"studio.window.process: studio_e2e passed with 0 tests\n"
            b"error: could not compile `/private/project` (lib)\n"
            b"error: could not compile `ghp_example0123456789` (lib)\n"
            b"error: could not compile `harmony-studio` (test \"/private/suite\")\n"
        ), ["6 further lines of the compiler are hidden"])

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


if __name__ == "__main__":
    unittest.main()

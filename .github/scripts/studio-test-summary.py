"""Publish selected Studio test and build diagnostics from a private log."""

import os
import re
import sys
import tomllib
from functools import cache
from pathlib import Path

START = re.compile(rb"running ([0-9]{1,7}) tests?")
NAME = rb"[a-zA-Z_][a-zA-Z_0-9]*(?:::[a-zA-Z_][a-zA-Z_0-9]*)*"
FAILED = re.compile(rb"test (" + NAME + rb")(?: - should panic)? \.\.\. FAILED")
RESULT = re.compile(
    rb"test result: (ok|FAILED)\. ([0-9]{1,7}) passed; ([0-9]{1,7}) failed; "
    rb"([0-9]{1,7}) ignored; ([0-9]{1,7}) measured; [0-9]{1,7} filtered out"
    rb"(?:; finished in [0-9]{1,7}\.[0-9]{2}s)?"
)
COUNT = rb"[0-9]{1,7}"
PREFIX = b"studio.window.process: "
BUILDING = PREFIX + b"building suite"
OUTCOMES = PREFIX + b"outcomes"
WINDOW = re.escape(PREFIX)
SUITES = (b"window::assets::tests::installed", b"studio_e2e")
CLOSING = re.compile(
    WINDOW + rb"(" + b"|".join(SUITES) + rb") (?:passed with [1-9][0-9]{0,6} tests|failed with "
    + COUNT + rb" tests|did not build)"
)
TOTAL = re.compile(
    WINDOW + COUNT + rb" tests ran on (?:"
    rb"Darwin; left out: scripted_todo_on_the_mac, which needs a visible window|"
    rb"Linux; left out: scripted_todo_on_the_mac and every test that compiles a game, which need a Mac|"
    rb"(?:Windows|another system); left out: both suites, which need macOS or Linux; "
    rb"the builder and the test programs were only built)"
)
BUILDER_FAILED = b"studio.window.process: the builder did not build, so no test ran"
CRATE = rb"[a-zA-Z][a-zA-Z0-9_-]{0,63}"
COMPILE = re.compile(
    rb"error: could not compile `(?P<crate>" + CRATE + rb")` "
    rb"\((?:bin(?: \"" + CRATE + rb"\"(?P<binary_test> test)?)?|"
    rb"(?P<kind>lib test|lib|test|example|bench|build script)(?: \"" + CRATE + rb"\")?)\)"
    rb"(?: due to [0-9]{1,7} previous errors?)?(?:; [0-9]{1,7} warnings? emitted)?"
)
COLOR = re.compile(rb"\x1b\[[0-9;:]*m")
LINKER = re.compile(
    rb"(?:(?:error|warning): linker output: |  = note: )?"
    rb"ld: warning: __eh_frame section too large(?:[ ,:].*)?"
)


@cache
def package_names():
    root = Path(__file__).resolve().parents[2]
    names = set()
    for workspace in ("tools/agx", "tools/studio-runner", "tools/studio-worker", "crates/harmony-studio", "crates/harmony-drive"):
        with (root / workspace / "Cargo.lock").open("rb") as lock:
            names.update(package["name"] for package in tomllib.load(lock)["package"])
    return names


def diagnostic(line):
    line = COLOR.sub(b"", line)
    if (match := COMPILE.fullmatch(line)) and (crate := match["crate"].decode("ascii")) in package_names():
        kind = match["kind"] or (b"bin test" if match["binary_test"] else b"bin")
        return f"error: could not compile `{crate}` ({kind.decode('ascii')})"
    if LINKER.fullmatch(line):
        return "Linker warning: __eh_frame section too large"
    return None


def closing_block(lines):
    first, second, third = (next(lines, b"") for _ in range(3))
    block = first, second, third
    if first == BUILDER_FAILED:
        valid = block[1:] == tuple(PREFIX + suite + b" did not build" for suite in SUITES)
    else:
        valid = TOTAL.fullmatch(third) and all(
            (match := CLOSING.fullmatch(line)) and match[1] == suite
            for line, suite in zip(block[:2], SUITES, strict=True)
        )
    if valid:
        for line in block:
            print(line.decode("ascii"))
        return 0
    return sum(bool(line.strip()) for line in block)


def report(stream, *, suite=None):
    window_process = suite == "studio.window.process"
    total = None
    hidden = 0
    lines = (raw.removesuffix(b"\n").removesuffix(b"\r") for raw in stream)
    for line in lines:
        if window_process and line in (BUILDING, OUTCOMES):
            total = None
            if line == OUTCOMES:
                hidden += closing_block(lines)
            continue
        if total is None:
            if start := START.fullmatch(line):
                total = int(start[1])
                cases = set()
                footer = None
            elif safe := diagnostic(line):
                print(safe)
            elif line.strip():
                hidden += 1
            continue
        # The stdout section can itself contain plausible test names and counts.
        if line == b"failures:":
            footer = set()
        elif footer is None and (failed := FAILED.fullmatch(line)):
            cases.add(failed[1])
        elif footer is not None and line.startswith(b"    ") and line[4:] in cases:
            footer.add(line[4:])
        elif result := RESULT.fullmatch(line):
            if sum(map(int, result.groups()[1:])) != total:
                continue
            if result[1] == b"FAILED":
                if not cases or cases != footer or len(cases) != int(result[3]):
                    continue
                for case in sorted(cases):
                    print(case.decode("ascii"))
            elif cases or footer is not None or int(result[3]):
                continue
            print(line.decode("ascii"))
            total = None
    if hidden:
        noun = "line" if hidden == 1 else "lines"
        verb = "is" if hidden == 1 else "are"
        print(f"{hidden} further {noun} of the compiler {verb} hidden")


if __name__ == "__main__":
    report(sys.stdin.buffer, suite=os.environ.get("SUITE"))

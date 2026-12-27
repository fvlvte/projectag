"""Publish selected Studio test and build diagnostics from a private log."""

import re
import sys

START = re.compile(rb"running ([0-9]{1,7}) tests?")
NAME = rb"[a-zA-Z_][a-zA-Z_0-9]*(?:::[a-zA-Z_][a-zA-Z_0-9]*)*"
FAILED = re.compile(rb"test (" + NAME + rb")(?: - should panic)? \.\.\. FAILED")
RESULT = re.compile(
    rb"test result: (ok|FAILED)\. ([0-9]{1,7}) passed; ([0-9]{1,7}) failed; "
    rb"([0-9]{1,7}) ignored; ([0-9]{1,7}) measured; [0-9]{1,7} filtered out"
    rb"(?:; finished in [0-9]{1,7}\.[0-9]{2}s)?"
)
COUNT = rb"[0-9]{1,7}"
WINDOW = rb"studio\.window\.process: "
SUITE = rb"(?:window::assets::tests::installed|studio_e2e)"
CLOSING = re.compile(
    WINDOW + SUITE + rb" (?:passed with [1-9][0-9]{0,6} tests|failed with "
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
    rb"error: could not compile `(" + CRATE + rb")` "
    rb"\((lib test|lib|bin|test|example|bench|build script)(?: \"" + CRATE + rb"\")?\)"
    rb"(?: due to [0-9]{1,7} previous errors?)?(?:; [0-9]{1,7} warnings? emitted)?"
)
SECRET_PREFIX = re.compile(rb"(?:sk-|pk-|gh[pousr]_|github_pat_|xox|AKIA|AIza|eyJ)", re.I)
LINKER = re.compile(
    rb"(?:(?:error|warning): linker output: |  = note: )?"
    rb"ld: warning: __eh_frame section too large(?:[ ,:].*)?"
)


def diagnostic(line):
    if CLOSING.fullmatch(line) or TOTAL.fullmatch(line) or line == BUILDER_FAILED:
        return line.decode("ascii")
    if match := COMPILE.fullmatch(line):
        crate = match[1]
        if not SECRET_PREFIX.match(crate) and not (
            len(crate) >= 16 and sum(byte in b"0123456789" for byte in crate) >= 4
        ):
            return f"error: could not compile `{crate.decode('ascii')}` ({match[2].decode('ascii')})"
    if LINKER.fullmatch(line):
        return "Linker warning: __eh_frame section too large"
    return None


def report(stream):
    total = None
    hidden = 0
    for raw in stream:
        line = raw.removesuffix(b"\n").removesuffix(b"\r")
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
    report(sys.stdin.buffer)

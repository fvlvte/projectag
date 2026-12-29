"""Publish libtest failure names and counts without replaying captured output."""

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


def report(stream):
    total = None
    for raw in stream:
        line = raw.removesuffix(b"\n").removesuffix(b"\r")
        if total is None:
            if start := START.fullmatch(line):
                total = int(start[1])
                cases = set()
                footer = None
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


if __name__ == "__main__":
    report(sys.stdin.buffer)

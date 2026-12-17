#!/usr/bin/env bash
# Give one CI suite its own deadline, process group and temporary logs.
set -euo pipefail

name=$1
deadline=$2
shift 2
export TMPDIR
TMPDIR=$(mktemp -d "${RUNNER_TEMP:?}/ci-suite.XXXXXXXX")
suite_pid=

cleanup() {
  if [ -n "$suite_pid" ]; then
    # timeout owns the group. Its direct child can exit after INT while a
    # grandchild is still running, so kill the group even after wait returns.
    kill -KILL -- "-$suite_pid" 2>/dev/null || true
  fi
  rm -rf -- "$TMPDIR"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "== $name (timeout $deadline) =="
timeout --verbose --signal=INT --kill-after=15s "$deadline" "$@" > "$TMPDIR/suite.log" 2>&1 &
suite_pid=$!
status=0
wait "$suite_pid" || status=$?
kill -KILL -- "-$suite_pid" 2>/dev/null || true
suite_pid=

# uutils timeout up to 0.7 (Ubuntu 26.04) answers 125, "timeout itself failed", when the suite ends at the
# deadline's INT and --kill-after is set. Its own message tells that apart from a real failure of timeout.
if [ "$status" -eq 125 ] && grep -q '^timeout: sending signal INT to command' "$TMPDIR/suite.log"; then
  status=124
fi

cat "$TMPDIR/suite.log"
case "$status" in
  0) ;;
  124|137)
    echo "::error::$name timed out or was killed (deadline $deadline, exit $status)"
    ;;
  *) echo "::error::$name failed (exit $status)" ;;
esac
if [ "$status" -ne 0 ]; then
  # Nextest reports an individual test timeout as a suite failure.
  find "$TMPDIR" -type f -path '*/logs/server/projectag-shard.jsonl*' -print -exec cat -- {} +
fi
exit "$status"

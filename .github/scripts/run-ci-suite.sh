#!/usr/bin/env bash
# Give one CI suite its own deadline, process group and temporary logs.
set -euo pipefail

name=$1
deadline=$2
shift 2
export TMPDIR
TMPDIR=$(mktemp -d "${RUNNER_TEMP:?}/ci-suite.XXXXXXXX")
suite_pid=
deadline_pid=

# The suite can exit while a grandchild is still running, so end the whole group even after wait returns.
stop_groups() {
  local pid
  for pid in $deadline_pid $suite_pid; do
    kill -KILL -- "-$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
  done
  deadline_pid=
  suite_pid=
}

cleanup() {
  stop_groups
  rm -rf -- "$TMPDIR"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "== $name (timeout $deadline) =="
# The script keeps the deadline itself: at an INT deadline uutils timeout (Ubuntu 26.04) kills the suite at once,
# without its 15 seconds to stop. Job control gives each background command its own process group and INT.
set -m
"$@" > "$TMPDIR/suite.log" 2>&1 &
suite_pid=$!
(
  sleep "$deadline"
  touch "$TMPDIR/deadline"
  kill -INT -- "-$suite_pid"
  sleep 15
  kill -KILL -- "-$suite_pid"
) > /dev/null 2>&1 &
deadline_pid=$!
set +m
status=0
wait "$suite_pid" 2>/dev/null || status=$?
if [ -e "$TMPDIR/deadline" ] && [ "$status" -ne 137 ]; then status=124; fi
stop_groups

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

#!/usr/bin/env bash
# Start cleanup alongside dependency setup and wait for both in this shell.
set -euo pipefail

# Callers pass the setup as a script on stdin. Read it whole first: apt and
# debconf also read stdin and would swallow the lines that follow them.
if [ "${*: -1}" = pipefail ] && [ "$1" = bash ]; then
  setup=$(cat)
  set -- "$@" -c "$setup"
  exec < /dev/null
fi

if [ "${CI_SKIP_DISK_CLEANUP:-false}" = true ]; then
  exec "$@"
fi

echo "== Free disk =="
sudo rm -rf /usr/share/dotnet /usr/local/lib/android /opt/ghc /opt/hostedtoolcache/CodeQL &
cleanup_pid=$!
setup_status=0
"$@" || setup_status=$?

cleanup_status=0
wait "$cleanup_pid" || cleanup_status=$?
if [ "$cleanup_status" -ne 0 ]; then
  echo "::error::Disk cleanup failed (exit $cleanup_status)"
fi
if [ "$setup_status" -ne 0 ]; then
  exit "$setup_status"
fi
exit "$cleanup_status"

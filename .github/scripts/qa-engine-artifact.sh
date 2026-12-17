#!/usr/bin/env bash
# Transfer private QA binaries through the public Actions artifact store.
set -euo pipefail

mode=$1
source=$2
destination=$3
: "${AGX_CI_PACKAGE_KEY:?Add repository secret AGX_CI_PACKAGE_KEY}"

private=$(mktemp -d "${RUNNER_TEMP:?}/qa-engine.XXXXXXXX")
cleanup() {
  gpgconf --homedir "$private" --kill gpg-agent
  rm -rf -- "$private"
}
trap cleanup EXIT
gpg=(gpg --no-options --homedir "$private" --batch --no-tty
     --pinentry-mode loopback --no-symkey-cache --passphrase-fd 3)

case "$mode" in
  seal)
    "${gpg[@]}" --symmetric --cipher-algo AES256 --output "$destination" "$source" 3<<< "$AGX_CI_PACKAGE_KEY"
    ;;
  install)
    "${gpg[@]}" --decrypt --output "$private/engine" "$source" 3<<< "$AGX_CI_PACKAGE_KEY"
    mkdir -p -- "$(dirname "$destination")"
    install -m 0755 -- "$private/engine" "$destination"
    ;;
  *) echo "Unknown QA engine artifact operation: $mode" >&2; exit 2 ;;
esac

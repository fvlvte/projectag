#!/usr/bin/env bash
# Transfer private QA binaries through the public Actions artifact store.
set -euo pipefail

mode=$1
source=$2
destination=$3
: "${AGX_CI_PACKAGE_KEY:?Add repository secret AGX_CI_PACKAGE_KEY}"
if [[ ! "$AGX_CI_PACKAGE_KEY" =~ ^[[:space:]]*([0-9A-Fa-f]{64})[[:space:]]*$ ]]; then
  echo "The CI package key must be 64 hex characters" >&2
  exit 2
fi
package_key=${BASH_REMATCH[1]}
if [[ "$package_key" =~ ^0{64}$ ]]; then
  echo "The CI package key must not be all zeros" >&2
  exit 2
fi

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
    "${gpg[@]}" --symmetric --cipher-algo AES256 --output "$destination" "$source" 3<<< "$package_key"
    ;;
  install)
    "${gpg[@]}" --decrypt --output "$private/engine" "$source" 3<<< "$package_key"
    mkdir -p -- "$(dirname "$destination")"
    install -m 0755 -- "$private/engine" "$destination"
    ;;
  *) echo "Unknown QA engine artifact operation: $mode" >&2; exit 2 ;;
esac

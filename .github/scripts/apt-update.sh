#!/usr/bin/env bash
# Refresh apt's package lists on a hosted Ubuntu runner.
#
# Some machines of image ubuntu26/20261207 start with an empty
# ubuntu.sources (github.com/actions/runner-images/issues/15501).
# `apt-get update` then succeeds without listing one Ubuntu package, and the
# install after it fails. Write the image's own source back, signed by the
# same archive key, and leave a machine with a filled file as it is.
set -euo pipefail

etc="${APT_UPDATE_ETC:-/etc}" # the test points this at a directory of its own
sources="$etc/apt/sources.list.d/ubuntu.sources"
mirrors="$etc/apt/apt-mirrors.txt"

if [ -f "$sources" ] && [ ! -s "$sources" ] && [ -s "$mirrors" ]; then
  codename=$(. "$etc/os-release" && printf '%s' "$VERSION_CODENAME")
  echo "notice: ubuntu.sources is empty on this runner; restoring it for $codename (runner-images#15501)"
  sudo tee "$sources" > /dev/null <<SOURCES
Types: deb
URIs: mirror+file:/etc/apt/apt-mirrors.txt
Suites: $codename $codename-updates $codename-backports $codename-security
Components: main universe restricted multiverse
Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg
SOURCES
fi

update() {
  sudo apt-get -o Acquire::Retries=5 -o APT::Update::Error-Mode=any update
}

if update; then
  exit 0
fi

# Hosted images ship the Microsoft and Azure CLI feeds in separate files.
# Leave Ubuntu's sources and signature configuration active on the retry.
for source in "$etc"/apt/sources.list.d/*.{list,sources}; do
  if [ -f "$source" ] && grep -Eiq '^[[:space:]]*(deb(-src)?|URIs:)[[:space:]]+.*https?://packages\.microsoft\.com([/:[:space:]]|$)' "$source"; then
    echo "notice: disabling runner apt source ${source##*/} before retry"
    sudo mv -- "$source" "$source.disabled"
  fi
done
update

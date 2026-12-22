#!/bin/bash
# Run a reviewed copy of this installer. The zipapp remains data until its digest is pinned.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077
[[ $EUID == 0 && $# == 2 && $2 =~ ^[a-f0-9]{64}$ ]] || {
    echo "usage: sudo bash install.sh ARTIFACT EXPECTED_SHA256" >&2
    exit 2
}
stage=$(mktemp -d /root/opskit.XXXXXXXX)
trap 'rm -f -- "$stage/input"; rmdir "$stage"' EXIT
install -o root -g root -m 600 -- "$1" "$stage/input"
echo "$2  $stage/input" | sha256sum --check --status
/usr/bin/python3 -I -S "$stage/input" upgrade "$stage/input" --sha256 "$2"

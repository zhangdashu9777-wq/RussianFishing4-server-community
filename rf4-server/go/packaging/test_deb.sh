#!/bin/sh
# Check the archive layout without executing the packaged binary.
set -eu
package=$(realpath "${1:?usage: sh packaging/test_deb.sh PACKAGE.deb}")
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
test "$(dpkg-deb --field "$package" Architecture)" = amd64
dpkg-deb -x "$package" "$scratch/root"
dpkg-deb -e "$package" "$scratch/control"
test -x "$scratch/root/usr/bin/rf4-go"
test -x "$scratch/root/usr/bin/rf4-go-admin"
(cd "$scratch/root" && md5sum -c "$scratch/control/md5sums")

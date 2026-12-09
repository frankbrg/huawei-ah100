#!/bin/bash
# Build the Raspberry Pi OS bluez package with upstream fix 8c9977b021
# (adapter: treat MGMT_STATUS_DISCONNECTED as "already disconnected").
# Runs on the Pi as root. Leaves the .debs in $OUT; installs nothing system-wide
# except the build dependencies, which are purged at the end.
set -euo pipefail
BASE_VER="${BASE_VER:-5.82-1.1+rpt2}"
NEW_VER="${BASE_VER}+ah1"
WORK=/var/tmp/bluez-ah1
OUT=/var/tmp/bluez-ah1/out
PATCH="$WORK/8c9977b021.patch"
SRC_LIST=/etc/apt/sources.list.d/ah100-bluez-src.sources

mkdir -p "$WORK" "$OUT"
cd "$WORK"
test -f "$PATCH" || { echo "missing $PATCH"; exit 2; }

cleanup() {
  rm -f "$SRC_LIST"
  apt-get update -qq || true
}
trap cleanup EXIT

cat > "$SRC_LIST" <<'EOF'
Types: deb-src
URIs: http://archive.raspberrypi.com/debian/
Suites: trixie
Components: main
Signed-By: /usr/share/keyrings/raspberrypi-archive-keyring.pgp
EOF
apt-get update -qq
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq --no-install-recommends dpkg-dev build-essential fakeroot
apt-get build-dep -y -qq "bluez=$BASE_VER"
rm -rf "$WORK/src" && mkdir -p "$WORK/src" && cd "$WORK/src"
apt-get source -qq "bluez=$BASE_VER"
cd bluez-5.82
patch -p1 --forward < "$PATCH"
grep -n "status == MGMT_STATUS_DISCONNECTED" src/adapter.c
{
  echo "bluez ($NEW_VER) trixie; urgency=medium"
  echo
  echo "  * Backport upstream 8c9977b021: treat MGMT_STATUS_DISCONNECTED as"
  echo "    already disconnected so a stale LE connection is cleaned up"
  echo "    (huawei-ah100 ghost-connection fix)."
  echo
  echo " -- Leonard <dev@frankberge.fr>  $(date -R)"
  echo
  cat debian/changelog
} > debian/changelog.new && mv debian/changelog.new debian/changelog
DEB_BUILD_OPTIONS="nocheck parallel=3" dpkg-buildpackage -b -uc -us -j3 2>&1 | tail -n 30
cp ../*.deb "$OUT/"
ls -la "$OUT"
# purge build deps (apt marks them via the builddeps: meta package)
apt-get purge -y -qq "builddeps:bluez" || true
echo BUILD_OK

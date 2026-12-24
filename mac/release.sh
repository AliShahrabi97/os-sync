#!/bin/bash
# Builds the downloadable app: "OS Sync" with its own Python and no settings inside, signed,
# then zipped for a GitHub release. Apple silicon only.
#   mac/release.sh            signs with the "OS Sync Signing" certificate (needed for a release)
#   mac/release.sh --adhoc    a test build without it (macOS asks for permissions again after each update)
# The app looks for its settings in ~/.config/ossync/config.toml; without them it says
# "Not set up yet" and syncs nothing.
# Built and kept in ~/Library/Caches/OSSync, never in this folder (Google Drive and signing don't mix).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PROJECT="$(dirname "$HERE")"
NAME="OS Sync"
ID="com.alishahrabi.ossync"
VERSION="$(plutil -extract CFBundleShortVersionString raw "$HERE/Info.plist")"

# Python from python-build-standalone (astral-sh), checked against the checksum GitHub publishes.
PY_TAG="20261215"
PY_VER="3.13.18"
PY_FILE="cpython-$PY_VER+$PY_TAG-aarch64-apple-darwin-install_only_stripped.tar.gz"
PY_SHA="d48c41b0e03bb060c3a87e18b00e4b1947671fb0286fa6c9066e1637f40c82c8"
PY_URL="https://github.com/astral-sh/python-build-standalone/releases/download/$PY_TAG/${PY_FILE/+/%2B}"

[ "$(uname -m)" = "arm64" ] || { echo "Build on an Apple silicon Mac: the release is for Apple silicon only."; exit 1; }

if security find-identity -v -p codesigning | grep -q '"OS Sync Signing"'; then
  SIGN="OS Sync Signing"
elif [ "${1:-}" = "--adhoc" ]; then
  SIGN="-"
  echo "No certificate: a test build, signed ad hoc."
else
  echo "The certificate 'OS Sync Signing' is not in the keychain. Make a self-signed code-signing"
  echo "certificate with that name (Keychain Access > Certificate Assistant > Create a Certificate)."
  echo "For a test build without it: mac/release.sh --adhoc"
  exit 1
fi

CACHE="$HOME/Library/Caches/OSSync"
mkdir -p "$CACHE/python" "$CACHE/release"

# 1. Python, downloaded once and kept in the cache.
TARBALL="$CACHE/python/$PY_FILE"
if [ ! -f "$TARBALL" ]; then
  echo "Downloading Python ${PY_VER}…"
  curl -fsSL -o "$TARBALL.part" "$PY_URL"
  mv "$TARBALL.part" "$TARBALL"
fi
GOT="$(shasum -a 256 "$TARBALL" | cut -d' ' -f1)"
if [ "$GOT" != "$PY_SHA" ]; then
  mv "$TARBALL" "$TARBALL.bad-$(date +%s)"
  echo "The Python download has the wrong checksum ($GOT). Kept aside as .bad; run again."; exit 1
fi

# 2. The app.
WORK="$(mktemp -d "$CACHE/release-XXXXXX")"
APP="$WORK/$NAME.app"
RES="$APP/Contents/Resources"
mkdir -p "$APP/Contents/MacOS" "$RES/engine/ossync"

echo "Compiling…"
swiftc -O -swift-version 5 -parse-as-library -target arm64-apple-macos13.0 \
  "$HERE"/Sources/*.swift -o "$APP/Contents/MacOS/OSSync"
cp "$PROJECT"/src/ossync/*.py "$RES/engine/ossync/"
cp "$PROJECT/LICENSE" "$PROJECT/THIRD_PARTY_NOTICES.md" "$RES/"
cp -R "$HERE/python-licenses" "$RES/python-licenses"

tar -xzf "$TARBALL" -C "$RES"          # gives Resources/python
PY="$RES/python"
# What the engine never uses: Tk, IDLE, pip, headers, docs data, build files.
rm -rf "$PY/include" "$PY/share" "$PY/lib/pkgconfig" \
  "$PY"/lib/tcl* "$PY"/lib/tk* "$PY"/lib/itcl* "$PY"/lib/thread* "$PY"/lib/libtcl* \
  "$PY/lib/python3.13/idlelib" "$PY/lib/python3.13/tkinter" "$PY/lib/python3.13/turtledemo" \
  "$PY/lib/python3.13/ensurepip" "$PY/lib/python3.13/pydoc_data" "$PY/lib/python3.13/config-3.13-darwin" \
  "$PY"/lib/python3.13/lib-dynload/_tkinter* \
  "$PY"/bin/idle* "$PY"/bin/pip* "$PY"/bin/pydoc* "$PY"/bin/python3*-config
find "$PY/lib/python3.13/site-packages" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
"$PY/bin/python3" -I -c "import sqlite3, ssl, json, urllib.request" \
  || { echo "The trimmed Python is missing something the engine needs."; exit 1; }

PLIST="$APP/Contents/Info.plist"
cp "$HERE/Info.plist" "$PLIST"
plutil -replace CFBundleName -string "$NAME" "$PLIST"
plutil -replace CFBundleIdentifier -string "$ID" "$PLIST"
plutil -remove OSSyncConfig "$PLIST"   # no settings path: ~/.config/ossync/config.toml

# 3. Sign the inner programs and libraries first, then the app around them.
xattr -cr "$APP"
find "$PY" -type f \( -name "*.dylib" -o -name "*.so" -o -perm -u+x \) -print0 | while IFS= read -r -d '' f; do
  if file -b "$f" | grep -q "Mach-O"; then codesign --force --sign "$SIGN" "$f" 2>&1 | grep -v "replacing existing signature" || true; fi
done
codesign --force --sign "$SIGN" "$APP" 2>&1 | grep -v "replacing existing signature" || true
codesign --verify --strict --deep "$APP"

# 4. The zip people download (ditto keeps the links inside Python).
ZIP="$CACHE/release/OS-Sync-$VERSION-arm64.zip"
[ -e "$ZIP" ] && mv "$ZIP" "$WORK/previous-$(basename "$ZIP")"
ditto -c -k --sequesterRsrc --keepParent "$APP" "$ZIP"
shasum -a 256 "$ZIP" | sed "s|  .*/|  |" > "$ZIP.sha256"
echo "App: $APP ($(du -sh "$APP" | cut -f1))"
echo "Zip: $ZIP ($(du -h "$ZIP" | cut -f1))"
cat "$ZIP.sha256"

#!/bin/bash
# Builds the Mac app with Apple's Command Line Tools (no Xcode) and puts it in ~/Applications.
#   mac/build.sh           the sandbox app: TEST databases and sandbox/Desktop only
#   mac/build.sh real      the real app: ossync.toml (Desktop and Notion), dry run by default
# Built outside this folder, because files synced by Google Drive can't be signed reliably.
# An earlier version is moved aside, never deleted.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
PROJECT="$(dirname "$HERE")"
case "${1:-sandbox}" in
  sandbox) NAME="OS Sync Sandbox"; ID="com.alishahrabi.ossync.sandbox"; CONFIG="$PROJECT/sandbox/sandbox.toml" ;;
  real)    NAME="OS Sync";         ID="com.alishahrabi.ossync";         CONFIG="$PROJECT/ossync.toml" ;;
  *) echo "Use: mac/build.sh [sandbox|real]"; exit 2 ;;
esac
[ -f "$CONFIG" ] || { echo "Not found: $CONFIG"; exit 1; }
if pgrep -f "/$NAME.app/Contents/MacOS/" >/dev/null; then
  echo "$NAME is running. Quit it first, then build again."; exit 1
fi

CACHE="$HOME/Library/Caches/OSSync"
mkdir -p "$CACHE" "$HOME/Applications"
WORK="$(mktemp -d "$CACHE/build-XXXXXX")"
APP="$WORK/$NAME.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources/engine/ossync"

echo "Compiling…"
swiftc -O -swift-version 5 -parse-as-library -target "$(uname -m)-apple-macos13.0" \
  "$HERE"/Sources/*.swift -o "$APP/Contents/MacOS/OSSync"
cp "$PROJECT"/src/ossync/*.py "$APP/Contents/Resources/engine/ossync/"

PLIST="$APP/Contents/Info.plist"
cp "$HERE/Info.plist" "$PLIST"
plutil -replace CFBundleName -string "$NAME" "$PLIST"
plutil -replace CFBundleIdentifier -string "$ID" "$PLIST"
plutil -replace OSSyncConfig -string "$CONFIG" "$PLIST"

# With a certificate called "OS Sync Signing", macOS keeps the app's permissions after an
# update. Without one the app still works, but macOS asks again after each build.
xattr -cr "$APP"
if security find-identity -p codesigning | grep -q '"OS Sync Signing"'; then
  codesign --force --sign "OS Sync Signing" "$APP"
else
  codesign --force --sign - "$APP"
fi
codesign --verify --strict "$APP"

TARGET="$HOME/Applications/$NAME.app"
if [ -e "$TARGET" ]; then
  mv "$TARGET" "$WORK/previous.app"
  echo "The earlier version is in $WORK"
fi
mv "$APP" "$TARGET"
echo "Ready: $TARGET"
open "$TARGET"

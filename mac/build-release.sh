#!/bin/zsh
# Builds a clean "Stiw Bridge.app" and its zip from this repository only.
# Nothing is read from ~/.local, ~/Applications or the user's home except the two inputs below.
#
#   PY_ARCHIVE=/path/python-runtime.tar.gz   bundled Python runtime (must contain bin/python3)
#   WHISPER_DIR=/path/to/faster-whisper-base model folder (must contain model.bin)
#   mac/build-release.sh OUT_DIR
set -euo pipefail

REPO="${0:A:h:h}"
OUT="${1:?usage: mac/build-release.sh OUT_DIR}"
PY_ARCHIVE="${PY_ARCHIVE:?set PY_ARCHIVE to the runtime archive}"
WHISPER_DIR="${WHISPER_DIR:?set WHISPER_DIR to the faster-whisper-base folder}"
VERSION=$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' "$REPO/claudia_bridge.py")
[[ -n "$VERSION" ]] || { echo "APP_VERSION not found"; exit 1; }

[[ -f "$WHISPER_DIR/model.bin" ]] || { echo "no model.bin in $WHISPER_DIR"; exit 1; }
tar -tzf "$PY_ARCHIVE" | grep -qE '^(\./)?bin/python3$' || { echo "runtime has no bin/python3"; exit 1; }

# Build and sign outside the output folder: Finder adds xattrs (FinderInfo) to folders on the Desktop,
# which breaks the signature. Only the finished zip is copied to OUT.
BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT
STAGE="$BUILD/stage"
mkdir -p "$STAGE"
APP="$STAGE/Stiw Bridge.app"
ZIP="$STAGE/Stiw-Bridge-mac-$VERSION.zip"
mkdir -p "$OUT"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

swiftc -O -o "$BUILD/Claudia" "$REPO/mac/Claudia.swift" -framework AppKit -framework WebKit
cp "$BUILD/Claudia" "$APP/Contents/MacOS/Claudia"
cp "$REPO/index.html" "$REPO/claudia_bridge.py" "$REPO/skills_catalog.json" "$APP/Contents/Resources/"
cp "$REPO/mac/AppIcon.icns" "$APP/Contents/Resources/AppIcon.icns"
cp -RL "$WHISPER_DIR" "$APP/Contents/Resources/whisper-base"
chmod -R u+w "$APP/Contents/Resources/whisper-base"
rm -rf "$APP/Contents/Resources/whisper-base/.cache"
cp "$PY_ARCHIVE" "$APP/Contents/Resources/python-runtime.tar.gz"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>Стив-бридж</string>
<key>CFBundleDisplayName</key><string>Стив-бридж</string>
<key>CFBundleIdentifier</key><string>local.stas.claudia</string>
<key>CFBundleVersion</key><string>$VERSION</string>
<key>CFBundleShortVersionString</key><string>$VERSION</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleExecutable</key><string>Claudia</string>
<key>CFBundleIconFile</key><string>AppIcon</string>
<key>LSMinimumSystemVersion</key><string>14.0</string>
<key>NSHighResolutionCapable</key><true/>
<key>NSMicrophoneUsageDescription</key><string>Стив-бридж включает микрофон только по нажатию кнопки ◉, чтобы распознать вашу речь на этом Mac.</string>
</dict></plist>
PLIST

xattr -cr "$APP"
find "$APP" -name .DS_Store -delete
codesign --force --deep -s - "$APP"
codesign --verify --deep --strict "$APP"

# ditto without __MACOSX entries and resource forks, so the zip holds only the app.
(cd "$STAGE" && ditto -c -k --norsrc --noextattr --noqtn --keepParent "Stiw Bridge.app" "$ZIP")
rm -f "$OUT/Stiw-Bridge-mac-$VERSION.zip"
cp "$ZIP" "$OUT/"
echo "Built: $OUT/Stiw-Bridge-mac-$VERSION.zip"

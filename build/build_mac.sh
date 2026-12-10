#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."

ARCH="$(uname -m)"
echo "==> Building DriveFlow for macOS ($ARCH)..."

if command -v iconutil >/dev/null 2>&1 && [ -f "assets/icon.png" ]; then
  ICONSET="assets/icon.iconset"
  rm -rf "$ICONSET"
  mkdir -p "$ICONSET"
  for s in 16 32 128 256 512; do
    sips -z $s $s assets/icon.png --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
    s2=$((s * 2))
    sips -z $s2 $s2 assets/icon.png --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
  done
  iconutil -c icns "$ICONSET" -o assets/icon.icns
  rm -rf "$ICONSET"
fi

EXTRA_ARGS=()
if [ -f "assets/icon.icns" ]; then
  EXTRA_ARGS+=(--icon "assets/icon.icns")
fi
if [ -f "credentials.json" ]; then
  EXTRA_ARGS+=(--add-data "credentials.json:.")
fi

pyinstaller --noconfirm --windowed \
  --name "DriveFlow" \
  --osx-bundle-identifier "com.driveflow.app" \
  "${EXTRA_ARGS[@]}" \
  --exclude-module PyQt5 \
  --exclude-module PyQt6 \
  --exclude-module PySide6 \
  --exclude-module wx \
  --exclude-module tkinter \
  --exclude-module matplotlib \
  --exclude-module numpy \
  --exclude-module pandas \
  --add-data "ui:ui" \
  --add-data "assets:assets" \
  main.py

PLIST="dist/DriveFlow.app/Contents/Info.plist"
if [ -f "$PLIST" ] && [ -x "/usr/libexec/PlistBuddy" ]; then
  /usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString 2.7.11" "$PLIST" 2>/dev/null || \
    /usr/libexec/PlistBuddy -c "Add :CFBundleShortVersionString string 2.7.11" "$PLIST"
  /usr/libexec/PlistBuddy -c "Set :NSHighResolutionCapable true" "$PLIST" 2>/dev/null || \
    /usr/libexec/PlistBuddy -c "Add :NSHighResolutionCapable bool true" "$PLIST"
fi

if command -v codesign >/dev/null 2>&1; then
  codesign --force --deep --sign - "dist/DriveFlow.app" || true
fi

if command -v hdiutil >/dev/null 2>&1; then
  DMG_STAGE="dist/dmg_stage"
  DMG_OUT="dist/DriveFlow-macOS-${ARCH}.dmg"
  rm -rf "$DMG_STAGE" "$DMG_OUT"
  mkdir -p "$DMG_STAGE"
  cp -R "dist/DriveFlow.app" "$DMG_STAGE/"
  ln -s /Applications "$DMG_STAGE/Applications"
  hdiutil create -volname "DriveFlow" -srcfolder "$DMG_STAGE" -ov -format UDZO "$DMG_OUT"
  rm -rf "$DMG_STAGE"
  echo "==> DMG ready: $DMG_OUT"
fi

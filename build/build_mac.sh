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

APP_VERSION="$(python3 -c 'from core.config import APP_VERSION; print(APP_VERSION)')"

PLIST="dist/DriveFlow.app/Contents/Info.plist"
if [ -f "$PLIST" ] && [ -x "/usr/libexec/PlistBuddy" ]; then
  /usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $APP_VERSION" "$PLIST" 2>/dev/null || \
    /usr/libexec/PlistBuddy -c "Add :CFBundleShortVersionString string $APP_VERSION" "$PLIST"
  /usr/libexec/PlistBuddy -c "Set :NSHighResolutionCapable true" "$PLIST" 2>/dev/null || \
    /usr/libexec/PlistBuddy -c "Add :NSHighResolutionCapable bool true" "$PLIST"

  # macOS 14+ ATS requires explicit loopback IP exception for Pixel Cache HTTP server
  /usr/libexec/PlistBuddy -c "Delete :NSAppTransportSecurity" "$PLIST" 2>/dev/null || true
  /usr/libexec/PlistBuddy -c "Add :NSAppTransportSecurity dict" "$PLIST"
  /usr/libexec/PlistBuddy -c "Add :NSAppTransportSecurity:NSAllowsLocalNetworking bool true" "$PLIST"
  /usr/libexec/PlistBuddy -c "Add :NSAppTransportSecurity:NSExceptionDomains dict" "$PLIST"
  /usr/libexec/PlistBuddy -c "Add :NSAppTransportSecurity:NSExceptionDomains:127.0.0.1 dict" "$PLIST"
  /usr/libexec/PlistBuddy -c "Add :NSAppTransportSecurity:NSExceptionDomains:127.0.0.1:NSExceptionAllowsInsecureHTTPLoads bool true" "$PLIST"
  plutil -lint "$PLIST"
fi

if command -v codesign >/dev/null 2>&1; then
  codesign --force --deep --sign - "dist/DriveFlow.app"
fi

if command -v hdiutil >/dev/null 2>&1; then
  DMG_STAGE="dist/dmg_stage"
  DMG_OUT="dist/DriveFlow-macOS-${ARCH}.dmg"
  rm -rf "$DMG_STAGE" "$DMG_OUT"
  mkdir -p "$DMG_STAGE"
  cp -R "dist/DriveFlow.app" "$DMG_STAGE/"
  ln -s /Applications "$DMG_STAGE/Applications"
  # GitHub Actions macOS runners occasionally hit transient "Resource busy" during DMG creation
  for attempt in 1 2 3; do
    rm -f "$DMG_OUT"
    if hdiutil create -volname "DriveFlow" -srcfolder "$DMG_STAGE" -ov -format UDZO "$DMG_OUT"; then
      break
    fi
    if [ "$attempt" -eq 3 ]; then
      exit 1
    fi
    sleep 3
  done
  rm -rf "$DMG_STAGE"
  echo "==> DMG ready: $DMG_OUT"
fi

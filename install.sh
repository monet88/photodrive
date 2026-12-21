#!/usr/bin/env bash
# DriveFlow macOS one-line installer
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/monet88/photodrive/main/install.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/monet88/photodrive/main/install.sh | VERSION=1.1.0 bash

set -euo pipefail

REPO="monet88/photodrive"
APP_BUNDLE="DriveFlow.app"
INSTALL_DIR="/Applications"
TARGET_APP="${INSTALL_DIR}/${APP_BUNDLE}"
VERSION="${VERSION:-}"
DRY_RUN="${DRY_RUN:-0}"

TEMP_DIR=""
MOUNT_POINT=""

info() { printf '[INFO] %s\n' "$1"; }
ok() { printf '[OK] %s\n' "$1"; }
err() { printf '[ERROR] %s\n' "$1" >&2; exit 1; }

show_help() {
  cat <<EOF
DriveFlow macOS Installer

Usage:
  curl -fsSL https://raw.githubusercontent.com/${REPO}/main/install.sh | bash
  curl -fsSL https://raw.githubusercontent.com/${REPO}/main/install.sh | VERSION=1.1.0 bash

Options:
  --version <ver>   Install a specific release version (e.g. 1.1.0)
  --dry-run         Print steps without downloading or modifying /Applications
  -h, --help        Show this help message
EOF
  exit 0
}

cleanup() {
  if [[ -n "$MOUNT_POINT" && -d "$MOUNT_POINT" ]]; then
    hdiutil detach "$MOUNT_POINT" -quiet 2>/dev/null || hdiutil detach "$MOUNT_POINT" -force -quiet 2>/dev/null || true
  fi
  if [[ -n "$TEMP_DIR" && -d "$TEMP_DIR" ]]; then
    rm -rf "$TEMP_DIR"
  fi
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help)
        show_help
        ;;
      --dry-run)
        DRY_RUN="1"
        shift
        ;;
      --version)
        [[ $# -ge 2 ]] || err "Missing value for --version"
        VERSION="$2"
        shift 2
        ;;
      --version=*)
        VERSION="${1#--version=}"
        shift
        ;;
      *)
        err "Unknown option: $1 (use --help)"
        ;;
    esac
  done
}

detect_arch() {
  local os arch
  os="$(uname -s)"
  if [[ "$os" != "Darwin" ]]; then
    err "This script is for macOS only. For Windows, download https://github.com/${REPO}/releases/latest/download/DriveFlow-Setup.exe"
  fi
  arch="$(uname -m)"
  case "$arch" in
    arm64|aarch64) MAC_ARCH="arm64" ;;
    x86_64)        MAC_ARCH="x86_64" ;;
    *)             err "Unsupported macOS architecture: ${arch}" ;;
  esac
}

resolve_download_url() {
  local filename="DriveFlow-macOS-${MAC_ARCH}.dmg"
  if [[ -n "$VERSION" ]]; then
    local clean_ver="${VERSION#v}"
    if [[ ! "$clean_ver" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$ ]]; then
      err "Invalid version '${VERSION}' (expected e.g. 1.1.0)"
    fi
    DOWNLOAD_URL="https://github.com/${REPO}/releases/download/v${clean_ver}/${filename}"
  else
    DOWNLOAD_URL="https://github.com/${REPO}/releases/latest/download/${filename}"
  fi
  DMG_FILENAME="$filename"
}

run_install_cmd() {
  if [[ -w "$INSTALL_DIR" && ( ! -e "$TARGET_APP" || -w "$TARGET_APP" ) ]]; then
    "$@"
  else
    sudo "$@"
  fi
}

main() {
  parse_args "$@"
  detect_arch
  resolve_download_url

  info "Detected macOS (${MAC_ARCH})"
  info "Download URL: ${DOWNLOAD_URL}"

  if [[ "$DRY_RUN" == "1" ]]; then
    printf '[DRY-RUN] curl -fSL --progress-bar -o <tmp>/%s %s\n' "$DMG_FILENAME" "$DOWNLOAD_URL"
    printf '[DRY-RUN] hdiutil attach -nobrowse -noautoopen -mountpoint <tmp>/mnt <tmp>/%s\n' "$DMG_FILENAME"
    printf '[DRY-RUN] ditto <tmp>/mnt/%s %s\n' "$APP_BUNDLE" "$TARGET_APP"
    printf '[DRY-RUN] xattr -cr %s\n' "$TARGET_APP"
    exit 0
  fi

  trap cleanup EXIT
  TEMP_DIR="$(mktemp -d)"
  MOUNT_POINT="${TEMP_DIR}/mnt"
  local dmg_path="${TEMP_DIR}/${DMG_FILENAME}"
  mkdir -p "$MOUNT_POINT"

  info "Downloading ${DMG_FILENAME}..."
  curl -fSL --progress-bar -o "$dmg_path" "$DOWNLOAD_URL"

  info "Mounting DMG..."
  hdiutil attach -nobrowse -noautoopen -mountpoint "$MOUNT_POINT" "$dmg_path" >/dev/null
  [[ -d "${MOUNT_POINT}/${APP_BUNDLE}" ]] || err "${APP_BUNDLE} not found inside downloaded DMG"

  info "Installing to ${TARGET_APP}..."
  if [[ -e "$TARGET_APP" ]]; then
    run_install_cmd rm -rf "$TARGET_APP"
  fi
  run_install_cmd ditto "${MOUNT_POINT}/${APP_BUNDLE}" "$TARGET_APP"

  hdiutil detach "$MOUNT_POINT" -quiet 2>/dev/null || true
  MOUNT_POINT=""

  info "Clearing macOS quarantine attributes..."
  xattr -cr "$TARGET_APP" 2>/dev/null || sudo xattr -cr "$TARGET_APP" 2>/dev/null || true

  ok "DriveFlow installed to ${TARGET_APP}!"
  info "Launch DriveFlow from Applications or run: open -a DriveFlow"
}

main "$@"

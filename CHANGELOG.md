# Changelog

All notable changes to **PhotoDrive** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-11

First official release of **PhotoDrive Gallery**, extending the `DriveFlow` baseline (`8d2b6abba940`) into a visual photo & media workflow for Google Drive on Windows and macOS while keeping `core/transfer.py` untouched (ADR-0002).

### Added

- **Gallery Mode & Canonical Media Taxonomy**: Virtualized 10,000-asset **Gallery Mode** (`ui/gallery.js`, `ui/gallery.css`) with viewport budget management, responsive dark select controls, and media-type filtering (`All`, `Photos`, `RAW`, `Video`) across **Photo Assets**, **RAW Assets**, videos, and other files.
- **Authenticated Loopback Pixel Cache**: Local `127.0.0.1:0` HTTP proxy (`core/pixel_cache.py`) with partitioned disk LRU (1/3 grid thumbnails, 2/3 Lightbox 2048px renders), 6-worker singleflight deduplication, 8-hour expiry recovery, and vendored AIMD rate pacing (`core/pacer.py`).
- **2048px Lightbox**: High-resolution **Lightbox** viewer with blur-up prefetch, Slideshow mode, **RAW Asset** placeholders, 503 recovery card, and in-place rename, delete, and edit actions.
- **One-Way Local Editor Handoff & Separated Edit Cache**: One-way **Local Editor Handoff** via a dedicated **Edit Cache** (`core/editor_handoff.py`) with MD5-based cache reuse, Windows file-lock and conflict-guard checks, and Reveal in Explorer / Finder support.
- **Unified 20-Second Undo Trash**: Account-scoped trash and undo recovery toast (`ui/gallery.js`, `main.py`, `core/cleaner.py`) with a 20-second restore window.
- **Safe Auto-Copy Client Share Link**: Automatic clipboard copy of client share links on upload completion (`core/uploader.py`), per-folder opt-out toggle, and watcher-scoped clipboard protection.
- **Large-Folder Progressive Paging**: Non-blocking paged Explorer loading, `O(1)` `expItemsById` lookup, `Intl.Collator` sorting, `requestAnimationFrame` marquee selection, and targeted upload thumbnail synchronization (`ui/app.js`, `core/uploader.py`).
- **DriveLink-Desktop Coexistence & Cross-Platform Shortcuts**: Unified Windows/macOS Explorer and Lightbox keyboard shortcuts plus DriveLink launcher integration (`core/gallery_bridge.py`).
- **Cross-Platform CI & Packaging**: GitHub Actions gate (`.github/workflows/build.yml`) enforcing `ruff` + `pyright`, running `test-python` and Playwright `test-browser` on `windows-latest` & `macos-latest`, staging `v*` tags to a Draft GitHub Release until the 5-point macOS `.dmg` smoke-test checklist is confirmed via `workflow_dispatch`, macOS 14+ ATS loopback packaging (`build/build_mac.sh`), and Windows AUMID (`PhotoDrive.Gallery`) toast notifications (`core/notifier.py`, `build/installer.iss`).

### Security & Reliability

- **Wave 1 Safety Gate**: Disabled the upstream `hoangdiep99/DriveFlow` auto-updater and external download telemetry (`core/updater.py`, `main.py`, `ui/app.js`) so upstream releases cannot overwrite PhotoDrive.
- **Hardened Loopback & Filesystem Boundaries**: Timing-safe loopback token validation (`hmac.compare_digest`), symlink and path-traversal containment across Pixel Cache and Edit Cache, and Base64-encoded PowerShell / escaped AppleScript toast payloads.
- **Resilient Auth & Retry Policy**: Per-account OAuth token locking (`core/drive_auth.py`) and unified Drive/HTTP retry policies (`core/retry.py`).

### Changed

- Bumped application version from upstream baseline `2.7.11` to `1.0.0` (`core/config.py`, `build/installer.iss`, `ui/index.html`, `tests/browser_harness.py`).
- Removed ~736 lines of dead upstream updater and unused code across `core/updater.py`, `main.py`, `ui/app.js`, `ui/gallery.js`, `core/editor_handoff.py`, and `tests/browser_harness.py`.

### Known Limitations

- The 5-point macOS `.dmg` smoke test checklist (`docs/mac-release-smoke-test.md`) and end-to-end live Google Drive OAuth API upload/trash/share flows remain to be verified on real macOS hardware and live OAuth credentials.

# Changelog

All notable changes to **PhotoDrive** will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.0] - 2026-12-19

Security, multi-account isolation, transfer integrity, and CI hardening release (PR `#23`, closing `#24`–`#35`) while keeping `core/transfer.py` untouched (ADR-0002).

### Security

- **CSP & Zero Inline Handlers (`#32`)**: Removed all 39 inline HTML `on*=` attributes across `ui/app.js` (and `ui/gallery.js`), escaped `'` in `escapeHtml`, wrapped dynamic `querySelector` IDs in `CSS.escape()`, validated external and fallback image URLs, and enabled a `script-src 'self'` CSP `<meta>` in `ui/index.html` compatible with `file://` and loopback **Pixel Cache** URLs (ADR-0003).
- **Shared Intake Validation (`#24`)**: Added shared `core.drive_parser:is_valid_drive_id` / `is_valid_resource_key` reused across backend modules, hardened `sanitize_filename` (DEL stripping, extension length cap, post-truncation reserved-name check), validated Google hostnames/lengths in `parse_single_link`, and restricted `public_scraper` to capped HTTPS Google responses without auto-redirects.
- **Pixel Cache Loopback Proxy (`#28`)**: Restricted upstream thumbnail hosts to explicit Google API/thumbnail domains (`www.googleapis.com`, `docs.google.com`, `drive-thirdparty.googleusercontent.com`, `lh\d+.googleusercontent.com`, `lh\d+.ggpht.com`), blocked multi-tenant subdomains and cross-host redirects before sending `Authorization: Bearer`, enforced bounded streaming with closed response handles, validated `.bin` index paths against symlinks/traversal, added `purge_account` and `cancel_pending`, and bounded loopback server concurrency with `503` shutdown handling and `Origin` checks.
- **Local Editor Handoff & Edit Cache (`#27`)**: Enforced an explicit 26-extension raster and **RAW Asset** allowlist, replaced silent `acknowledgeAbuse` bypasses with per-file confirmation modals, removed silent OS-default fallbacks for explicit editors, partitioned **Edit Cache** directories per normalized account email with strict top-level and per-account symlink/reparse containment (while allowing Windows OneDrive/iCloud cloud-placeholder files), and made `clear()` cancel active handoffs and retain entries for locked files.
- **OAuth, Notifications & Updater (`#25`)**: Prevented cross-account token overwrites on profile-fetch failure, added 180s OAuth consent server timeout, hardened `atomic_write_json(..., mode=0o600)` with hashed collision-free account keys (plus legacy read/migration fallback), switched macOS notifications to static `on run argv` AppleScript with zero interpolation, added timeouts and discarded stdio to power actions, and rejected symlink/junction targets in installer cleanup.
- **Worker & Release Promotion (`#26`)**: Validated `?v=` against strict `latest`/semver and caught malformed URI escapes in `worker/src/index.js`, checked R2 secrets before editing GitHub Releases, added `--r2-only` retry mode (uploading `{tag}/*` before `latest/*` and gating `latest/*` on `isLatest`), enforced exact-case/non-empty asset checks and `gh` timeouts, and gated `promote-release` to `refs/heads/main` and the `production-release` environment.

### Fixed

- **Downloader & Uploader Pipelines (`#30`, `#31`)**: Fixed `BandwidthLimiter.consume` low-rate deadlock, per-run stop tokens across Pause/Resume, public `Content-Disposition` duplicate handling, `.part.meta` identity and cross-mode resume corruption guards, `Content-Range` / `size == 0` `Content-Length` checks, shortcut folder cycle tracking, `used_names` seeding on resume/`retry_only`, resumable `session_uri` validation with `allow_redirects=False` and `3xx != 308` rejection, HTTP 401 offset-query refresh, HTTP 308 / early-EOF stalls, symlink/junction exclusion, deterministic duplicate selection, Shared Drive error propagation, and `AdaptivePacer` cooldown burst/double-charge bugs.
- **Multi-Account Isolation (`#29`, `#33`, `#34`)**: Pinned Cleaner scans, cache ownership/legacy migration, BFS folder-trash cascades, and retry policy per account; normalized `account_email` (including `"__connected__"` sentinel stripping) across backend IPC, single-pane/Dual Explorer, Lightbox snapshots, and live upload events; isolated non-active account removal and switch cleanup (preserving `_undoState` across switches, dismissing only on originating account removal or overlapping permanent delete); wired partial `save_user_settings({ clipboard_watch })` and draft Settings modal (`gallery_choose_editor` dialog-only); fixed `shutdown()` ordering and macOS `--minimized` handling.
- **Gallery, Lightbox & Tab Fixes (`#35`)**: Cleared virtualized **Gallery Mode** state on leave/filter-to-0 and pruned hidden selections, prevented Undo Trash wildcard/toast clobbering, fixed `F5` refresh on Download and Cleaner tabs, prevented stuck/double-submitted preview and trash buttons, updated non-virtualized rename across views/**RAW Asset** cards/tree, added `z-index`-ordered modal `Tab` focus traps and synchronous `#expNameModal` stem selection (fixing the `test_t21_lightbox` rAF race), fixed `#lbSlideshowSec` hotkey blur, and cleaned up marquee listeners on `window` `blur`.

### Changed

- Bumped version from `1.0.0` to `1.1.0` (`core/config.py`, `build/installer.iss`, `ui/index.html`, `tests/browser_harness.py`).
- **Breaking / Contract Updates**:
  - `auto_start_minimized` now defaults to `False` (opt-in) so unrelated settings saves never silently enable autostart (`#33`).
  - Legacy single-stream `.part` files without `.part.meta` restart cleanly from byte 0 instead of blindly appending (`#30`).
  - Shared Drive ID validation rejects IDs shorter than 10 characters (`#24`, `#27`–`#31`).
  - `#clipWatchBtn` saves partial `{ clipboard_watch }` only (`#34`); `acknowledgeAbuse` stays opt-in after HTTP 403 for passive disk downloads (`#30`).
- Added `scripts` to `pyrightconfig.json` `include`, expanded `scripts/check.py` glossary scanning to `HUONG_DAN.md` and `docs/index.html`, and fixed non-word boundary regexes and `.venv/bin` resolution.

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

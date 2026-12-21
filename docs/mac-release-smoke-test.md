# Mandatory 5-Point Real-Mac `.dmg` Release Smoke-Test Gate

Every macOS `.dmg` release candidate (`DriveFlow-macOS-arm64.dmg` / `DriveFlow-macOS-x86_64.dmg`) must pass all five checks on a real Mac (macOS 14+ Sonoma/Sequoia/Tahoe) before release sign-off. Pushing a `v*` tag stages all binaries into a **Draft** GitHub Release only; once all five checks pass, trigger the `Build & Release DriveFlow (Windows & macOS)` workflow manually (`workflow_dispatch`) with `promote_tag` and `mac_smoke_test_verified=true` to publish live to GitHub Releases and Cloudflare R2.

## 1. Ad-Hoc `.app` Launch, ATS Keys & Dynamic Version

- Mount the `.dmg`, drag `DriveFlow.app` to `/Applications`, and launch (on macOS 15+ Sequoia/Tahoe ad-hoc launch: click **Done** -> **System Settings -> Privacy & Security -> Open Anyway**, or run `xattr -cr /Applications/DriveFlow.app`).
- Verify `Info.plist` inside `DriveFlow.app/Contents/Info.plist`:
  - `CFBundleShortVersionString` matches `core/config.py` `APP_VERSION` (not a stale hardcoded version).
  - `NSAppTransportSecurity` has `NSAllowsLocalNetworking = true` and `NSExceptionDomains["127.0.0.1"].NSExceptionAllowsInsecureHTTPLoads = true`.
  - `NSAllowsArbitraryLoads` is **not** set.

## 2. Gallery Mode & Pixel Cache Loopback Serving

- Open a Drive folder containing mixed JPEG and RAW assets in **Gallery Mode**.
- Confirm thumbnails load via the local `127.0.0.1` Pixel Cache server into `~/Library/Caches/DriveDownloader/pixel_cache` with zero ATS or CORS console errors.
- Confirm Windows-only controls (`DriveLink-Desktop` button and legacy transfer controls) remain hidden on macOS.

## 3. 2048px Lightbox, Slideshow & RAW Placeholder

- Open a JPEG in the **Lightbox** and verify `=s2048` blur-up loading, zoom/pan controls, and `Space` Slideshow playback.
- Open a RAW asset without a Drive thumbnail and verify the RAW placeholder renders cleanly with metadata and handoff actions.

## 4. Local Editor Handoff, Reveal in Finder & Conflict Prompt

- Trigger **Local Editor Handoff** into Photoshop or Lightroom and verify the file opens cleanly.
- Trigger **Reveal in Finder** and verify Finder selects the cached local file.
- Modify the local file and verify the local-edit conflict prompt appears as expected.

## 5. macOS `Cmd` Shortcuts & Client Share Link Auto-Copy

- Verify `Cmd+A`, `Cmd+L`, `Cmd+Backspace` (in both Explorer and Lightbox), and `Cmd+Z` Undo.
- Upload a file and verify the **Client Share Link** auto-copies to the clipboard with no clipboard loop, and manual **Paste** (`Cmd+V`) still works normally.

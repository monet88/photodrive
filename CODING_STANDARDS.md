# PhotoDrive Coding & Review Standards

Review-time judgement calls for `code-review` and `ponytail-review`. Mechanical checks (`ruff`, `pyright`, `node --check`, `GLOSSARY.md` `_Avoid_` scan) are enforced by `scripts/check.py` and CI, not repeated here.

## 1. Untrusted Drive Metadata at OS & WebView Boundaries

- **No shell/script string interpolation**: Never embed Google Drive file/folder names or IDs into PowerShell, AppleScript, or shell strings (PowerShell 5.1 treats Unicode smart quotes `‘`/`’` as string delimiters). Pass untrusted strings via UTF-8 Base64, process environment variables, or `argv`.
- **Edit Cache path safety**: Sanitize `folder_id` and filenames against path traversal (`..`, separators) and Windows reserved device names before creating paths under the Edit Cache.
- **Loopback Pixel Cache XSS guard**: Restrict served `Content-Type` to an explicit raster image MIME allowlist and set restrictive `Content-Security-Policy` headers so SVG or HTML payloads cannot execute in WebView.

## 2. Multi-Account Isolation

- Scope every persisted and in-memory store (`Cleaner`, `PixelCache`, `UndoTrash`, `gallery.js` item/thumbnail URLs, `explorer_list` pagination) by `account_email`.
- Clear or re-key UI caches and abort in-flight paging/prefetch requests on `switch_account` and `remove_account`.

## 3. Settings & CI Least-Privilege

- **No cross-setting clobbering**: Toggling one setting (e.g., Clipboard Watch) must preserve independent user opt-outs (`auto_copy_share_link`).
- **CI permissions & secrets**: Keep workflow-level `permissions: contents: read`; restrict `contents: write` and release/OAuth secrets to trusted tag/release jobs (`refs/tags/v*` or explicit `workflow_dispatch`), never PRs.
- **Upstream auto-updater**: Keep `hoangdiep99/DriveFlow` auto-updater and external telemetry disabled (`tests/test_t11_foundation.py`).
- **Frozen seam**: Keep `core/transfer.py` untouched (`ADR-0002`).

## 4. Release Gating

- Never promote a GitHub Release or upload to Cloudflare R2 before all checks in `docs/mac-release-smoke-test.md` are verified on real macOS. `v*` tags stage Draft Releases only.

## 5. Test Fidelity & Windows Live Probes

- Reject tautology tests that mock away the invariant being tested (e.g., asserting a status flag when the underlying handler or cache mutation is stubbed out).
- Never invoke unmocked `os.startfile` or shell-open on unregistered RAW extensions (`.cr3`, `.arw`, `.nef`, `.dng`) during automated QA; Windows blocks on the "Open with" dialog.
- Bound every subprocess or OS probe with an explicit `timeout`.

## 6. Large-Diff Review Chunking

- When a branch diff exceeds ~2,000 lines, split review passes by seam (`Security & CI`, `Backend Caches & Auth`, `UI State & DOM`, `Tests`) instead of squeezing everything into one summary pass.

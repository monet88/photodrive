# Build the Gallery on DriveFlow instead of TPDriver

We build the team photo gallery by extending `hoangdiep99/DriveFlow` (Python + `pywebview`) rather than `Tpdriver-app/TPDriver` (Python + `PySide6`). `DriveFlow` already provides a studio-grade dark UI, 8 responsive Explorer grid layouts, incremental batch rendering, and a working Studio Lightbox, cutting delivery effort by more than half while giving the photography team a polished interface from day one.

## Considered Options

- **Extend `Tpdriver-app/TPDriver` (PySide6)**: Cleaner 15-file codebase with built-in Bearer-authenticated `thumbnail_bytes`, disk cache folder, Undo Trash, and auto-copy share link, but uses plain Qt Fusion styling and has no Lightbox; reaching studio-grade polish would require custom Qt item delegates, full stylesheet work, and a ground-up Lightbox widget.
- **Extend `hoangdiep99/DriveFlow` (chosen)**: Ships polished UI and Lightbox already, with macOS `.dmg` GitHub Actions packaging in place.

## Consequences

- All thumbnail and 2048px image loads must route through a Python backend local cache proxy (OAuth Bearer auth, retry/pacing, 100–200 MB disk LRU) instead of bare WebView `<img src="thumbnailLink">` requests.
- New gallery features (Gallery Mode, Slideshow/RAW Lightbox upgrades, Undo Trash, Auto-Copy Client Share Link, Local Editor Handoff) must live in dedicated JS/CSS/Python modules to avoid destabilizing the existing 5,342-line `ui/app.js`.
- Specific proven behaviors are ported selectively from `TPDriver` (Undo Trash, auto-copy share link, OS file launcher) and `GDrive_Turbo_Copy` (`pacer.py`/`retry.py` if needed for thumbnail rate limits).

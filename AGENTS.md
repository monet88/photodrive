## Agent skills

### Issue tracker

GitHub Issues in `monet88/photodrive` via `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context (`GLOSSARY.md` and `docs/adr/` at repo root). See `docs/agents/domain.md`.

### Local test runner (Windows)

Always run `pytest` via the repo virtualenv (`.\.venv\Scripts\python.exe -m pytest`) rather than global `python -m pytest`, which loads a system `xonsh` pytest plugin that fails under non-console runners (`NoConsoleScreenBufferError`). Seam 3 headless browser tests also use `.venv`'s Python `playwright`.

### Wave 1 safety gate (upstream auto-updater)

Disable or retarget all three upstream `hoangdiep99/DriveFlow` auto-updater seams (`core/updater.py`, `ui/app.js` `triggerFocusUpdateCheck` / `#updateWebBtn`, and `main.py` `_bg_update_loop` / `on_shown`) in the **first implementation wave** so stock `DriveFlow` releases can never overwrite PhotoDrive or send external telemetry.

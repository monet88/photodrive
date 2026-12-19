## Agent skills

### Issue tracker

GitHub Issues in `monet88/photodrive` via `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context (`GLOSSARY.md` and `docs/adr/` at repo root). See `docs/agents/domain.md`.

### Coding standards (review)

See `CODING_STANDARDS.md` for review-time judgement calls (security boundaries, multi-account isolation, test fidelity).

### Architecture seams

See `docs/research/driveflow-extension-seams.md` (symbol-keyed map for `ui/app.js`, `ui/gallery.js`, `core/gallery_bridge.py`, `main.py`). Outline files >1,500 LOC once with `quick_outline` before reading slices.

### Release gate

See `docs/mac-release-smoke-test.md` (required before promoting any `v*` Draft Release).

### Local checks & test runner (Windows)

Always run Python checks and tests via `.venv` (`.\.venv\Scripts\python.exe`) rather than global `python`, which loads a system `xonsh` pytest plugin that fails under non-console runners (`NoConsoleScreenBufferError`).
- Static gate (also run by `.githooks/pre-commit`): `.\.venv\Scripts\python.exe scripts/check.py`
- Python tests: `.\.venv\Scripts\python.exe -m pytest -q -m "not browser"` (~16s)
- Browser tests (Seam 3 Playwright): `.\.venv\Scripts\python.exe -m pytest -q -m "browser"` (~45–60s; set timeout >=90s)
- CI status: use `gh pr checks --watch` instead of polling.

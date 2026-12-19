"""Canonical static and terminology checks for PhotoDrive."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GLOSSARY_PATH = REPO_ROOT / "GLOSSARY.md"
USER_DOCS = (
    REPO_ROOT / "CHANGELOG.md",
    REPO_ROOT / "HUONG_DAN.md",
    REPO_ROOT / "README.md",
    REPO_ROOT / "README_MAC.md",
    REPO_ROOT / "docs" / "index.html",
    REPO_ROOT / "docs" / "mac-release-smoke-test.md",
)
STEP_TIMEOUT_SEC = 300
JS_FILES = (
    REPO_ROOT / "ui" / "app.js",
    REPO_ROOT / "ui" / "gallery.js",
    REPO_ROOT / "worker" / "src" / "index.js",
)


def load_avoid_terms(glossary_path: Path = GLOSSARY_PATH) -> list[str]:
    """Parse `_Avoid_:` terms from GLOSSARY.md."""
    terms: list[str] = []
    for line in glossary_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped.startswith("_Avoid_:"):
            continue
        raw = stripped.split(":", 1)[1]
        for part in raw.split(","):
            term = part.strip().strip("`")
            if term:
                terms.append(term)
    return terms


def check_glossary(
    glossary_path: Path = GLOSSARY_PATH,
    doc_paths: tuple[Path, ...] = USER_DOCS,
) -> int:
    """Return 0 if no `_Avoid_` glossary terms appear in user-facing docs."""
    terms = load_avoid_terms(glossary_path)
    if not terms:
        print("glossary check: no _Avoid_ terms found in GLOSSARY.md", file=sys.stderr)
        return 1

    ordered_terms = sorted(terms, key=len, reverse=True)
    pattern = re.compile(
        r"(?<!\w)(" + "|".join(re.escape(t) for t in ordered_terms) + r")(?!\w)",
        re.IGNORECASE,
    )
    violations: list[str] = []
    for doc in doc_paths:
        if not doc.is_file():
            continue
        rel = doc.relative_to(REPO_ROOT).as_posix()
        for lineno, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
            for match in pattern.finditer(line):
                violations.append(f"{rel}:{lineno}: avoided glossary term '{match.group(0)}'")

    if violations:
        for v in violations:
            print(v, file=sys.stderr)
        return 1
    print(f"glossary check passed ({len(terms)} avoided terms checked)")
    return 0


def _resolve_tool(*candidates: str) -> str | None:
    exe_dir = Path(sys.executable).absolute().parent
    for name in candidates:
        local = exe_dir / name
        if local.is_file():
            return str(local)
    for name in candidates:
        found = shutil.which(name)
        if found:
            return found
    return None


def _run_step(label: str, cmd: list[str], timeout: int = STEP_TIMEOUT_SEC) -> int:
    print(f"==> {label}: {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=REPO_ROOT, timeout=timeout)
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run PhotoDrive static and glossary checks.")
    parser.add_argument("--glossary-only", action="store_true", help="Only run GLOSSARY.md check.")
    parser.add_argument("--test", action="store_true", help="Also run non-browser pytest suite.")
    args = parser.parse_args(argv)

    if args.glossary_only:
        return check_glossary()

    ruff_bin = _resolve_tool("ruff.exe", "ruff")
    if not ruff_bin:
        print("ruff not found on PATH or in Python environment", file=sys.stderr)
        return 1

    pyright_bin = _resolve_tool("pyright.cmd", "pyright")
    if not pyright_bin:
        print("pyright not found on PATH or in Python environment", file=sys.stderr)
        return 1

    node_bin = _resolve_tool("node.exe", "node")
    if not node_bin:
        print("node not found on PATH", file=sys.stderr)
        return 1

    steps: list[tuple[str, list[str]]] = [
        ("ruff", [ruff_bin, "check", "."]),
        ("pyright", [pyright_bin, "--pythonpath", sys.executable]),
    ]
    for js_file in JS_FILES:
        rel = js_file.relative_to(REPO_ROOT).as_posix()
        steps.append((f"node --check {rel}", [node_bin, "--check", str(js_file)]))

    for label, cmd in steps:
        rc = _run_step(label, cmd)
        if rc != 0:
            return rc

    if check_glossary() != 0:
        return 1

    if args.test:
        rc = _run_step(
            "pytest (not browser)",
            [sys.executable, "-m", "pytest", "-q", "-m", "not browser"],
        )
        if rc != 0:
            return rc

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

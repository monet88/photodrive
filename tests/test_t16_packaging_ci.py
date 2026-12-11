"""Seam 1 and Seam 2 tests for Ticket #16 (CI gate, macOS ATS packaging, and desktop notifications)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_notifier_macos_escapes_backslashes_quotes_and_newlines(monkeypatch: pytest.MonkeyPatch):
    import core.notifier as notifier

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return MagicMock(returncode=0)

    monkeypatch.setattr(notifier.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(notifier.subprocess, "run", fake_run)

    # Run synchronously by replacing Thread.start with direct target execution
    class SyncThread:
        def __init__(self, target, daemon=True):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(notifier.threading, "Thread", SyncThread)

    title = 'Folder "A\\B"\nDone'
    message = 'Saved C:\\Users\\test\\file "1".\r\nLine 2'
    notifier.notify_desktop(title, message)

    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[0] == "osascript"
    assert cmd[1] == "-e"
    script = cmd[2]
    # No raw unescaped newlines inside AppleScript string
    assert "\n" not in script
    assert "\r" not in script
    # Backslashes and quotes must be escaped
    assert 'Folder \\"A\\\\B\\"\\nDone' in script
    assert 'Saved C:\\\\Users\\\\test\\\\file \\"1\\".\\nLine 2' in script


def test_notifier_windows_uses_photodrive_app_user_model_id(monkeypatch: pytest.MonkeyPatch):
    import core.notifier as notifier

    assert notifier.WINDOWS_APP_USER_MODEL_ID == "PhotoDrive.Gallery"

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return MagicMock(returncode=0)

    monkeypatch.setattr(notifier.platform, "system", lambda: "Windows")
    monkeypatch.setattr(notifier.subprocess, "run", fake_run)

    class SyncThread:
        def __init__(self, target, daemon=True):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(notifier.threading, "Thread", SyncThread)

    notifier.notify_desktop("PhotoDrive", "All files downloaded")

    assert len(calls) == 1
    cmd = calls[0]
    assert cmd[0] == "powershell"
    ps_script = cmd[-1]
    assert "CreateToastNotifier('PhotoDrive.Gallery')" in ps_script
    assert "Drive Downloader" not in ps_script


def test_notifier_windows_neutralizes_unicode_smart_quote_injection():
    import base64
    import platform
    import re
    import subprocess
    import core.notifier as notifier

    evil_title = "Shoot\u2019)); Write-Output PWNED; #"
    evil_msg = "Client\u2018s \u2019Photo\u2019 'test'\r\nLine 2"
    ps_script = notifier.build_windows_toast_script(evil_title, evil_msg)

    assert "Write-Output" not in ps_script
    assert "PWNED" not in ps_script
    assert "\u2019" not in ps_script
    b64_matches = re.findall(r"FromBase64String\('([^']+)'\)", ps_script)
    assert len(b64_matches) == 2
    assert base64.b64decode(b64_matches[0]).decode("utf-8") == evil_title
    assert base64.b64decode(b64_matches[1]).decode("utf-8") == evil_msg

    if platform.system() == "Windows":
        check_cmd = (
            "$errs = $null; "
            "$ast = [System.Management.Automation.Language.Parser]::ParseInput($env:PD_PS_TEST, [ref]$null, [ref]$errs); "
            "if ($errs.Count -gt 0) { Write-Error ('PARSE_ERRORS=' + $errs.Count); exit 1 }; "
            "Write-Output 'AST_OK'"
        )
        env = dict(**__import__("os").environ, PD_PS_TEST=ps_script)
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", check_cmd],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        assert proc.returncode == 0
        assert "AST_OK" in proc.stdout


def test_installer_iss_stamps_matching_app_user_model_id():
    import core.notifier as notifier

    iss_text = (REPO_ROOT / "build" / "installer.iss").read_text(encoding="utf-8")
    expected_line = f'Name: "{{autoprograms}}\\DriveFlow"; Filename: "{{app}}\\DriveFlow.exe"; AppUserModelID: "{notifier.WINDOWS_APP_USER_MODEL_ID}"'
    assert expected_line in iss_text


def test_build_mac_sh_injects_ats_dynamic_version_and_strict_codesign():
    mac_sh = (REPO_ROOT / "build" / "build_mac.sh").read_text(encoding="utf-8")

    # Dynamic version from core/config.py instead of hardcoded 2.7.11
    assert "from core.config import APP_VERSION" in mac_sh
    assert "CFBundleShortVersionString $APP_VERSION" in mac_sh or 'CFBundleShortVersionString "$APP_VERSION"' in mac_sh
    assert "CFBundleShortVersionString 2.7.11" not in mac_sh

    # macOS 14+ ATS loopback keys (without NSAllowsArbitraryLoads)
    assert "NSAppTransportSecurity" in mac_sh
    assert "NSAllowsLocalNetworking" in mac_sh
    assert "NSExceptionDomains" in mac_sh
    assert "127.0.0.1" in mac_sh
    assert "NSExceptionAllowsInsecureHTTPLoads" in mac_sh
    assert "NSAllowsArbitraryLoads" not in mac_sh

    # Plist validation and strict codesign
    assert 'plutil -lint "$PLIST"' in mac_sh
    assert 'codesign --force --deep --sign - "dist/DriveFlow.app"' in mac_sh
    assert 'codesign --force --deep --sign - "dist/DriveFlow.app" || true' not in mac_sh


def test_build_yml_gates_packaging_with_python_and_browser_tests():
    import re

    yml = (REPO_ROOT / ".github" / "workflows" / "build.yml").read_text(encoding="utf-8")

    # Triggers: push (including v* tags), pull_request, workflow_dispatch
    assert "push:" in yml
    assert "pull_request:" in yml
    assert "workflow_dispatch:" in yml
    assert '"v*"' in yml or "'v*'" in yml

    # Split jobs by top-level 2-space indent keys under jobs:
    jobs_section = yml.split("\njobs:\n", 1)[1]
    job_blocks: dict[str, str] = {}
    current_name: str | None = None
    current_lines: list[str] = []
    for line in jobs_section.splitlines():
        m = re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", line)
        if m:
            if current_name is not None:
                job_blocks[current_name] = "\n".join(current_lines)
            current_name = m.group(1)
            current_lines = []
        elif current_name is not None:
            current_lines.append(line)
    if current_name is not None:
        job_blocks[current_name] = "\n".join(current_lines)

    # test-python job
    assert "test-python" in job_blocks
    tp = job_blocks["test-python"]
    assert "windows-latest" in tp
    assert "macos-latest" in tp
    assert 'python-version: "3.13"' in tp
    assert "requirements.txt" in tp
    assert "pytest" in tp
    assert '-m "not browser"' in tp

    # test-browser job (Python playwright, zero Node tooling)
    assert "test-browser" in job_blocks
    tb = job_blocks["test-browser"]
    assert "playwright" in tb
    assert "playwright install chromium" in tb
    assert '-m "browser"' in tb
    for forbidden_node in ("setup-node", "npm ", "npx ", "package.json", "node-version"):
        assert forbidden_node not in tb

    # Packaging jobs gated on both test jobs + trusted refs, workflow-level read-only permissions
    top_header = yml.split("\njobs:\n", 1)[0]
    assert "contents: read" in top_header
    assert "contents: write" not in top_header
    assert 'branches: ["**"]' not in top_header

    for pkg_job in ("build-windows", "build-macos-arm64", "build-macos-intel"):
        assert pkg_job in job_blocks
        assert "needs: [test-python, test-browser]" in job_blocks[pkg_job]
        assert "startsWith(github.ref, 'refs/tags/v')" in job_blocks[pkg_job]
        assert "workflow_dispatch" in job_blocks[pkg_job]

    assert "continue-on-error: true" not in job_blocks["build-macos-arm64"]


def test_mac_release_smoke_test_gate_documented_and_linked():
    smoke_doc = REPO_ROOT / "docs" / "mac-release-smoke-test.md"
    assert smoke_doc.is_file()
    content = smoke_doc.read_text(encoding="utf-8")
    for keyword in (
        "NSAllowsLocalNetworking",
        "127.0.0.1",
        "NSAllowsArbitraryLoads",
        "~/Library/Caches/DriveDownloader/pixel_cache",
        "=s2048",
        "Reveal in Finder",
        "Cmd+A",
        "Client Share Link",
    ):
        assert keyword in content

    readme_mac = (REPO_ROOT / "README_MAC.md").read_text(encoding="utf-8")
    assert "docs/mac-release-smoke-test.md" in readme_mac
    assert "DriveFlow-macOS-arm64" in readme_mac
    assert "DriveFlow-macOS-x86_64" in readme_mac


def test_notifier_windows_aumid_registry_registration():
    import core.notifier as notifier

    writes: list[tuple[str, str, str]] = []
    class _FakeKey:
        def __init__(self, path): self.path = path
        def __enter__(self): return self
        def __exit__(self, *_a): pass
    class _FakeWinreg:
        HKEY_CURRENT_USER = "HKCU"
        REG_SZ = 1
        def CreateKey(self, _hive, path):
            return _FakeKey(path)
        def SetValueEx(self, key, name, _res, _typ, val):
            writes.append((key.path, name, val))

    assert notifier._ensure_windows_aumid_registered(winreg_mod=_FakeWinreg(), force=True) is True
    assert writes == [(r"Software\Classes\AppUserModelId\PhotoDrive.Gallery", "DisplayName", "PhotoDrive Gallery")]

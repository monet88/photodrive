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

    # lint-typecheck job (ruff + pyright enforced before packaging)
    assert "lint-typecheck" in job_blocks
    lt = job_blocks["lint-typecheck"]
    assert "ruff check ." in lt
    assert "pyright" in lt

    # test-python job
    assert "test-python" in job_blocks
    tp = job_blocks["test-python"]
    assert "windows-latest" in tp
    assert "macos-latest" in tp
    assert 'python-version: "3.13"' in tp
    assert "requirements.txt" in tp
    assert "pytest" in tp
    assert '-m "not browser"' in tp

    # test-browser job (Python playwright on Windows & macOS, zero Node tooling)
    assert "test-browser" in job_blocks
    tb = job_blocks["test-browser"]
    assert "windows-latest" in tb
    assert "macos-latest" in tb
    assert "playwright" in tb
    assert "playwright install chromium" in tb
    assert '-m "browser"' in tb
    for forbidden_node in ("setup-node", "npm ", "npx ", "package.json", "node-version"):
        assert forbidden_node not in tb

    # Packaging jobs gated on lint-typecheck + test jobs + trusted refs, workflow-level read-only permissions
    top_header = yml.split("\njobs:\n", 1)[0]
    assert "contents: read" in top_header
    assert "contents: write" not in top_header
    assert 'branches: ["**"]' not in top_header
    assert "promote_tag:" in top_header
    assert "mac_smoke_test_verified:" in top_header

    for pkg_job in ("build-windows", "build-macos-arm64", "build-macos-intel"):
        assert pkg_job in job_blocks
        assert "needs: [lint-typecheck, test-python, test-browser]" in job_blocks[pkg_job]
        assert "startsWith(github.ref, 'refs/tags/v')" in job_blocks[pkg_job]
        assert "workflow_dispatch" in job_blocks[pkg_job]
        # Individual build jobs never auto-publish live on tag push
        assert "publish_assets.py" not in job_blocks[pkg_job]

    assert "continue-on-error: true" not in job_blocks["build-macos-arm64"]

    # Tag pushes stage a Draft GitHub Release only; promotion requires explicit real-Mac sign-off
    assert "stage-draft-release" in job_blocks
    stage = job_blocks["stage-draft-release"]
    assert "needs: [build-windows, build-macos-arm64, build-macos-intel]" in stage
    assert "publish_assets.py --draft" in stage

    assert "promote-release" in job_blocks
    promote = job_blocks["promote-release"]
    assert "inputs.promote_tag" in promote
    assert "inputs.mac_smoke_test_verified" in promote
    assert "publish_assets.py --promote" in promote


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

    # Verify runtime type-hint reflection succeeds (Any imported properly)
    import typing

    hints = typing.get_type_hints(notifier._ensure_windows_aumid_registered)
    assert hints["winreg_mod"] is typing.Any
    assert hints["return"] is bool


def test_publish_assets_draft_staging_and_mac_smoke_test_promotion_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import importlib.util

    spec = importlib.util.spec_from_file_location("publish_assets", REPO_ROOT / "build" / "publish_assets.py")
    assert spec is not None and spec.loader is not None
    pub = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pub)

    win_exe = tmp_path / "DriveFlow-Setup.exe"
    mac_dmg = tmp_path / "DriveFlow-macOS-arm64.dmg"
    win_exe.write_bytes(b"exe")
    mac_dmg.write_bytes(b"dmg")

    monkeypatch.setenv("GITHUB_REPOSITORY", "monet88/photodrive")
    monkeypatch.setenv("GH_TOKEN", "fake-token")
    monkeypatch.setenv("TAG", "v1.0.0")
    monkeypatch.delenv("MAC_SMOKE_TEST_VERIFIED", raising=False)

    gh_calls: list[list[str]] = []
    r2_calls: list[tuple[str, list[str]]] = []

    def fake_run(cmd, **kwargs):
        gh_calls.append(list(cmd))
        if cmd[:3] == ["gh", "release", "view"]:
            if any("--json" in c for c in cmd) and "assets" in cmd[-1]:
                payload = '{"isDraft": true, "assets": [{"name": "DriveFlow-Setup.exe"}, {"name": "DriveFlow-macOS-arm64.dmg"}]}'
                return MagicMock(returncode=0, stdout=payload)
            return MagicMock(returncode=1, stdout="")
        if cmd[:3] == ["gh", "release", "download"]:
            dl_dir = Path(cmd[cmd.index("--dir") + 1])
            (dl_dir / "DriveFlow-Setup.exe").write_bytes(b"exe")
            (dl_dir / "DriveFlow-macOS-arm64.dmg").write_bytes(b"dmg")
            return MagicMock(returncode=0)
        return MagicMock(returncode=0, stdout="")

    monkeypatch.setattr(pub.subprocess, "run", fake_run)
    monkeypatch.setattr(pub, "_publish_r2", lambda tag, files: r2_calls.append((tag, [f.name for f in files])))

    # 1. --draft creates a Draft release and never touches Cloudflare R2
    rc = pub.main(["--draft", str(win_exe), str(mac_dmg)])
    assert rc == 0
    assert any(c[:3] == ["gh", "release", "create"] and "--draft" in c for c in gh_calls)
    assert any(c[:3] == ["gh", "release", "upload"] for c in gh_calls)
    assert r2_calls == []

    # 1b. --draft with missing macOS .dmg fails fast instead of staging partial Draft
    with pytest.raises(RuntimeError, match=r"macOS \(\.dmg\)"):
        pub.main(["--draft", str(win_exe)])

    # 2. --promote without mac_smoke_test_verified is blocked
    gh_calls.clear()
    with pytest.raises(RuntimeError, match="mac-release-smoke-test.md"):
        pub.main(["--promote"])
    assert gh_calls == []
    assert r2_calls == []

    # 2b. --promote with invalid non-v* tag fails non-zero (never silently exits 0)
    monkeypatch.setenv("TAG", "1.0.0")
    with pytest.raises(RuntimeError, match="Invalid release tag"):
        pub.main(["--promote", "--mac-smoke-test-verified"])
    monkeypatch.setenv("TAG", "v1.0.0")

    # 2c. --promote refuses to re-promote an already-published release
    def fake_run_already_published(cmd, **kwargs):
        if cmd[:3] == ["gh", "release", "view"]:
            return MagicMock(
                returncode=0,
                stdout='{"isDraft": false, "assets": [{"name": "DriveFlow-Setup.exe"}, {"name": "DriveFlow-macOS-arm64.dmg"}]}',
            )
        return MagicMock(returncode=0, stdout="")

    monkeypatch.setattr(pub.subprocess, "run", fake_run_already_published)
    with pytest.raises(RuntimeError, match="already published"):
        pub.main(["--promote", "--mac-smoke-test-verified"])
    assert r2_calls == []

    # 3. --promote with incomplete assets (missing macOS .dmg) is blocked
    def fake_run_missing_mac(cmd, **kwargs):
        if cmd[:3] == ["gh", "release", "view"]:
            return MagicMock(returncode=0, stdout='{"isDraft": true, "assets": [{"name": "DriveFlow-Setup.exe"}]}')
        return MagicMock(returncode=0, stdout="")

    monkeypatch.setattr(pub.subprocess, "run", fake_run_missing_mac)
    with pytest.raises(RuntimeError, match=r"macOS \(\.dmg\)"):
        pub.main(["--promote", "--mac-smoke-test-verified"])
    assert r2_calls == []

    # 4. --promote with confirmation + complete assets uploads to R2 and publishes (--draft=false)
    monkeypatch.setattr(pub.subprocess, "run", fake_run)
    gh_calls.clear()
    rc_prom = pub.main(["--promote", "--mac-smoke-test-verified"])
    assert rc_prom == 0
    assert r2_calls == [("v1.0.0", ["DriveFlow-macOS-arm64.dmg", "DriveFlow-Setup.exe"])]
    assert any(c[:3] == ["gh", "release", "edit"] and "--draft=false" in c for c in gh_calls)

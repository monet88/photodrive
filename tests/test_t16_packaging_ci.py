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
    assert "node --check ui/app.js" in lt
    assert "ui/gallery.js" in lt
    assert "worker/src/index.js" in lt
    assert "python scripts/check.py --glossary-only" in lt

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
    assert "r2_only:" in top_header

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
    assert 'publish_assets.py --draft "dist-release/**/*"' in stage

    assert "promote-release" in job_blocks
    promote = job_blocks["promote-release"]
    assert "github.ref == 'refs/heads/main'" in promote
    assert "environment: production-release" in promote
    assert "inputs.promote_tag" in promote
    assert "inputs.mac_smoke_test_verified" in promote
    assert "inputs.r2_only" in promote
    assert "publish_assets.py --promote" in promote
    assert "publish_assets.py --r2-only" in promote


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

    win_setup = tmp_path / "DriveFlow-Setup.exe"
    win_exe = tmp_path / "DriveFlow.exe"
    mac_arm = tmp_path / "DriveFlow-macOS-arm64.dmg"
    mac_intel = tmp_path / "DriveFlow-macOS-x86_64.dmg"
    win_setup.write_bytes(b"setup-exe")
    win_exe.write_bytes(b"portable-exe")
    mac_arm.write_bytes(b"dmg-arm64")
    mac_intel.write_bytes(b"dmg-x86_64")
    staged_files = [win_setup, win_exe, mac_arm, mac_intel]
    checksums_tmp = tmp_path / "_staged_SHA256SUMS.txt"
    expected_manifest_sha = pub._write_checksums(staged_files, checksums_tmp)
    checksums_bytes = checksums_tmp.read_bytes()

    monkeypatch.setenv("GITHUB_REPOSITORY", "monet88/photodrive")
    monkeypatch.setenv("GH_TOKEN", "fake-token")
    monkeypatch.setenv("TAG", "v1.0.0")
    monkeypatch.setenv("R2_ACCOUNT_ID", "acct-test")
    monkeypatch.setenv("R2_BUCKET", "bucket-test")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "ak-test")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "sk-test")
    monkeypatch.delenv("MAC_SMOKE_TEST_VERIFIED", raising=False)
    monkeypatch.delenv("EXPECTED_SHA256", raising=False)

    gh_calls: list[list[str]] = []
    gh_timeouts: list[object] = []
    r2_calls: list[tuple[str, list[str]]] = []
    call_order: list[str] = []
    uploaded_checksums: list[str] = []

    import json

    def fake_run(cmd, **kwargs):
        gh_calls.append(list(cmd))
        gh_timeouts.append(kwargs.get("timeout"))
        if cmd[:3] == ["gh", "release", "view"]:
            if any("--json" in c for c in cmd) and "assets" in cmd[-1]:
                payload = json.dumps({
                    "isDraft": True,
                    "assets": [{"name": p.name} for p in staged_files] + [{"name": "SHA256SUMS.txt"}],
                })
                return MagicMock(returncode=0, stdout=payload)
            return MagicMock(returncode=1, stdout="")
        if cmd[:3] == ["gh", "release", "upload"]:
            for arg in cmd:
                if str(arg).endswith("SHA256SUMS.txt") and Path(arg).is_file():
                    uploaded_checksums.append(Path(arg).read_text(encoding="utf-8"))
            return MagicMock(returncode=0)
        if cmd[:3] == ["gh", "release", "download"]:
            dl_dir = Path(cmd[cmd.index("--dir") + 1])
            for p in staged_files:
                (dl_dir / p.name).write_bytes(p.read_bytes())
            (dl_dir / "SHA256SUMS.txt").write_bytes(checksums_bytes)
            return MagicMock(returncode=0)
        if cmd[:3] == ["gh", "release", "edit"]:
            call_order.append("gh_edit")
            return MagicMock(returncode=0)
        return MagicMock(returncode=0, stdout="")

    def fake_publish_r2(tag, files):
        call_order.append("publish_r2")
        r2_calls.append((tag, [f.name for f in files]))

    monkeypatch.setattr(pub.subprocess, "run", fake_run)
    monkeypatch.setattr(pub, "_publish_r2", fake_publish_r2)

    # 1. --draft creates a Draft release with all 4 binaries + SHA256SUMS.txt and never touches R2
    rc = pub.main(["--draft", *(str(p) for p in staged_files)])
    assert rc == 0
    assert any(c[:3] == ["gh", "release", "create"] and "--draft" in c for c in gh_calls)
    assert any(c[:3] == ["gh", "release", "upload"] for c in gh_calls)
    assert len(uploaded_checksums) == 1
    assert "DriveFlow-macOS-x86_64.dmg" in uploaded_checksums[0]
    assert r2_calls == []

    # 1b. --draft rejects missing x86_64 dmg or missing DriveFlow.exe
    with pytest.raises(RuntimeError, match="DriveFlow-macOS-x86_64.dmg"):
        pub.main(["--draft", str(win_setup), str(win_exe), str(mac_arm)])
    with pytest.raises(RuntimeError, match="DriveFlow.exe"):
        pub.main(["--draft", str(win_setup), str(mac_arm), str(mac_intel)])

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
                stdout=json.dumps({
                    "isDraft": False,
                    "assets": [{"name": p.name} for p in staged_files] + [{"name": "SHA256SUMS.txt"}],
                }),
            )
        return MagicMock(returncode=0, stdout="")

    monkeypatch.setattr(pub.subprocess, "run", fake_run_already_published)
    with pytest.raises(RuntimeError, match="already published"):
        pub.main(["--promote", "--mac-smoke-test-verified"])
    assert r2_calls == []

    # 3. --promote with missing x86_64 .dmg is blocked
    def fake_run_missing_intel(cmd, **kwargs):
        if cmd[:3] == ["gh", "release", "view"]:
            return MagicMock(
                returncode=0,
                stdout=json.dumps({
                    "isDraft": True,
                    "assets": [
                        {"name": "DriveFlow-Setup.exe"},
                        {"name": "DriveFlow.exe"},
                        {"name": "DriveFlow-macOS-arm64.dmg"},
                        {"name": "SHA256SUMS.txt"},
                    ],
                }),
            )
        return MagicMock(returncode=0, stdout="")

    monkeypatch.setattr(pub.subprocess, "run", fake_run_missing_intel)
    with pytest.raises(RuntimeError, match="DriveFlow-macOS-x86_64.dmg"):
        pub.main(["--promote", "--mac-smoke-test-verified"])
    assert r2_calls == []

    # 3b. --promote rejects corrupted binary SHA-256 mismatch and wrong EXPECTED_SHA256
    def fake_run_corrupt_dmg(cmd, **kwargs):
        if cmd[:3] == ["gh", "release", "download"]:
            dl_dir = Path(cmd[cmd.index("--dir") + 1])
            for p in staged_files:
                (dl_dir / p.name).write_bytes(b"tampered" if p.name == "DriveFlow-macOS-arm64.dmg" else p.read_bytes())
            (dl_dir / "SHA256SUMS.txt").write_bytes(checksums_bytes)
            return MagicMock(returncode=0)
        return fake_run(cmd, **kwargs)

    monkeypatch.setattr(pub.subprocess, "run", fake_run_corrupt_dmg)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        pub.main(["--promote", "--mac-smoke-test-verified"])
    assert r2_calls == []

    monkeypatch.setattr(pub.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="SHA256SUMS.txt SHA-256 mismatch"):
        pub.main(["--promote", "--mac-smoke-test-verified", "--expected-sha256", "0" * 64])
    assert r2_calls == []

    # 3c. Failed gh release edit --draft=false aborts before touching R2
    def fake_run_edit_fails(cmd, **kwargs):
        if cmd[:3] == ["gh", "release", "edit"]:
            return MagicMock(returncode=1)
        return fake_run(cmd, **kwargs)

    monkeypatch.setattr(pub.subprocess, "run", fake_run_edit_fails)
    with pytest.raises(RuntimeError, match="gh release edit --draft=false failed"):
        pub.main(["--promote", "--mac-smoke-test-verified"])
    assert r2_calls == []

    # 4. --promote with confirmation + matching SHA-256 runs gh_edit BEFORE publish_r2
    monkeypatch.setattr(pub.subprocess, "run", fake_run)
    gh_calls.clear()
    gh_timeouts.clear()
    call_order.clear()
    rc_prom = pub.main(["--promote", "--mac-smoke-test-verified", "--expected-sha256", expected_manifest_sha])
    assert rc_prom == 0
    assert call_order == ["gh_edit", "publish_r2"]
    assert r2_calls == [(
        "v1.0.0",
        ["DriveFlow-macOS-arm64.dmg", "DriveFlow-macOS-x86_64.dmg", "DriveFlow-Setup.exe", "DriveFlow.exe"],
    )]
    assert any(c[:3] == ["gh", "release", "edit"] and "--draft=false" in c for c in gh_calls)
    assert gh_timeouts and all(isinstance(t, (int, float)) and t > 0 for t in gh_timeouts)

    # 5. Missing R2 secrets fail fast BEFORE downloading or editing the GitHub Release
    r2_calls.clear()
    gh_calls.clear()
    monkeypatch.delenv("R2_SECRET_ACCESS_KEY")
    with pytest.raises(RuntimeError, match="R2_SECRET_ACCESS_KEY"):
        pub.main(["--promote", "--mac-smoke-test-verified"])
    assert gh_calls == []
    assert r2_calls == []
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "sk-test")

    # 6. Asset validation rejects extras, case mismatches, and zero-byte files
    extra_file = tmp_path / "extra.zip"
    extra_file.write_bytes(b"extra")
    with pytest.raises(RuntimeError, match="unexpected asset"):
        pub.main(["--draft", *(str(p) for p in staged_files), str(extra_file)])
    with pytest.raises(RuntimeError, match="DriveFlow.exe"):
        pub._validate_release_assets([
            "DriveFlow-Setup.exe",
            "driveflow.exe",
            "DriveFlow-macOS-arm64.dmg",
            "DriveFlow-macOS-x86_64.dmg",
        ])
    zero_dir = tmp_path / "zero"
    zero_dir.mkdir()
    zero_files = []
    for p in staged_files:
        zp = zero_dir / p.name
        zp.write_bytes(b"" if p.name == "DriveFlow.exe" else p.read_bytes())
        zero_files.append(zp)
    with pytest.raises(RuntimeError, match="zero-byte"):
        pub.main(["--draft", *(str(p) for p in zero_files)])

    # 6b. --promote rejects zero-byte asset in release metadata before download
    def fake_run_zero_meta(cmd, **kwargs):
        if cmd[:3] == ["gh", "release", "view"]:
            return MagicMock(
                returncode=0,
                stdout=json.dumps({
                    "isDraft": True,
                    "assets": [
                        {"name": "DriveFlow-Setup.exe", "size": 10},
                        {"name": "DriveFlow.exe", "size": 0},
                        {"name": "DriveFlow-macOS-arm64.dmg", "size": 10},
                        {"name": "DriveFlow-macOS-x86_64.dmg", "size": 10},
                        {"name": "SHA256SUMS.txt", "size": 10},
                    ],
                }),
            )
        raise AssertionError(f"Unexpected gh call: {cmd}")

    monkeypatch.setattr(pub.subprocess, "run", fake_run_zero_meta)
    with pytest.raises(RuntimeError, match="zero-byte"):
        pub.main(["--promote", "--mac-smoke-test-verified"])

    # 7. --r2-only enforces ordering invariant (refuses Draft) and safely retries published release
    monkeypatch.setattr(pub.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="still a Draft"):
        pub.main(["--r2-only", "--mac-smoke-test-verified"])
    assert r2_calls == []

    def fake_run_published(cmd, **kwargs):
        gh_calls.append(list(cmd))
        if cmd[:3] == ["gh", "release", "view"]:
            return MagicMock(
                returncode=0,
                stdout=json.dumps({
                    "isDraft": False,
                    "assets": [{"name": p.name} for p in staged_files] + [{"name": "SHA256SUMS.txt"}],
                }),
            )
        if cmd[:3] == ["gh", "release", "download"]:
            dl_dir = Path(cmd[cmd.index("--dir") + 1])
            for p in staged_files:
                (dl_dir / p.name).write_bytes(p.read_bytes())
            (dl_dir / "SHA256SUMS.txt").write_bytes(checksums_bytes)
            return MagicMock(returncode=0)
        raise AssertionError(f"Unexpected gh call in --r2-only: {cmd}")

    monkeypatch.setattr(pub.subprocess, "run", fake_run_published)
    gh_calls.clear()
    call_order.clear()
    r2_calls.clear()
    with pytest.raises(RuntimeError, match="mac-release-smoke-test.md"):
        pub.main(["--r2-only"])
    rc_retry = pub.main(["--r2-only", "--mac-smoke-test-verified", "--expected-sha256", expected_manifest_sha])
    assert rc_retry == 0
    assert call_order == ["publish_r2"]
    assert not any(c[:3] == ["gh", "release", "edit"] for c in gh_calls)
    assert len(r2_calls) == 1

    # 8. _collect_files handles both dist-release/** and dist-release/**/* portably
    dist_dir = tmp_path / "dist-release"
    nested_dir = dist_dir / "sub"
    nested_dir.mkdir(parents=True)
    top_f = dist_dir / "top.exe"
    nested_f = nested_dir / "nested.dmg"
    top_f.write_bytes(b"a")
    nested_f.write_bytes(b"b")
    monkeypatch.chdir(tmp_path)
    assert {p.name for p in pub._collect_files(["dist-release/**"])} == {"top.exe", "nested.dmg"}
    assert {p.name for p in pub._collect_files(["dist-release/**/*"])} == {"top.exe", "nested.dmg"}


def test_python_collection_isolated_from_playwright():
    import subprocess
    import sys

    code = (
        "import importlib.abc, sys\n"
        "class _BlockPlaywright(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'playwright' or fullname.startswith('playwright.'):\n"
        "            raise ModuleNotFoundError('playwright blocked')\n"
        "sys.meta_path.insert(0, _BlockPlaywright())\n"
        "import pytest\n"
        "raise SystemExit(pytest.main(['--collect-only', '-q', '-m', 'not browser']))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"Collection failed without playwright:\n{proc.stdout}\n{proc.stderr}"


def test_glossary_avoid_terms_absent_from_user_docs():
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "check.py"), "--glossary-only"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"Glossary check failed:\n{proc.stdout}\n{proc.stderr}"


def test_worker_validates_version_and_malformed_uri_escapes():
    import json
    import subprocess

    worker_uri = (REPO_ROOT / "worker" / "src" / "index.js").as_uri()
    js_script = f"""
import worker from {json.dumps(worker_uri)};

async function runCase(method, pathAndQuery) {{
  const counts = new Map();
  const pending = [];
  const env = {{
    STATS: {{
      async get(k) {{ return counts.has(k) ? String(counts.get(k)) : null; }},
      async put(k, v) {{ counts.set(k, Number(v)); }},
    }},
  }};
  const ctx = {{ waitUntil(p) {{ pending.push(p); }} }};
  const req = new Request("https://dl.example.com" + pathAndQuery, {{ method }});
  const res = await worker.fetch(req, env, ctx);
  await Promise.all(pending);
  return {{
    status: res.status,
    location: res.headers.get("Location"),
    totalHits: Array.from(counts.values()).reduce((a, b) => a + b, 0),
  }};
}}

const results = {{
  malformedDl: await runCase("GET", "/dl/%E0%A4%A"),
  malformedHit: await runCase("POST", "/hit/%E0%A4%A"),
  badTraversal: await runCase("GET", "/dl/DriveFlow-Setup.exe?v=../../evil"),
  badSlash: await runCase("GET", "/dl/DriveFlow-Setup.exe?v=v1.0.0/extra"),
  badCrlf: await runCase("GET", "/dl/DriveFlow-Setup.exe?v=v1.0.0%0d%0aSet-Cookie:a=1"),
  badDotDot: await runCase("GET", "/dl/DriveFlow-Setup.exe?v=v1.0.0-a..b"),
  badPartial: await runCase("GET", "/dl/DriveFlow-Setup.exe?v=v1"),
  badCase: await runCase("GET", "/dl/DriveFlow-Setup.exe?v=LATEST"),
  badSpace: await runCase("GET", "/dl/DriveFlow-Setup.exe?v=%20"),
  okDefault: await runCase("GET", "/dl/DriveFlow-Setup.exe"),
  okLatest: await runCase("GET", "/dl/DriveFlow-Setup.exe?v=latest"),
  okSemverV: await runCase("GET", "/dl/DriveFlow-Setup.exe?v=v1.2.3"),
  okSemverPre: await runCase("GET", "/dl/DriveFlow-macOS-arm64.dmg?v=v1.2.3-beta.1"),
  okHead: await runCase("HEAD", "/dl/DriveFlow-Setup.exe?v=v1.2.3"),
}};
console.log(JSON.stringify(results));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", js_script],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"Worker script failed:\n{proc.stdout}\n{proc.stderr}"
    data = json.loads(proc.stdout)

    for key in (
        "malformedDl",
        "malformedHit",
        "badTraversal",
        "badSlash",
        "badCrlf",
        "badDotDot",
        "badPartial",
        "badCase",
        "badSpace",
    ):
        assert data[key]["status"] in (400, 404), f"{key}: {data[key]}"
        assert data[key]["totalHits"] == 0, f"{key} must not increment KV: {data[key]}"

    assert data["okDefault"]["status"] == 302
    assert data["okDefault"]["location"].endswith("/latest/DriveFlow-Setup.exe")
    assert data["okDefault"]["totalHits"] == 1
    assert data["okLatest"]["status"] == 302
    assert data["okLatest"]["location"].endswith("/latest/DriveFlow-Setup.exe")
    assert data["okSemverV"]["status"] == 302
    assert data["okSemverV"]["location"].endswith("/v1.2.3/DriveFlow-Setup.exe")
    assert data["okSemverPre"]["status"] == 302
    assert data["okSemverPre"]["location"].endswith("/v1.2.3-beta.1/DriveFlow-macOS-arm64.dmg")
    assert data["okHead"]["status"] == 302
    assert data["okHead"]["totalHits"] == 0


def test_check_runner_symlink_docs_regex_and_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import json
    import sys

    import scripts.check as check

    # 1. pyrightconfig.json includes "scripts"
    pyright_cfg = json.loads((REPO_ROOT / "pyrightconfig.json").read_text(encoding="utf-8"))
    assert "scripts" in pyright_cfg["include"]

    # 2. USER_DOCS includes HUONG_DAN.md and docs/index.html
    rel_docs = {p.relative_to(REPO_ROOT).as_posix() for p in check.USER_DOCS}
    assert "HUONG_DAN.md" in rel_docs
    assert "docs/index.html" in rel_docs

    # 3. _resolve_tool must not dereference sys.executable via Path.resolve()
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_py = venv_bin / "python"
    fake_py.write_text("", encoding="utf-8")
    fake_ruff = venv_bin / "ruff"
    fake_ruff.write_text("", encoding="utf-8")
    real_dir = tmp_path / "real_python"
    real_dir.mkdir()
    monkeypatch.setattr(sys, "executable", str(fake_py))
    monkeypatch.setattr(check.Path, "resolve", lambda _self: real_dir / "python3")
    monkeypatch.setattr(check.shutil, "which", lambda _name: None)
    assert check._resolve_tool("ruff") == str(fake_ruff)

    # 4. Glossary regex catches non-word terms cleanly
    glossary = tmp_path / "GLOSSARY.md"
    glossary.write_text("_Avoid_: .dmg, C++\n", encoding="utf-8")
    doc = tmp_path / "doc.md"
    doc.write_text("Avoid using C++ and .dmg here.\n", encoding="utf-8")
    monkeypatch.setattr(check, "REPO_ROOT", tmp_path)
    assert check.check_glossary(glossary_path=glossary, doc_paths=(doc,)) == 1

    # 5. _run_step passes an explicit positive timeout to subprocess.run
    seen_timeouts: list[object] = []

    def fake_run(cmd, **kwargs):
        seen_timeouts.append(kwargs.get("timeout"))
        return MagicMock(returncode=0)

    monkeypatch.setattr(check.subprocess, "run", fake_run)
    assert check._run_step("noop", ["echo", "ok"]) == 0
    assert seen_timeouts and isinstance(seen_timeouts[0], (int, float)) and seen_timeouts[0] > 0

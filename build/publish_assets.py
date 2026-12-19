"""Draft-gated publisher for GitHub Releases and Cloudflare R2.

Two explicit modes enforce the mandatory 5-point real-Mac .dmg smoke-test gate
(see docs/mac-release-smoke-test.md):
  1. --draft   : Stage built platform assets into a GitHub Draft Release (no public
                 release and no Cloudflare R2 upload).
  2. --promote : Verify macOS smoke-test confirmation and asset completeness, upload
                 the exact staged Draft assets to Cloudflare R2, and publish the
                 GitHub Release (--draft=false).
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Sequence

CHECKSUMS_FILENAME = "SHA256SUMS.txt"
GH_TIMEOUT_SEC = 60
GH_TRANSFER_TIMEOUT_SEC = 300
REQUIRED_RELEASE_ASSETS = (
    "DriveFlow-Setup.exe",
    "DriveFlow.exe",
    "DriveFlow-macOS-arm64.dmg",
    "DriveFlow-macOS-x86_64.dmg",
)


def _validate_release_assets(names: Sequence[str]) -> None:
    """Ensure staged release assets match the exact 4 required deliverables (case-sensitive, no extras)."""
    required_set = set(REQUIRED_RELEASE_ASSETS)
    found_list = list(names)
    found_set = set(found_list)
    if len(found_list) != len(found_set):
        raise RuntimeError(f"Duplicate release asset names found: {sorted(found_list)}.")
    missing = [req for req in REQUIRED_RELEASE_ASSETS if req not in found_set]
    if missing:
        raise RuntimeError(
            f"Cannot promote incomplete release; missing {', '.join(missing)} asset(s) "
            f"(found: {sorted(found_list)})."
        )
    extras = sorted(found_set - required_set)
    if extras:
        raise RuntimeError(
            f"Cannot promote release with unexpected asset(s): {', '.join(extras)} "
            f"(expected exactly: {list(REQUIRED_RELEASE_ASSETS)})."
        )


def _require_non_empty_files(files: Sequence[Path]) -> None:
    zero_byte = [p.name for p in files if p.stat().st_size == 0]
    if zero_byte:
        raise RuntimeError(f"Refusing zero-byte release asset(s): {', '.join(sorted(zero_byte))}.")


def _get_r2_config() -> tuple[str, str, str, str]:
    account_id = os.environ.get("R2_ACCOUNT_ID", "").strip()
    bucket = os.environ.get("R2_BUCKET", "").strip()
    access_key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
    missing = [
        name
        for name, val in (
            ("R2_ACCOUNT_ID", account_id),
            ("R2_BUCKET", bucket),
            ("R2_ACCESS_KEY_ID", access_key),
            ("R2_SECRET_ACCESS_KEY", secret_key),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(
            f"Cloudflare R2 secrets missing ({', '.join(missing)}); refusing to edit/promote release."
        )
    return account_id, bucket, access_key, secret_key


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_checksums(files: Sequence[Path], out_path: Path) -> str:
    lines = [
        f"{_sha256_file(p)}  {p.name}"
        for p in sorted(files, key=lambda p: p.name.lower())
        if p.name.lower() != CHECKSUMS_FILENAME.lower()
    ]
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return _sha256_file(out_path)


def _verify_checksums(tmp_dir: Path, expected_manifest_sha256: str = "") -> list[Path]:
    checksums_path = tmp_dir / CHECKSUMS_FILENAME
    if not checksums_path.is_file():
        raise RuntimeError(f"Missing {CHECKSUMS_FILENAME} in Draft Release {tmp_dir}.")
    if expected_manifest_sha256.strip():
        actual_manifest = _sha256_file(checksums_path)
        expected_clean = expected_manifest_sha256.strip().lower()
        if actual_manifest != expected_clean:
            raise RuntimeError(
                f"{CHECKSUMS_FILENAME} SHA-256 mismatch: expected {expected_clean}, got {actual_manifest}."
            )

    expected_hashes: dict[str, str] = {}
    for raw_line in checksums_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or len(parts[0]) != 64:
            raise RuntimeError(f"Malformed line in {CHECKSUMS_FILENAME}: {raw_line!r}")
        expected_hashes[parts[1].strip()] = parts[0].lower()

    if not expected_hashes:
        raise RuntimeError(f"{CHECKSUMS_FILENAME} is empty.")

    binary_files = sorted(
        (p for p in tmp_dir.iterdir() if p.is_file() and p.name != CHECKSUMS_FILENAME),
        key=lambda p: p.name.lower(),
    )
    _validate_release_assets([p.name for p in binary_files])
    _require_non_empty_files(binary_files)
    found_names = {p.name for p in binary_files}
    if found_names != set(expected_hashes.keys()):
        raise RuntimeError(
            f"Draft assets {sorted(found_names)} do not match {CHECKSUMS_FILENAME} {sorted(expected_hashes)}."
        )
    for p in binary_files:
        actual = _sha256_file(p)
        if actual != expected_hashes[p.name]:
            raise RuntimeError(
                f"SHA-256 mismatch for {p.name}: expected {expected_hashes[p.name]}, got {actual}."
            )
    return binary_files


def _stage_github_draft_release(tag: str, files: list[Path]) -> None:
    bin_files = [p for p in files if p.name != CHECKSUMS_FILENAME]
    _validate_release_assets([p.name for p in bin_files])
    _require_non_empty_files(bin_files)
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    if not repo or not token:
        print("GITHUB_REPOSITORY or GH_TOKEN missing — skipping GitHub Draft Release staging.")
        return

    view_res = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repo, "--json", "isDraft"],
        capture_output=True,
        text=True,
        timeout=GH_TIMEOUT_SEC,
    )
    if view_res.returncode != 0:
        notes = (
            f"Draft release candidate **PhotoDrive {tag}** (Windows x64 + macOS Apple Silicon & Intel).\n\n"
            "Pending mandatory 5-point real-Mac `.dmg` smoke-test checklist "
            "(`docs/mac-release-smoke-test.md`). Promote via `workflow_dispatch` with "
            "`promote_tag` and `mac_smoke_test_verified=true` after all 5 checks pass."
        )
        create_res = subprocess.run(
            [
                "gh",
                "release",
                "create",
                tag,
                "--repo",
                repo,
                "--draft",
                "--title",
                f"PhotoDrive {tag}",
                "--notes",
                notes,
            ],
            check=False,
            timeout=GH_TIMEOUT_SEC,
        )
        if create_res.returncode != 0:
            raise RuntimeError(f"gh release create --draft failed with exit code {create_res.returncode}")
    else:
        try:
            meta = json.loads(view_res.stdout or "{}")
        except json.JSONDecodeError:
            meta = {}
        if meta.get("isDraft") is False:
            raise RuntimeError(
                f"Release {tag} is already published; refusing to overwrite published assets in --draft mode."
            )

    with tempfile.TemporaryDirectory(prefix="photodrive-stage-") as tmp_dir:
        checksums_path = Path(tmp_dir) / CHECKSUMS_FILENAME
        manifest_sha = _write_checksums(bin_files, checksums_path)
        print(f"Generated {CHECKSUMS_FILENAME} (sha256={manifest_sha}) for {len(bin_files)} release asset(s).")
        file_args = [str(p) for p in [*bin_files, checksums_path]]
        last_rc = 1
        for attempt in range(4):
            res = subprocess.run(
                ["gh", "release", "upload", tag, *file_args, "--repo", repo, "--clobber"],
                check=False,
                timeout=GH_TRANSFER_TIMEOUT_SEC,
            )
            last_rc = res.returncode
            if last_rc == 0:
                break
            time.sleep(2 * (attempt + 1))
        if last_rc != 0:
            raise RuntimeError(f"gh release upload failed with exit code {last_rc}")
    print(f"Staged {len(bin_files)} asset(s) + {CHECKSUMS_FILENAME} to Draft GitHub Release {tag} (not published).")


VERSION_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$")


def _publish_r2(tag: str, files: list[Path], *, update_latest: bool = True) -> None:
    account_id, bucket, access_key, secret_key = _get_r2_config()

    import boto3  # pyright: ignore[reportMissingImports]
    from botocore.config import Config  # pyright: ignore[reportMissingImports]

    s3 = boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name="auto",
        config=Config(signature_version="s3v4"),
    )

    # Upload all immutable versioned objects first so a partial failure never mixes latest/.
    for p in files:
        ctype = "application/x-msdownload" if p.suffix.lower() == ".exe" else "application/octet-stream"
        ver_key = f"{tag}/{p.name}"
        s3.upload_file(
            str(p), bucket, ver_key, ExtraArgs={"ContentType": ctype, "CacheControl": "public, max-age=31536000"}
        )
        print(f"Uploaded to R2: {ver_key}")

    if not update_latest:
        print(f"Skipped R2 latest/ update for non-latest release {tag}.")
        return

    for p in files:
        ctype = "application/x-msdownload" if p.suffix.lower() == ".exe" else "application/octet-stream"
        lat_key = f"latest/{p.name}"
        s3.upload_file(
            str(p), bucket, lat_key, ExtraArgs={"ContentType": ctype, "CacheControl": "public, max-age=300"}
        )
        print(f"Uploaded to R2: {lat_key}")

    listed = s3.list_objects_v2(Bucket=bucket, Prefix=f"{tag}/")
    assets = []
    for obj in sorted(listed.get("Contents") or [], key=lambda x: x.get("Key", "")):
        key = obj.get("Key", "")
        name = key.split("/", 1)[-1]
        if not name:
            continue
        assets.append({"name": name, "size": int(obj.get("Size") or 0)})

    manifest = json.dumps({"tag": tag, "version": tag.lstrip("v"), "assets": assets}, ensure_ascii=False).encode(
        "utf-8"
    )
    s3.put_object(
        Bucket=bucket,
        Key="latest/version.json",
        Body=manifest,
        ContentType="application/json; charset=utf-8",
        CacheControl="no-cache, max-age=60",
    )
    print(f"Updated R2 manifest latest/version.json with {len(assets)} asset(s): {[a['name'] for a in assets]}")


def _promote_release(
    tag: str,
    *,
    mac_smoke_test_verified: bool,
    expected_sha256: str = "",
    r2_only: bool = False,
) -> None:
    if not mac_smoke_test_verified:
        raise RuntimeError(
            "Promotion blocked: mandatory 5-point real-Mac .dmg smoke test "
            "(docs/mac-release-smoke-test.md) has not been confirmed "
            "(pass --mac-smoke-test-verified or MAC_SMOKE_TEST_VERIFIED=true)."
        )

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    if not repo or not token:
        raise RuntimeError("GITHUB_REPOSITORY and GH_TOKEN are required to promote a release.")
    # Fail fast before mutating the GitHub Release so missing R2 secrets never strand a promotion.
    _get_r2_config()

    view_res = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repo, "--json", "isDraft,assets,isLatest"],
        capture_output=True,
        text=True,
        timeout=GH_TIMEOUT_SEC,
    )
    if view_res.returncode != 0:
        raise RuntimeError(f"GitHub Release {tag} not found (exit {view_res.returncode}).")

    meta = json.loads(view_res.stdout or "{}")
    if r2_only:
        if meta.get("isDraft") is not False:
            raise RuntimeError(
                f"Release {tag} is still a Draft; refusing --r2-only before GitHub Release is published."
            )
    elif meta.get("isDraft") is not True:
        raise RuntimeError(
            f"Release {tag} is already published (not a Draft); refusing to re-promote and overwrite R2 latest/."
        )
    raw_assets = [a for a in (meta.get("assets") or []) if a.get("name")]
    asset_names = [str(a["name"]) for a in raw_assets]
    if CHECKSUMS_FILENAME not in asset_names:
        raise RuntimeError(
            f"Cannot promote incomplete release; missing {CHECKSUMS_FILENAME} (found: {sorted(asset_names)})."
        )
    _validate_release_assets([n for n in asset_names if n != CHECKSUMS_FILENAME])
    zero_meta = [str(a["name"]) for a in raw_assets if a.get("size") is not None and int(a["size"]) <= 0]
    if zero_meta:
        raise RuntimeError(f"Refusing zero-byte release asset(s): {', '.join(sorted(zero_meta))}.")

    with tempfile.TemporaryDirectory(prefix="photodrive-promote-") as tmp_dir:
        dl_res = subprocess.run(
            ["gh", "release", "download", tag, "--repo", repo, "--dir", tmp_dir],
            check=False,
            timeout=GH_TRANSFER_TIMEOUT_SEC,
        )
        if dl_res.returncode != 0:
            raise RuntimeError(f"gh release download failed with exit code {dl_res.returncode}")
        binary_files = _verify_checksums(Path(tmp_dir), expected_manifest_sha256=expected_sha256)

        if not r2_only:
            # Publish GitHub Release before updating R2 latest/ so failed gh edit never strands R2 ahead of Draft.
            pub_res = subprocess.run(
                ["gh", "release", "edit", tag, "--repo", repo, "--draft=false"],
                check=False,
                timeout=GH_TIMEOUT_SEC,
            )
            if pub_res.returncode != 0:
                raise RuntimeError(f"gh release edit --draft=false failed with exit code {pub_res.returncode}")
        _publish_r2(tag, binary_files, update_latest=(not r2_only or bool(meta.get("isLatest", True))))
    if r2_only:
        print(f"Retried Cloudflare R2 upload for published release {tag}.")
    else:
        print(f"Promoted release {tag} live on GitHub Releases and Cloudflare R2.")


def _collect_files(patterns: Sequence[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for arg in patterns:
        p = Path(arg)
        if p.is_file():
            candidates = [p]
        else:
            norm = arg.replace("\\", "/")
            if norm == "**":
                candidates = [m for m in sorted(Path(".").rglob("*")) if m.is_file()]
            elif norm.endswith("/**"):
                base = Path(norm[:-3])
                candidates = [m for m in sorted(base.rglob("*")) if m.is_file()] if base.is_dir() else []
            else:
                candidates = [Path(m) for m in sorted(glob.glob(arg, recursive=True)) if Path(m).is_file()]
        for cand in candidates:
            resolved = cand.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(cand)
    return files


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage or promote PhotoDrive release assets.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--draft",
        action="store_true",
        help="Stage built files into a GitHub Draft Release without publishing to R2 (default).",
    )
    mode.add_argument(
        "--promote",
        action="store_true",
        help="Promote a verified Draft GitHub Release live and upload assets to Cloudflare R2.",
    )
    mode.add_argument(
        "--r2-only",
        action="store_true",
        help="Retry Cloudflare R2 upload for an already-published (non-Draft) verified release.",
    )
    parser.add_argument(
        "--mac-smoke-test-verified",
        action="store_true",
        help="Confirm the 5-point real-Mac .dmg smoke test checklist passed before promotion.",
    )
    parser.add_argument(
        "--expected-sha256",
        default="",
        help="Optional SHA-256 of SHA256SUMS.txt from the smoke-tested Draft Release.",
    )
    parser.add_argument("files", nargs="*", help="Asset paths or globs for --draft mode.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    tag = (os.environ.get("TAG") or os.environ.get("GITHUB_REF_NAME") or "").strip()
    if not VERSION_TAG_RE.fullmatch(tag):
        if args.promote or args.r2_only:
            raise RuntimeError(f"Invalid release tag {tag!r}: promotion requires strict semver 'vX.Y.Z[-pre]'.")
        print(f"Not a version tag ({tag!r}) — skipping publish.")
        return 0

    if args.promote or args.r2_only:
        verified = args.mac_smoke_test_verified or (
            os.environ.get("MAC_SMOKE_TEST_VERIFIED", "").strip().lower() == "true"
        )
        expected_sha = (args.expected_sha256 or os.environ.get("EXPECTED_SHA256", "")).strip()
        _promote_release(
            tag,
            mac_smoke_test_verified=verified,
            expected_sha256=expected_sha,
            r2_only=args.r2_only,
        )
        return 0

    files = _collect_files(args.files)
    if not files:
        print("No release asset files matched.")
        return 1

    _stage_github_draft_release(tag, files)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

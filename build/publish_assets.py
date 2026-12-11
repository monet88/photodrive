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
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Sequence


def _validate_release_assets(names: Sequence[str]) -> None:
    """Ensure staged release assets include both Windows and macOS deliverables."""
    has_windows = any(n.lower().endswith(".exe") for n in names)
    has_macos = any(n.lower().endswith(".dmg") for n in names)
    missing: list[str] = []
    if not has_windows:
        missing.append("Windows (.exe)")
    if not has_macos:
        missing.append("macOS (.dmg)")
    if missing:
        raise RuntimeError(
            f"Cannot promote incomplete release; missing {', '.join(missing)} asset(s) "
            f"(found: {sorted(names)})."
        )


def _stage_github_draft_release(tag: str, files: list[Path]) -> None:
    _validate_release_assets([p.name for p in files])
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    if not repo or not token:
        print("GITHUB_REPOSITORY or GH_TOKEN missing — skipping GitHub Draft Release staging.")
        return

    view_res = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repo, "--json", "isDraft"],
        capture_output=True,
        text=True,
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

    file_args = [str(p) for p in files]
    last_rc = 1
    for attempt in range(4):
        res = subprocess.run(
            ["gh", "release", "upload", tag, *file_args, "--repo", repo, "--clobber"],
            check=False,
        )
        last_rc = res.returncode
        if last_rc == 0:
            break
        time.sleep(2 * (attempt + 1))
    if last_rc != 0:
        raise RuntimeError(f"gh release upload failed with exit code {last_rc}")
    print(f"Staged {len(files)} asset(s) to Draft GitHub Release {tag} (not published).")


def _publish_r2(tag: str, files: list[Path]) -> None:
    account_id = os.environ.get("R2_ACCOUNT_ID", "").strip()
    bucket = os.environ.get("R2_BUCKET", "").strip()
    access_key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()

    if not all((account_id, bucket, access_key, secret_key)):
        print("Cloudflare R2 secrets not configured — skipping R2 upload.")
        return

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

    for p in files:
        ctype = "application/x-msdownload" if p.suffix.lower() == ".exe" else "application/octet-stream"
        ver_key = f"{tag}/{p.name}"
        lat_key = f"latest/{p.name}"
        s3.upload_file(
            str(p), bucket, ver_key, ExtraArgs={"ContentType": ctype, "CacheControl": "public, max-age=31536000"}
        )
        s3.upload_file(
            str(p), bucket, lat_key, ExtraArgs={"ContentType": ctype, "CacheControl": "public, max-age=300"}
        )
        print(f"Uploaded to R2: {ver_key} & {lat_key}")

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


def _promote_release(tag: str, *, mac_smoke_test_verified: bool) -> None:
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

    view_res = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repo, "--json", "isDraft,assets"],
        capture_output=True,
        text=True,
    )
    if view_res.returncode != 0:
        raise RuntimeError(f"Draft GitHub Release {tag} not found (exit {view_res.returncode}).")

    meta = json.loads(view_res.stdout or "{}")
    if meta.get("isDraft") is not True:
        raise RuntimeError(
            f"Release {tag} is already published (not a Draft); refusing to re-promote and overwrite R2 latest/."
        )
    asset_names = [str(a.get("name") or "") for a in (meta.get("assets") or []) if a.get("name")]
    _validate_release_assets(asset_names)

    with tempfile.TemporaryDirectory(prefix="photodrive-promote-") as tmp_dir:
        dl_res = subprocess.run(
            ["gh", "release", "download", tag, "--repo", repo, "--dir", tmp_dir],
            check=False,
        )
        if dl_res.returncode != 0:
            raise RuntimeError(f"gh release download failed with exit code {dl_res.returncode}")
        files = sorted((p for p in Path(tmp_dir).iterdir() if p.is_file()), key=lambda p: p.name.lower())
        _validate_release_assets([p.name for p in files])
        _publish_r2(tag, files)

    pub_res = subprocess.run(
        ["gh", "release", "edit", tag, "--repo", repo, "--draft=false"],
        check=False,
    )
    if pub_res.returncode != 0:
        raise RuntimeError(f"gh release edit --draft=false failed with exit code {pub_res.returncode}")
    print(f"Promoted release {tag} live on GitHub Releases and Cloudflare R2.")


def _collect_files(patterns: Sequence[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for arg in patterns:
        p = Path(arg)
        candidates = [p] if p.is_file() else [m for m in sorted(Path(".").glob(arg)) if m.is_file()]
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
    parser.add_argument(
        "--mac-smoke-test-verified",
        action="store_true",
        help="Confirm the 5-point real-Mac .dmg smoke test checklist passed before promotion.",
    )
    parser.add_argument("files", nargs="*", help="Asset paths or globs for --draft mode.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    tag = (os.environ.get("TAG") or os.environ.get("GITHUB_REF_NAME") or "").strip()
    if not tag.startswith("v"):
        if args.promote:
            raise RuntimeError(f"Invalid release tag {tag!r}: promotion requires a 'v*' version tag.")
        print(f"Not a version tag ({tag!r}) — skipping publish.")
        return 0

    if args.promote:
        verified = args.mac_smoke_test_verified or (
            os.environ.get("MAC_SMOKE_TEST_VERIFIED", "").strip().lower() == "true"
        )
        _promote_release(tag, mac_smoke_test_verified=verified)
        return 0

    files = _collect_files(args.files)
    if not files:
        print("No release asset files matched.")
        return 1

    _stage_github_draft_release(tag, files)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

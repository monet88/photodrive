"""Incremental per-OS publisher for GitHub Releases and Cloudflare R2."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def _publish_github_release(tag: str, files: list[Path]) -> None:
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    token = os.environ.get("GH_TOKEN", "").strip()
    if not repo or not token:
        print("GITHUB_REPOSITORY or GH_TOKEN missing — skipping GitHub Release upload.")
        return

    view_cmd = ["gh", "release", "view", tag, "--repo", repo]
    if subprocess.run(view_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        notes = (
            f"Bản phát hành chính thức **DriveFlow {tag}** cho Windows (x64) và macOS "
            "(Apple Silicon & Intel). Mỗi nền tảng được tự động xuất bản ngay khi build xong."
        )
        subprocess.run(
            ["gh", "release", "create", tag, "--repo", repo, "--title", f"DriveFlow {tag}", "--notes", notes],
            check=False,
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


def _publish_r2(tag: str, files: list[Path]) -> None:
    account_id = os.environ.get("R2_ACCOUNT_ID", "").strip()
    bucket = os.environ.get("R2_BUCKET", "").strip()
    access_key = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
    secret_key = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()

    if not all((account_id, bucket, access_key, secret_key)):
        print("Cloudflare R2 secrets not configured — skipping R2 upload.")
        return

    import boto3
    from botocore.config import Config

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

    # Rebuild manifest from all assets currently under {tag}/ so concurrent OS jobs aggregate cleanly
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


def main() -> int:
    tag = (os.environ.get("TAG") or os.environ.get("GITHUB_REF_NAME") or "").strip()
    if not tag.startswith("v"):
        print(f"Not a version tag ({tag!r}) — skipping publish.")
        return 0

    files: list[Path] = []
    for arg in sys.argv[1:]:
        p = Path(arg)
        if p.is_file():
            files.append(p)
        else:
            for matched in sorted(Path(".").glob(arg)):
                if matched.is_file():
                    files.append(matched)

    if not files:
        print("No release asset files matched.")
        return 1

    _publish_github_release(tag, files)
    _publish_r2(tag, files)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

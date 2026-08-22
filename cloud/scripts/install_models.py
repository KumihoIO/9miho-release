#!/usr/bin/env python3
"""Download manifest-selected Hugging Face weights with strict verification."""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from validate_manifest import ManifestError, load_manifest


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(8 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def verify_weight(path: Path, spec: dict) -> None:
    actual_size = path.stat().st_size
    if actual_size != spec["size"]:
        raise ManifestError(
            f"{path} has {actual_size} bytes; expected exactly {spec['size']}"
        )
    if path.suffix == ".safetensors":
        with path.open("rb") as stream:
            prefix = stream.read(8)
            if len(prefix) != 8:
                raise ManifestError(f"{path} has no complete safetensors header length")
            header_size = struct.unpack("<Q", prefix)[0]
            if header_size < 2 or header_size > actual_size - 8:
                raise ManifestError(f"{path} has an invalid safetensors header length")
            first = stream.read(1)
            if first != b"{":
                raise ManifestError(f"{path} does not start with safetensors JSON metadata")
    actual_hash = sha256(path)
    if actual_hash != spec["sha256"]:
        raise ManifestError(
            f"{path} SHA-256 is {actual_hash}; expected {spec['sha256']}"
        )


def selected_files(manifest: dict, bundle_ids: list[str], accepted: set[str]) -> list[tuple[str, dict]]:
    unknown = set(bundle_ids) - set(manifest["bundles"])
    if unknown:
        raise ManifestError(f"unknown bundle(s): {', '.join(sorted(unknown))}")
    ordered: list[str] = []
    for bundle_id in bundle_ids:
        bundle = manifest["bundles"][bundle_id]
        if bundle.get("gated") and bundle_id not in accepted:
            urls = "\n  ".join(bundle["license_urls"])
            raise ManifestError(
                f"bundle {bundle_id!r} is gated. Review and accept:\n  {urls}\n"
                f"Then repeat with --accept-license {bundle_id}."
            )
        for file_id in bundle["files"]:
            if file_id not in ordered:
                ordered.append(file_id)
    return [(file_id, manifest["files"][file_id]) for file_id in ordered]


def download_weight(spec: dict, destination: Path, *, dry_run: bool) -> None:
    if destination.exists():
        verify_weight(destination, spec)
        print(f"verified existing {destination}")
        return
    source = spec["source"]
    command = [
        "hf",
        "download",
        source["repository"],
        source["path"],
        "--revision",
        source["revision"],
    ]
    if dry_run:
        print(f"would download {source['repository']}@{source['revision']}:{source['path']}")
        print(f"would verify and publish {destination}")
        return

    destination.parent.mkdir(parents=True, exist_ok=True)
    staging_root = destination.parent / ".9miho-downloads"
    staging_root.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="model-", dir=staging_root) as temp_name:
        temp_dir = Path(temp_name)
        subprocess.run(command + ["--local-dir", str(temp_dir)], check=True)
        downloaded = temp_dir.joinpath(*Path(source["path"]).parts)
        if not downloaded.is_file():
            raise ManifestError(f"hf completed but did not create {downloaded}")
        verify_weight(downloaded, spec)
        publish = destination.with_name(f".{destination.name}.tmp-{os.getpid()}")
        if publish.exists():
            publish.unlink()
        shutil.copyfile(downloaded, publish)
        verify_weight(publish, spec)
        os.replace(publish, destination)
        print(f"installed {destination}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--models-root", required=True, type=Path)
    parser.add_argument("--bundle", action="append", required=True)
    parser.add_argument("--accept-license", action="append", default=[])
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    manifest = load_manifest(args.manifest)
    files = selected_files(manifest, args.bundle, set(args.accept_license))
    for _file_id, spec in files:
        destination = args.models_root / spec["family"] / spec["filename"]
        download_weight(spec, destination, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ManifestError, OSError, subprocess.CalledProcessError) as exc:
        print(f"model installation failed: {exc}", file=sys.stderr)
        raise SystemExit(2)

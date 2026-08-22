#!/usr/bin/env python3
"""Validate the public 9miho cloud model manifest without network access."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

SCHEMA = "io.kumiho.9miho.cloud-models/v1"
HEX40 = re.compile(r"[0-9a-f]{40}\Z")
HEX64 = re.compile(r"[0-9a-f]{64}\Z")
LOADER_CATEGORIES = {"checkpoints", "diffusion_models", "loras", "text_encoders", "vae"}


class ManifestError(ValueError):
    pass


def _object(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ManifestError(f"{path} must be an object")
    return value


def _nonempty(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{path} must be a non-empty string")
    return value


def validate_manifest(raw: Any) -> dict[str, Any]:
    manifest = _object(raw, "manifest")
    if manifest.get("schema") != SCHEMA:
        raise ManifestError(f"schema must equal {SCHEMA!r}")

    runtime = _object(manifest.get("runtime"), "runtime")
    comfy = _object(runtime.get("comfyui"), "runtime.comfyui")
    _nonempty(comfy.get("repository"), "runtime.comfyui.repository")
    if not HEX40.fullmatch(_nonempty(comfy.get("revision"), "runtime.comfyui.revision")):
        raise ManifestError("runtime.comfyui.revision must be a lowercase 40-character commit")

    files = _object(manifest.get("files"), "files")
    bundles = _object(manifest.get("bundles"), "bundles")
    if not files or not bundles:
        raise ManifestError("files and bundles must not be empty")

    destinations: set[tuple[str, str]] = set()
    for file_id, value in files.items():
        item = _object(value, f"files.{file_id}")
        filename = _nonempty(item.get("filename"), f"files.{file_id}.filename")
        if PurePosixPath(filename).name != filename or filename in {".", ".."}:
            raise ManifestError(f"files.{file_id}.filename must be a basename")
        family = _nonempty(item.get("family"), f"files.{file_id}.family")
        if "/" in family or "\\" in family or family in {".", ".."}:
            raise ManifestError(f"files.{file_id}.family must be one directory name")
        category = _nonempty(item.get("loader_category"), f"files.{file_id}.loader_category")
        if category not in LOADER_CATEGORIES:
            raise ManifestError(f"files.{file_id}.loader_category is unsupported: {category}")
        destination = (family, filename)
        if destination in destinations:
            raise ManifestError(f"duplicate destination {family}/{filename}")
        destinations.add(destination)

        source = _object(item.get("source"), f"files.{file_id}.source")
        if source.get("kind") != "huggingface":
            raise ManifestError(f"files.{file_id}.source.kind must be 'huggingface'")
        _nonempty(source.get("repository"), f"files.{file_id}.source.repository")
        revision = _nonempty(source.get("revision"), f"files.{file_id}.source.revision")
        if not HEX40.fullmatch(revision):
            raise ManifestError(f"files.{file_id}.source.revision must be a lowercase 40-character commit")
        remote_path = PurePosixPath(_nonempty(source.get("path"), f"files.{file_id}.source.path"))
        if remote_path.is_absolute() or ".." in remote_path.parts:
            raise ManifestError(f"files.{file_id}.source.path must be a safe repository-relative path")
        size = item.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
            raise ManifestError(f"files.{file_id}.size must be a positive integer")
        if not HEX64.fullmatch(_nonempty(item.get("sha256"), f"files.{file_id}.sha256")):
            raise ManifestError(f"files.{file_id}.sha256 must be a lowercase SHA-256")

    referenced: set[str] = set()
    for bundle_id, value in bundles.items():
        bundle = _object(value, f"bundles.{bundle_id}")
        bundle_files = bundle.get("files")
        if not isinstance(bundle_files, list) or not bundle_files:
            raise ManifestError(f"bundles.{bundle_id}.files must be a non-empty list")
        if len(bundle_files) != len(set(bundle_files)):
            raise ManifestError(f"bundles.{bundle_id}.files contains duplicates")
        missing = set(bundle_files) - set(files)
        if missing:
            raise ManifestError(f"bundles.{bundle_id} references unknown files: {', '.join(sorted(missing))}")
        referenced.update(bundle_files)
        expected_size = sum(files[file_id]["size"] for file_id in bundle_files)
        if bundle.get("estimated_download_bytes") != expected_size:
            raise ManifestError(
                f"bundles.{bundle_id}.estimated_download_bytes must equal {expected_size}"
            )
        if bundle.get("gated"):
            urls = bundle.get("license_urls")
            if not isinstance(urls, list) or not urls or not all(
                isinstance(url, str) and url.startswith("https://") for url in urls
            ):
                raise ManifestError(f"bundles.{bundle_id}.license_urls must list HTTPS URLs")

    orphaned = set(files) - referenced
    if orphaned:
        raise ManifestError(f"files are not referenced by a bundle: {', '.join(sorted(orphaned))}")
    return manifest


def load_manifest(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"cannot read {path}: {exc}") from exc
    return validate_manifest(raw)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    manifest = load_manifest(args.manifest)
    print(
        f"validated {args.manifest}: {len(manifest['bundles'])} bundle(s), "
        f"{len(manifest['files'])} file(s)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

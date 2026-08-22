#!/usr/bin/env python3
"""Validate the immutable inputs for the official 9miho Runpod image."""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import re
from pathlib import Path
from typing import Any


SCHEMA = "io.kumiho.9miho.runpod-image-build/v1"
IMAGE_REPOSITORY = "ghcr.io/kumihoio/9miho-runpod"
RELEASE_ROOT = "https://github.com/KumihoIO/9miho-release/releases/download"
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
VERSION_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)-r([1-9][0-9]*)$"
)
RELEASE_RE = re.compile(
    r"^9miho-v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)
BASE_RE = re.compile(
    r"^docker\.io/runpod/pytorch:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$"
)


class ImageBuildError(ValueError):
    """The image lock is incomplete, mutable, or internally inconsistent."""


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ImageBuildError(f"{label} must be an object")
    return value


def _exact_keys(value: dict[str, Any], expected: set[str], label: str) -> None:
    actual = set(value)
    if actual != expected:
        raise ImageBuildError(
            f"{label} keys must be exactly {sorted(expected)}; got {sorted(actual)}"
        )


def _string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or "\n" in value or "\r" in value:
        raise ImageBuildError(f"{label} must be one non-empty line")
    return value


def validate(raw: Any) -> dict[str, Any]:
    root = _object(raw, "document")
    _exact_keys(root, {"schema", "image", "base", "runtime"}, "document")
    if root.get("schema") != SCHEMA:
        raise ImageBuildError(f"schema must be {SCHEMA!r}")

    image = _object(root.get("image"), "image")
    _exact_keys(image, {"repository", "version", "platform"}, "image")
    repository = _string(image.get("repository"), "image.repository")
    version = _string(image.get("version"), "image.version")
    platform = _string(image.get("platform"), "image.platform")
    version_match = VERSION_RE.fullmatch(version)
    if repository != IMAGE_REPOSITORY:
        raise ImageBuildError(f"image.repository must be {IMAGE_REPOSITORY!r}")
    if version_match is None:
        raise ImageBuildError("image.version must look like 0.14.4-r1")
    if platform != "linux/amd64":
        raise ImageBuildError("image.platform must be 'linux/amd64'")

    base = _object(root.get("base"), "base")
    _exact_keys(base, {"reference", "linux_amd64_manifest", "source"}, "base")
    reference = _string(base.get("reference"), "base.reference")
    manifest = _string(base.get("linux_amd64_manifest"), "base.linux_amd64_manifest")
    source = _string(base.get("source"), "base.source")
    if BASE_RE.fullmatch(reference) is None:
        raise ImageBuildError(
            "base.reference must be a tagged docker.io/runpod/pytorch image pinned by sha256"
        )
    if DIGEST_RE.fullmatch(manifest) is None:
        raise ImageBuildError("base.linux_amd64_manifest must be a sha256 digest")
    if source != "https://github.com/runpod/containers":
        raise ImageBuildError("base.source must identify Runpod's official container source")

    runtime = _object(root.get("runtime"), "runtime")
    _exact_keys(
        runtime,
        {
            "release_tag",
            "asset",
            "url",
            "sha256",
            "signature_url",
            "minisign_public_key",
        },
        "runtime",
    )
    release_tag = _string(runtime.get("release_tag"), "runtime.release_tag")
    asset = _string(runtime.get("asset"), "runtime.asset")
    url = _string(runtime.get("url"), "runtime.url")
    sha256 = _string(runtime.get("sha256"), "runtime.sha256")
    signature_url = _string(runtime.get("signature_url"), "runtime.signature_url")
    public_key = _string(
        runtime.get("minisign_public_key"), "runtime.minisign_public_key"
    )
    release_match = RELEASE_RE.fullmatch(release_tag)
    if release_match is None:
        raise ImageBuildError("runtime.release_tag must look like 9miho-v0.14.4")
    if release_match.groups() != version_match.groups()[:3]:
        raise ImageBuildError("image.version must match the 9miho runtime release version")
    if asset != "9miho-linux-x64.zip":
        raise ImageBuildError("runtime.asset must be the signed Linux x64 runtime archive")
    expected_url = f"{RELEASE_ROOT}/{release_tag}/{asset}"
    if url != expected_url:
        raise ImageBuildError("runtime.url must be the immutable asset URL for release_tag")
    if signature_url != f"{expected_url}.sig":
        raise ImageBuildError("runtime.signature_url must be the matching .sig release asset")
    if SHA256_RE.fullmatch(sha256) is None:
        raise ImageBuildError("runtime.sha256 must be 64 lowercase hexadecimal characters")
    try:
        decoded_public_key = base64.b64decode(public_key, validate=True)
    except binascii.Error as exc:
        raise ImageBuildError(
            "runtime.minisign_public_key must be a Minisign public key"
        ) from exc
    if len(decoded_public_key) != 42 or decoded_public_key[:2] != b"Ed":
        raise ImageBuildError("runtime.minisign_public_key must be a Minisign public key")

    return root


def load(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ImageBuildError(f"could not read {path}: {exc}") from exc
    return validate(raw)


def verify_base_index(manifest: dict[str, Any], raw_index: Any) -> None:
    index = _object(raw_index, "base OCI index")
    entries = index.get("manifests")
    if not isinstance(entries, list):
        raise ImageBuildError("base OCI index must contain a manifests array")
    expected_digest = manifest["base"]["linux_amd64_manifest"]
    matching = []
    for value in entries:
        if not isinstance(value, dict) or value.get("digest") != expected_digest:
            continue
        platform = value.get("platform")
        if isinstance(platform, dict) and platform.get("os") == "linux" and platform.get(
            "architecture"
        ) == "amd64":
            matching.append(value)
    if len(matching) != 1:
        raise ImageBuildError(
            "base OCI index must contain the pinned linux/amd64 manifest exactly once"
        )


def _append_github_outputs(path: Path, manifest: dict[str, Any]) -> None:
    image = manifest["image"]
    base = manifest["base"]
    runtime = manifest["runtime"]
    values = {
        "image_repository": image["repository"],
        "image_version": image["version"],
        "image_platform": image["platform"],
        "base_image": base["reference"],
        "base_linux_amd64_manifest": base["linux_amd64_manifest"],
        "runtime_release_tag": runtime["release_tag"],
        "runtime_url": runtime["url"],
        "runtime_sha256": runtime["sha256"],
        "runtime_signature_url": runtime["signature_url"],
        "runtime_minisign_public_key": runtime["minisign_public_key"],
    }
    with path.open("a", encoding="utf-8", newline="\n") as output:
        for key, value in values.items():
            output.write(f"{key}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--base-index-json", type=Path)
    args = parser.parse_args()
    manifest = load(args.manifest)
    if args.base_index_json is not None:
        try:
            raw_index = json.loads(args.base_index_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ImageBuildError(
                f"could not read {args.base_index_json}: {exc}"
            ) from exc
        verify_base_index(manifest, raw_index)
    if args.github_output is not None:
        _append_github_outputs(args.github_output, manifest)
    print(
        f"validated {args.manifest}: "
        f"{manifest['image']['repository']}:{manifest['image']['version']} "
        f"from {manifest['runtime']['release_tag']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

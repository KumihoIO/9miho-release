#!/usr/bin/env python3
"""Fail closed unless the pinned ComfyUI HDR runtime is actually usable."""

from __future__ import annotations

import argparse
import importlib.metadata
import json
from urllib.request import urlopen


REQUIRED_NODES = frozenset(
    {
        "CheckpointLoaderSimple",
        "GetVideoComponents",
        "LTXAddVideoICLoRAGuide",
        "LTXAVTextEncoderLoader",
        "LTXICLoRALoaderModelOnly",
        "LTXVConditioning",
        "LTXVCropGuides",
        "LTXVHDRDecodePostprocess",
        "MihoPrepareHDRVideo",
        "MihoSaveHDR",
        "MihoTrimHDRVideo",
        "MihoValidateHDRVideo",
        "SaveVideo",
        "VAEDecodeTiled",
    }
)


def verify_object_info(payload: object) -> None:
    if not isinstance(payload, dict):
        raise RuntimeError("ComfyUI /object_info did not return an object")
    missing = sorted(REQUIRED_NODES - payload.keys())
    if missing:
        raise RuntimeError(f"ComfyUI is missing required HDR nodes: {missing}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default="http://127.0.0.1:8188")
    parser.add_argument("--kornia-version", required=True)
    args = parser.parse_args()

    with urlopen(f"{args.endpoint.rstrip('/')}/object_info", timeout=30) as response:
        verify_object_info(json.load(response))

    import av
    import OpenImageIO  # noqa: F401
    import torch
    from kornia.geometry.transform import pyramid

    if importlib.metadata.version("kornia") != args.kornia_version:
        raise RuntimeError("installed Kornia version does not match the manifest")
    if not callable(pyramid.pad):
        raise RuntimeError("Kornia pyramid.pad compatibility export is missing")
    av.CodecContext.create("libx265", "w")
    if not torch.cuda.is_available():
        raise RuntimeError("PyTorch cannot access the GPU")
    print(
        f"Verified {len(REQUIRED_NODES)} ComfyUI HDR nodes, libx265, "
        "OpenImageIO, Kornia, and CUDA"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

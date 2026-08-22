"""HDR source preparation and standards-declared delivery for ComfyUI.

The LTX HDR IC-LoRA decodes to scene-linear RGB in Rec.709/sRGB primaries.
That tensor is an interchange image, not a display-ready HDR video. This
module performs the missing delivery transform:

    linear Rec.709 -> linear Rec.2020 -> HLG OETF -> BT.2020 NCL YUV420P10

and writes HEVC Main10 with explicit BT.2020/HLG/limited-range descriptors.
The transfer and packing follow Lightricks' open-source LTX HLG pipeline; the
node is kept here so the exact code that 9miho deploys is pinned with 9miho.
"""

from __future__ import annotations

import math
import os
import re
import tempfile
from fractions import Fraction
from pathlib import Path, PurePosixPath
from typing import Any

import av
import numpy as np
import OpenImageIO as oiio
import torch
import torch.nn.functional as torch_f

import folder_paths
import comfy.model_management

from .archive_utils import (
    sweep_stale_frame_directories,
    sweep_stale_history_files,
    write_deterministic_stored_zip,
)
from .source_limits import MAX_SOURCE_FRAMES, preflight_video_source


# This module is imported while ComfyUI discovers custom nodes. EXR staging
# lives in ComfyUI's output tree (not localsvc's data directory), so this is
# the startup boundary that owns and can reach frames stranded by a kill.
sweep_stale_frame_directories(Path(folder_paths.get_output_directory()))
sweep_stale_history_files(Path(folder_paths.get_output_directory()))


_FRAME_GRID = 8
_CANVAS_MULTIPLE = 32
_AAC_SAMPLE_RATE = 48_000
_HLG_A, _HLG_B, _HLG_C = 0.17883277, 0.28466892, 0.55991073
_REC709_TO_2020 = torch.tensor(
    [
        [0.62740389, 0.32928304, 0.04331307],
        [0.06909729, 0.91954040, 0.01136232],
        [0.01639144, 0.08801331, 0.89559525],
    ],
    dtype=torch.float32,
)
_BT2020_YUV = torch.tensor(
    [
        [0.2627, 0.6780, 0.0593],
        [-0.2627 / 1.8814, -0.6780 / 1.8814, 0.5],
        [0.5, -0.6780 / 1.4746, -0.0593 / 1.4746],
    ],
    dtype=torch.float32,
)
_REC709_CHROMATICITIES = (
    0.64,
    0.33,
    0.30,
    0.60,
    0.15,
    0.06,
    0.3127,
    0.3290,
)
_SAFE_PREFIX = re.compile(r"^[A-Za-z0-9._/-]+$")


def _check_interrupted() -> None:
    """Make CPU delivery loops cooperate with ComfyUI's /interrupt flag."""

    comfy.model_management.throw_exception_if_processing_interrupted()


def _aligned_frame_count(count: int, cap: int) -> int:
    count = int(count)
    cap = int(cap)
    if count > cap:
        raise ValueError(
            f"HDR remaster supports at most {cap} source frames; "
            f"the uploaded video decoded to {count}. Trim or segment it first."
        )
    if count < _FRAME_GRID + 1:
        raise ValueError(
            "HDR remaster needs at least 9 source frames; "
            f"the uploaded video decoded to {count}"
        )
    # LTX needs 8n+1 frames. Pad the guide to the next legal length and trim
    # the decoded result back to ``count`` later, so a normal 120-frame clip
    # is not silently shortened to 113 frames.
    return 1 + math.ceil((count - 1) / _FRAME_GRID) * _FRAME_GRID


def _target_canvas(height: int, width: int, max_short_edge: int) -> tuple[int, int]:
    if height < 1 or width < 1:
        raise ValueError(f"invalid source canvas {width}x{height}")
    short = min(height, width)
    scale = min(1.0, float(max_short_edge) / short)
    # Both axes must land on LTX's latent grid. Nearest-grid rounding avoids
    # an avoidable aspect-ratio change; scale <= 1 means this never performs
    # a material upscale (at most half a grid cell to meet the model contract).
    out_h = max(_CANVAS_MULTIPLE, round(height * scale / _CANVAS_MULTIPLE) * _CANVAS_MULTIPLE)
    out_w = max(_CANVAS_MULTIPLE, round(width * scale / _CANVAS_MULTIPLE) * _CANVAS_MULTIPLE)
    return out_h, out_w


class MihoValidateHDRVideo:
    """Bound source length before Comfy materializes every frame as a tensor."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO",),
                "max_frames": (
                    "INT",
                    {
                        "default": MAX_SOURCE_FRAMES,
                        "min": 9,
                        "max": MAX_SOURCE_FRAMES,
                        "step": 8,
                    },
                ),
            }
        }

    RETURN_TYPES = ("VIDEO",)
    RETURN_NAMES = ("video",)
    FUNCTION = "validate"
    CATEGORY = "9miho/HDR"

    def validate(self, video: Any, max_frames: int):
        preflight_video_source(video, max_frames, open_container=av.open)
        return (video,)


class MihoPrepareHDRVideo:
    """Cap, align and resize decoded source frames for LTX HDR IC-LoRA."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE",),
                "max_short_edge": (
                    "INT",
                    {"default": 704, "min": 64, "max": 2160, "step": 32},
                ),
                "max_frames": (
                    "INT",
                    {
                        "default": MAX_SOURCE_FRAMES,
                        "min": 9,
                        "max": MAX_SOURCE_FRAMES,
                        "step": 8,
                    },
                ),
            }
        }

    RETURN_TYPES = ("IMAGE", "INT", "INT", "INT", "INT")
    RETURN_NAMES = ("images", "width", "height", "length", "source_length")
    FUNCTION = "prepare"
    CATEGORY = "9miho/HDR"

    def prepare(self, images: torch.Tensor, max_short_edge: int, max_frames: int):
        if images.ndim != 4 or images.shape[-1] < 3:
            raise ValueError(f"expected IMAGE [F,H,W,C], got {tuple(images.shape)}")
        source_length = int(images.shape[0])
        length = _aligned_frame_count(source_length, max_frames)
        frames = images[:, :, :, :3]
        if length > source_length:
            frames = torch.cat(
                (frames, frames[-1:].expand(length - source_length, -1, -1, -1)),
                dim=0,
            )
        height, width = int(frames.shape[1]), int(frames.shape[2])
        out_h, out_w = _target_canvas(height, width, max_short_edge)
        if (out_h, out_w) != (height, width):
            frames = torch_f.interpolate(
                frames.movedim(-1, 1),
                size=(out_h, out_w),
                mode="bicubic",
                align_corners=False,
                antialias=True,
            ).movedim(1, -1).clamp_(0.0, 1.0)
        return (frames.contiguous(), out_w, out_h, length, source_length)


class MihoTrimHDRVideo:
    """Remove temporary 8n+1 padding after HDR decode."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "images": ("IMAGE",),
                "length": (
                    "INT",
                    {"default": 9, "min": 1, "max": MAX_SOURCE_FRAMES},
                ),
            }
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("images",)
    FUNCTION = "trim"
    CATEGORY = "9miho/HDR"

    def trim(self, images: torch.Tensor, length: int):
        length = int(length)
        if images.ndim != 4 or images.shape[-1] < 3:
            raise ValueError(f"expected IMAGE [F,H,W,C], got {tuple(images.shape)}")
        if length < 1 or length > images.shape[0]:
            raise ValueError(
                f"cannot trim {images.shape[0]} decoded frames to {length}"
            )
        return (images[:length].contiguous(),)


def _hlg_inverse_oetf(value: float) -> float:
    if value <= 0.5:
        return value * value / 3.0
    return (math.exp((value - _HLG_C) / _HLG_A) + _HLG_B) / 12.0


def _linear_rec709_to_hlg(frames_fhwc: torch.Tensor) -> torch.Tensor:
    matrix = _REC709_TO_2020.to(device=frames_fhwc.device, dtype=torch.float32)
    linear = torch.nan_to_num(
        frames_fhwc.float().matmul(matrix.T).clamp(min=0.0),
        nan=0.0,
        posinf=1.0e4,
        neginf=0.0,
    )
    white = _hlg_inverse_oetf(0.75)
    rolloff = white / (1.0 - white)
    mapped = torch.where(
        linear <= 1.0,
        linear * white,
        1.0 - (1.0 - white) * torch.exp(-rolloff * (linear - 1.0)),
    )
    signal = torch.where(
        mapped <= 1.0 / 12.0,
        torch.sqrt((3.0 * mapped).clamp(min=0.0)),
        _HLG_A * torch.log((12.0 * mapped - _HLG_B).clamp(min=1.0e-12))
        + _HLG_C,
    )
    return signal.clamp(0.0, 1.0)


def _hlg_to_yuv420p10(signal_fhwc: torch.Tensor) -> tuple[torch.Tensor, ...]:
    matrix = _BT2020_YUV.to(device=signal_fhwc.device, dtype=torch.float32)
    yuv = signal_fhwc.float().matmul(matrix.T).movedim(-1, 1)
    y = yuv[:, 0]
    uv = torch_f.avg_pool2d(yuv[:, 1:3], kernel_size=2, stride=2)
    # ITU limited-range code values: 64..940 luma and 64..960 chroma at 10b.
    y = (y * 876.0 + 64.0).round().clamp(0, 1023).to(torch.uint16)
    uv = (uv * 896.0 + 512.0).round().clamp(0, 1023).to(torch.uint16)
    return y, uv[:, 0], uv[:, 1]


def _copy_plane(plane: Any, values: np.ndarray) -> None:
    target = np.frombuffer(plane, dtype=np.uint16).reshape(
        plane.height, plane.line_size // 2
    )
    target[:, : values.shape[1]] = values


def _audio_samples(audio: dict[str, Any] | None, seconds: float):
    if not audio:
        return None
    waveform = audio.get("waveform")
    sample_rate = int(audio.get("sample_rate") or 0)
    if not isinstance(waveform, torch.Tensor) or sample_rate <= 0:
        return None
    samples = waveform.detach()
    if samples.ndim == 3:
        samples = samples[0]
    if samples.ndim == 1:
        samples = samples.unsqueeze(0)
    if samples.ndim != 2 or samples.numel() == 0:
        return None
    if samples.shape[0] != 2 and samples.shape[1] == 2:
        samples = samples.T
    if samples.shape[0] == 1:
        samples = samples.repeat(2, 1)
    elif samples.shape[0] > 2:
        samples = samples[:2]
    if samples.shape[0] != 2:
        return None
    limit = min(samples.shape[1], max(1, round(seconds * sample_rate)))
    return samples[:, :limit].contiguous(), sample_rate


def _write_audio(
    container: Any,
    stream: Any,
    samples: torch.Tensor,
    source_rate: int,
    target_rate: int,
) -> None:
    packed = samples.T
    if packed.dtype != torch.int16:
        packed = packed.clamp(-1.0, 1.0).mul(32767.0).to(torch.int16)
    frame = av.AudioFrame.from_ndarray(
        packed.reshape(1, -1).cpu().numpy(), format="s16", layout="stereo"
    )
    frame.sample_rate = source_rate
    frame.time_base = Fraction(1, source_rate)
    resampler = av.audio.resampler.AudioResampler(
        format=stream.codec_context.format or "fltp",
        layout=stream.codec_context.layout or "stereo",
        rate=target_rate,
    )
    next_pts = 0
    for batch in (resampler.resample(frame), resampler.resample(None)):
        for converted in batch:
            if converted.pts is None:
                converted.pts = next_pts
            next_pts += converted.samples
            converted.sample_rate = target_rate
            converted.time_base = Fraction(1, target_rate)
            for packet in stream.encode(converted):
                container.mux(packet)
    for packet in stream.encode():
        container.mux(packet)


def _encode_hlg_master(
    frames: torch.Tensor,
    path: Path,
    fps: float,
    audio: dict[str, Any] | None,
    crf: int,
) -> None:
    height, width = int(frames.shape[1]), int(frames.shape[2])
    container = av.open(str(path), mode="w", options={"movflags": "+faststart"})
    try:
        stream = container.add_stream(
            "libx265", rate=Fraction(float(fps)).limit_denominator(1000)
        )
        stream.width = width
        stream.height = height
        stream.pix_fmt = "yuv420p10le"
        stream.codec_tag = "hvc1"
        threads = max(1, min(os.cpu_count() or 8, 16))
        stream.options = {
            "crf": str(int(crf)),
            "preset": "medium",
            "x265-params": (
                "colorprim=bt2020:transfer=arib-std-b67:"
                "colormatrix=bt2020nc:range=limited:chromaloc=1:"
                "repeat-headers=1:"
                f"info=0:pools={threads}:frame-threads=4"
            ),
        }
        context = stream.codec_context
        context.thread_count = threads
        context.thread_type = "FRAME"
        context.color_primaries = 9  # AVCOL_PRI_BT2020
        context.color_trc = 18  # AVCOL_TRC_ARIB_STD_B67
        context.colorspace = 9  # AVCOL_SPC_BT2020_NCL
        context.color_range = 1  # AVCOL_RANGE_MPEG

        audio_pair = _audio_samples(audio, len(frames) / float(fps))
        audio_stream = None
        if audio_pair is not None:
            audio_stream = container.add_stream("aac", rate=_AAC_SAMPLE_RATE)
            audio_stream.codec_context.sample_rate = _AAC_SAMPLE_RATE
            audio_stream.codec_context.layout = "stereo"
            audio_stream.codec_context.time_base = Fraction(1, _AAC_SAMPLE_RATE)

        for frame_tensor in frames:
            _check_interrupted()
            signal = _linear_rec709_to_hlg(frame_tensor.unsqueeze(0))
            y, u, v = _hlg_to_yuv420p10(signal)
            frame = av.VideoFrame(width, height, "yuv420p10le")
            for plane, values in zip(
                frame.planes,
                (y[0].cpu().numpy(), u[0].cpu().numpy(), v[0].cpu().numpy()),
                strict=True,
            ):
                _copy_plane(plane, values)
            frame.colorspace = 9
            frame.color_range = 1
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)

        if audio_stream is not None and audio_pair is not None:
            samples, source_rate = audio_pair
            _write_audio(
                container,
                audio_stream,
                samples,
                source_rate,
                _AAC_SAMPLE_RATE,
            )
    finally:
        container.close()


def _write_exr(frame: torch.Tensor, path: Path) -> None:
    pixels = np.ascontiguousarray(frame.detach().float().cpu().numpy())
    height, width = pixels.shape[:2]
    spec = oiio.ImageSpec(width, height, 3, oiio.HALF)
    spec.channelnames = ("R", "G", "B")
    spec.attribute("compression", "zip")
    spec.attribute("chromaticities", "float[8]", _REC709_CHROMATICITIES)
    # The samples are scene-linear. Calling this merely "sRGB" tells an
    # OCIO/OIIO reader to apply the nonlinear sRGB inverse transfer again.
    # Chromaticities carry the Rec.709 primaries; these tags carry transfer.
    spec.attribute("oiio:ColorSpace", "Linear")
    spec.attribute("colorSpace", "Linear")
    spec.attribute("miho:primaries", "Rec.709")
    spec.attribute("miho:transfer", "linear")
    output = oiio.ImageOutput.create(str(path))
    if output is None:
        raise RuntimeError("OpenImageIO could not create an OpenEXR writer")
    try:
        if not output.open(str(path), spec):
            raise RuntimeError(f"could not open EXR output: {output.geterror()}")
        if not output.write_image(pixels):
            raise RuntimeError(f"could not write EXR output: {output.geterror()}")
    finally:
        output.close()


def _write_exr_archive(frames: torch.Tensor, path: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="miho-hdr-exr-", dir=path.parent) as tmp:
        frame_dir = Path(tmp)
        for index, frame in enumerate(frames):
            _check_interrupted()
            _write_exr(frame, frame_dir / f"frame_{index:05d}.exr")
        _check_interrupted()
        write_deterministic_stored_zip(frame_dir.glob("frame_*.exr"), path)


def _output_paths(filename_prefix: str) -> tuple[Path, str, str]:
    normalized = filename_prefix.replace("\\", "/")
    relative = PurePosixPath(normalized)
    if (
        not normalized
        or not _SAFE_PREFIX.fullmatch(normalized)
        or relative.is_absolute()
        or ".." in relative.parts
    ):
        raise ValueError(f"unsafe filename_prefix {filename_prefix!r}")
    root = Path(folder_paths.get_output_directory()).resolve()
    subfolder = "" if str(relative.parent) == "." else str(relative.parent)
    folder = (root / subfolder).resolve()
    if folder != root and root not in folder.parents:
        raise ValueError("filename_prefix escapes ComfyUI output directory")
    folder.mkdir(parents=True, exist_ok=True)
    return folder, subfolder, relative.name


def _history_file(filename: str, subfolder: str) -> dict[str, str]:
    return {"filename": filename, "subfolder": subfolder, "type": "output"}


class MihoSaveHDR:
    """Write a real HLG master and optionally a tagged linear EXR archive."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "hdr_linear": ("IMAGE",),
                "fps": ("FLOAT", {"default": 24.0, "min": 1.0, "max": 120.0}),
                "filename_prefix": ("STRING", {"default": "miho-hdr/output"}),
                "save_exr": ("BOOLEAN", {"default": False}),
                "crf": ("INT", {"default": 12, "min": 0, "max": 51}),
            },
            "optional": {"audio": ("AUDIO",)},
        }

    RETURN_TYPES = ()
    FUNCTION = "save"
    OUTPUT_NODE = True
    CATEGORY = "9miho/HDR"

    def save(
        self,
        hdr_linear: torch.Tensor,
        fps: float,
        filename_prefix: str,
        save_exr: bool,
        crf: int,
        audio: dict[str, Any] | None = None,
    ):
        if hdr_linear.ndim != 4 or hdr_linear.shape[-1] != 3:
            raise ValueError(
                f"expected linear HDR IMAGE [F,H,W,3], got {tuple(hdr_linear.shape)}"
            )
        if hdr_linear.shape[1] % 2 or hdr_linear.shape[2] % 2:
            raise ValueError("HLG 4:2:0 output requires even width and height")
        folder, subfolder, stem = _output_paths(filename_prefix)
        master_name = f"{stem}.mp4"
        master_path = folder / master_name
        archive_name = f"{stem}.hdr_exr.zip"
        archive_path = folder / archive_name
        try:
            _encode_hlg_master(hdr_linear, master_path, fps, audio, crf)
            if save_exr:
                _write_exr_archive(hdr_linear, archive_path)
        except Exception:
            master_path.unlink(missing_ok=True)
            archive_path.unlink(missing_ok=True)
            archive_path.with_suffix(archive_path.suffix + ".part").unlink(
                missing_ok=True
            )
            raise

        ui: dict[str, list[dict[str, str]]] = {
            "video": [_history_file(master_name, subfolder)]
        }
        if save_exr:
            ui["files"] = [_history_file(archive_name, subfolder)]
        return {"ui": ui}

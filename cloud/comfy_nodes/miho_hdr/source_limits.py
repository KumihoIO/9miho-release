"""Dependency-free source preflight for the HDR ComfyUI custom node."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any


MAX_SOURCE_FRAMES = 161
MAX_SOURCE_FRAME_PIXELS = 1920 * 1080
RGB_FLOAT32_BYTES_PER_PIXEL = 3 * 4
MAX_DECODE_TENSOR_BYTES = (
    MAX_SOURCE_FRAMES * MAX_SOURCE_FRAME_PIXELS * RGB_FLOAT32_BYTES_PER_PIXEL
)
MAX_DECODED_AUDIO_BYTES = 256 * 1024**2
MAX_SOURCE_TIMELINE_SECONDS = 30.0
MAX_SOURCE_AUDIO_CHANNELS = 8
FLOAT32_BYTES_PER_SAMPLE = 4


def validate_source_canvas(width: int, height: int) -> tuple[int, int]:
    """Reject a source frame that would exceed the supported decode envelope."""

    width, height = int(width), int(height)
    if width < 1 or height < 1:
        raise ValueError(f"HDR remaster source has invalid canvas {width}x{height}")
    pixels = width * height
    if pixels > MAX_SOURCE_FRAME_PIXELS:
        raise ValueError(
            f"HDR remaster source is {width}x{height} "
            f"({pixels:,} pixels/frame); the preflight cap before "
            f"GetVideoComponents is {MAX_SOURCE_FRAME_PIXELS:,} pixels/frame "
            "(1920x1080-equivalent). Downscale the source to 1080p or less first."
        )
    return width, height


def _frame_interval(
    frame: Any,
    *,
    kind: str,
    index: int,
    minimum_duration: float = 0.0,
) -> tuple[float, float]:
    """Return one decoded frame's finite timestamp interval in seconds."""

    pts = getattr(frame, "pts", None)
    time_base = getattr(frame, "time_base", None)
    if pts is None or time_base is None:
        raise ValueError(
            f"HDR remaster decoded {kind} frame {index} without PTS/time_base; "
            "remux the source with valid timestamps and retry"
        )
    try:
        scale = float(time_base)
        start = float(pts) * scale
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"HDR remaster decoded {kind} frame {index} with invalid "
            "PTS/time_base; remux the source and retry"
        ) from exc
    if scale <= 0 or not math.isfinite(scale) or not math.isfinite(start):
        raise ValueError(
            f"HDR remaster decoded {kind} frame {index} with invalid "
            "PTS/time_base; remux the source and retry"
        )
    duration = 0.0
    raw_duration = getattr(frame, "duration", None)
    if raw_duration is not None:
        try:
            duration = float(raw_duration) * scale
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                f"HDR remaster decoded {kind} frame {index} with an invalid "
                "duration; remux the source and retry"
            ) from exc
        if duration < 0 or not math.isfinite(duration):
            raise ValueError(
                f"HDR remaster decoded {kind} frame {index} with an invalid "
                "duration; remux the source and retry"
            )
    return start, start + max(duration, minimum_duration)


def _audio_channel_count(frame: Any, index: int) -> int:
    layout = getattr(frame, "layout", None)
    raw_channels = getattr(layout, "channels", None)
    if raw_channels is None:
        raw_channels = getattr(frame, "channels", None)
    try:
        channels = (
            int(raw_channels)
            if isinstance(raw_channels, int)
            else len(raw_channels)
        )
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            f"HDR remaster decoded audio frame {index} without a valid "
            "channel layout; remux or downmix the source and retry"
        ) from exc
    if not 1 <= channels <= MAX_SOURCE_AUDIO_CHANNELS:
        raise ValueError(
            f"HDR remaster decoded audio frame {index} with {channels} channels; "
            f"the preflight supports 1-{MAX_SOURCE_AUDIO_CHANNELS}. "
            "Downmix the source and retry."
        )
    return channels


def preflight_video_source(
    video: Any,
    max_frames: int,
    *,
    open_container: Callable[..., Any],
) -> int:
    """Bound decoded video, audio and timeline before Comfy stacks tensors."""

    if not hasattr(video, "get_stream_source"):
        raise ValueError(
            "HDR remaster requires a file-backed VIDEO input that supports "
            "bounded preflight decoding"
        )
    source = video.get_stream_source()
    if hasattr(source, "seek"):
        source.seek(0)
    frame_limit = int(max_frames)
    if not 9 <= frame_limit <= MAX_SOURCE_FRAMES:
        raise ValueError(
            f"HDR remaster max_frames must be between 9 and "
            f"{MAX_SOURCE_FRAMES}, got {frame_limit}"
        )
    count = 0
    expected_canvas: tuple[int, int] | None = None
    decoded_audio_bytes = 0
    expected_audio_channels: int | None = None
    expected_audio_rate: int | None = None
    audio_frame_count = 0
    first_timestamp: float | None = None
    last_timestamp: float | None = None
    previous_timestamp: dict[str, float | None] = {"video": None, "audio": None}

    def observe_interval(kind: str, start: float, end: float) -> None:
        nonlocal first_timestamp, last_timestamp
        previous = previous_timestamp[kind]
        if previous is not None and start < previous:
            raise ValueError(
                f"HDR remaster decoded non-monotonic {kind} timestamps; "
                "remux the source with a continuous timeline and retry"
            )
        previous_timestamp[kind] = start
        first_timestamp = start if first_timestamp is None else min(
            first_timestamp, start
        )
        last_timestamp = end if last_timestamp is None else max(last_timestamp, end)
        span = last_timestamp - first_timestamp
        if span > MAX_SOURCE_TIMELINE_SECONDS + 1e-6:
            raise ValueError(
                f"HDR remaster source timeline spans {span:.2f}s; the preflight "
                f"cap before GetVideoComponents is "
                f"{MAX_SOURCE_TIMELINE_SECONDS:.0f}s. Trim or segment the "
                "source and retry."
            )

    try:
        with open_container(source, mode="r") as container:
            video_streams = list(getattr(container.streams, "video", ()))
            audio_streams = list(getattr(container.streams, "audio", ()))
            if len(video_streams) != 1:
                raise ValueError(
                    "HDR remaster requires exactly one video stream; found "
                    f"{len(video_streams)}. Remove extra video tracks and retry."
                )
            if len(audio_streams) > 1:
                raise ValueError(
                    "HDR remaster supports at most one audio stream; found "
                    f"{len(audio_streams)}. Keep one audio track or remove audio "
                    "and retry."
                )
            stream = video_streams[0]
            stream_width = int(getattr(stream, "width", 0) or 0)
            stream_height = int(getattr(stream, "height", 0) or 0)
            if stream_width and stream_height:
                expected_canvas = validate_source_canvas(stream_width, stream_height)
            selected_streams = [stream, *audio_streams]
            try:
                decoded_frames = container.decode(*selected_streams)
                for frame in decoded_frames:
                    if hasattr(frame, "samples"):
                        audio_frame_count += 1
                        try:
                            samples = int(frame.samples)
                            sample_rate = int(
                                getattr(frame, "sample_rate", None)
                                or getattr(frame, "rate", None)
                                or 0
                            )
                        except (TypeError, ValueError, OverflowError) as exc:
                            raise ValueError(
                                f"HDR remaster decoded audio frame "
                                f"{audio_frame_count} with invalid sample facts; "
                                "remux the source and retry"
                            ) from exc
                        if samples < 1:
                            raise ValueError(
                                f"HDR remaster decoded audio frame "
                                f"{audio_frame_count} with invalid sample count "
                                f"{samples}; remux the source and retry"
                            )
                        if sample_rate < 1:
                            raise ValueError(
                                f"HDR remaster decoded audio frame "
                                f"{audio_frame_count} with invalid sample rate "
                                f"{sample_rate}; remux the source and retry"
                            )
                        channels = _audio_channel_count(frame, audio_frame_count)
                        if expected_audio_channels is None:
                            expected_audio_channels = channels
                            expected_audio_rate = sample_rate
                        elif (
                            channels != expected_audio_channels
                            or sample_rate != expected_audio_rate
                        ):
                            raise ValueError(
                                "HDR remaster does not support audio that changes "
                                "channel layout or sample rate mid-stream; remux "
                                "the source and retry"
                            )
                        decoded_audio_bytes += (
                            samples * channels * FLOAT32_BYTES_PER_SAMPLE
                        )
                        if decoded_audio_bytes > MAX_DECODED_AUDIO_BYTES:
                            raise ValueError(
                                "HDR remaster decoded audio would require "
                                f"{decoded_audio_bytes / 1024**2:.1f} MiB of "
                                "float32 PCM; the preflight cap before "
                                "GetVideoComponents is "
                                f"{MAX_DECODED_AUDIO_BYTES // 1024**2} MiB. "
                                "Trim, downmix, or resample the source and retry."
                            )
                        start, end = _frame_interval(
                            frame,
                            kind="audio",
                            index=audio_frame_count,
                            minimum_duration=samples / sample_rate,
                        )
                        observe_interval("audio", start, end)
                        continue
                    if not hasattr(frame, "width") or not hasattr(frame, "height"):
                        raise ValueError(
                            "HDR remaster decoder returned an unsupported frame "
                            "type; remove non-video/audio streams and remux the "
                            "source"
                        )
                    count += 1
                    frame_canvas = validate_source_canvas(frame.width, frame.height)
                    if expected_canvas is None:
                        expected_canvas = frame_canvas
                    elif frame_canvas != expected_canvas:
                        raise ValueError(
                            "HDR remaster does not support variable-resolution "
                            f"source frames ({expected_canvas[0]}x"
                            f"{expected_canvas[1]} then {frame_canvas[0]}x"
                            f"{frame_canvas[1]})"
                        )
                    if count > frame_limit:
                        raise ValueError(
                            f"HDR remaster supports at most {frame_limit} source "
                            "frames; trim or segment the uploaded video first"
                        )
                    start, end = _frame_interval(
                        frame, kind="video", index=count
                    )
                    observe_interval("video", start, end)
            except ValueError:
                raise
            except Exception as exc:
                raise ValueError(
                    "HDR remaster could not decode the source video/audio during "
                    f"bounded preflight: {exc}. Remux the source and retry."
                ) from exc
            if audio_streams and audio_frame_count == 0:
                raise ValueError(
                    "HDR remaster source declares an audio stream but decoded no "
                    "audio frames; remove the broken track or remux the source"
                )
    finally:
        # VideoFromFile also resets BytesIO before each consumer. Preserve
        # that contract so GetVideoComponents can decode the same source.
        if hasattr(source, "seek"):
            source.seek(0)
    if count < 9:
        raise ValueError(
            "HDR remaster needs at least 9 source frames; "
            f"the uploaded video decoded to {count}"
        )
    return count

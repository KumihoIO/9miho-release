"""Deterministic, atomic packaging for HDR OpenEXR frame sequences."""

from __future__ import annotations

import os
import re
import shutil
import stat
import zipfile
from collections.abc import Iterable
from pathlib import Path


_ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
_ZIP_FILE_MODE = 0o100644
_FRAME_DIRECTORY_PREFIX = "miho-hdr-exr-"
_FRAME_NAME = re.compile(r"frame_[0-9]{5}\.exr")
_OWNED_OUTPUT_SUBFOLDERS = ("miho-localsvc", "miho-hdr")
_OWNED_HISTORY_SUBFOLDER = "miho-localsvc"
_OWNED_HISTORY_NAME = re.compile(
    r"(?:"
    r"[0-9a-f]{12}\.mp4|"
    r"[0-9a-f]{12}\.hdr_exr\.zip|"
    r"[0-9a-f]{12}-proxy_[0-9]{5,}_\.mp4"
    r")"
)
_OWNED_STALE_NAME = re.compile(
    rf"(?:{_OWNED_HISTORY_NAME.pattern}|[0-9a-f]{{12}}\.hdr_exr\.zip\.part)"
)


def _owned_history_directory(output_dir: Path) -> Path:
    root = Path(output_dir).resolve()
    owned = root / _OWNED_HISTORY_SUBFOLDER
    if owned.is_symlink():
        raise ValueError("owned ComfyUI output directory must not be a symlink")
    if owned.exists() and not owned.is_dir():
        raise ValueError("owned ComfyUI output path is not a directory")
    if owned.exists() and owned.resolve() != owned:
        raise ValueError("owned ComfyUI output directory escaped the output root")
    return owned


def _validated_owned_history_paths(
    output_dir: Path, entries: object
) -> list[Path]:
    """Validate an entire cleanup request before allowing one unlink."""

    if not isinstance(entries, list) or not entries or len(entries) > 8:
        raise ValueError("cleanup files must be a non-empty list of at most 8 entries")
    owned = _owned_history_directory(output_dir)
    paths: list[Path] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("cleanup file entries must be objects")
        filename = entry.get("filename")
        if (
            not isinstance(filename, str)
            or _OWNED_HISTORY_NAME.fullmatch(filename) is None
            or entry.get("subfolder") != _OWNED_HISTORY_SUBFOLDER
            or entry.get("type") != "output"
        ):
            raise ValueError("cleanup request contains a non-9miho history file")
        if filename in seen:
            continue
        seen.add(filename)
        path = owned / filename
        if os.path.lexists(path):
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
                raise ValueError("cleanup target must be a regular non-symlink file")
        paths.append(path)
    return paths


def delete_owned_history_files(output_dir: Path, entries: object) -> list[str]:
    """Delete only validated 9miho history files, with all-or-nothing validation."""

    paths = _validated_owned_history_paths(output_dir, entries)
    deleted: list[str] = []
    for path in paths:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
            # Refuse a replacement that appeared between validation and delete.
            raise ValueError("cleanup target changed before deletion")
        path.unlink()
        deleted.append(path.name)
    return deleted


def sweep_stale_history_files(output_dir: Path) -> None:
    """Best-effort startup sweep of exact 9miho-owned history filenames."""

    try:
        owned = _owned_history_directory(output_dir)
        entries = list(owned.iterdir()) if owned.is_dir() else []
    except (OSError, ValueError):
        return
    for path in entries:
        if path.is_symlink() or _OWNED_STALE_NAME.fullmatch(path.name) is None:
            continue
        try:
            if stat.S_ISREG(path.lstat().st_mode):
                path.unlink()
        except OSError:
            continue


def sweep_stale_frame_directories(output_dir: Path) -> None:
    """Remove interrupted EXR staging without touching unexpected contents.

    The shipped graph writes below ``miho-localsvc`` and the node's manual
    default writes below ``miho-hdr``. Only direct, exact-prefix staging
    directories in those two owned subfolders are considered. A candidate is
    removed only when every entry is a regular ``frame_#####.exr`` file; any
    symlink, nested directory, or unrelated file preserves the whole path.
    """
    root = Path(output_dir).resolve()
    for subfolder in _OWNED_OUTPUT_SUBFOLDERS:
        parent = root / subfolder
        try:
            if (
                parent.is_symlink()
                or not parent.is_dir()
                or parent.resolve() != parent
            ):
                continue
        except OSError:
            continue
        try:
            candidates = list(parent.iterdir())
        except OSError:
            continue
        for candidate in candidates:
            if (
                not candidate.name.startswith(_FRAME_DIRECTORY_PREFIX)
                or candidate.is_symlink()
                or not candidate.is_dir()
            ):
                continue
            try:
                entries = list(candidate.iterdir())
                if any(
                    entry.is_symlink()
                    or not entry.is_file()
                    or _FRAME_NAME.fullmatch(entry.name) is None
                    for entry in entries
                ):
                    continue
                for frame in entries:
                    frame.unlink()
                candidate.rmdir()
            except OSError:
                # Cleanup must never prevent ComfyUI startup. A locked path
                # remains available for inspection and a later retry.
                continue


def write_deterministic_stored_zip(
    sources: Iterable[Path], destination: Path
) -> None:
    """Write ``sources`` with stable ZIP metadata and atomically publish it.

    EXR already uses an internal lossless compression, so storing each frame
    avoids an expensive second compression pass.  ``ZipFile.write`` inherits
    source mtimes and platform permissions; constructing each ``ZipInfo``
    explicitly keeps identical EXR bytes identical across boots and hosts.
    """

    destination = Path(destination)
    partial = destination.with_suffix(destination.suffix + ".part")
    try:
        with zipfile.ZipFile(
            partial,
            "w",
            compression=zipfile.ZIP_STORED,
            allowZip64=True,
        ) as archive:
            ordered = sorted(
                (Path(item) for item in sources), key=lambda path: path.name
            )
            for source in ordered:
                info = zipfile.ZipInfo(source.name, date_time=_ZIP_TIMESTAMP)
                info.compress_type = zipfile.ZIP_STORED
                info.create_system = 3
                info.external_attr = _ZIP_FILE_MODE << 16
                info.file_size = source.stat().st_size
                with source.open("rb") as reader, archive.open(info, "w") as writer:
                    shutil.copyfileobj(reader, writer, length=1024 * 1024)
        partial.replace(destination)
    finally:
        partial.unlink(missing_ok=True)

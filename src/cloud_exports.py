"""Read selected media streams and capture dates from local cloud exports."""
from __future__ import annotations

import json
import stat
import zlib
from collections.abc import Callable, Iterator
from datetime import datetime
from functools import partial
from pathlib import Path, PurePosixPath
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile, ZipInfo

from catalog_schema import LIBRARY_EXTENSIONS
from cloud_media import ImportCancelled, MediaItem, safe_export_path


_SIDECARS = (".supplemental-metadata.json", ".json")
_MAX_METADATA = 256 * 1024


def _capture_ns(stream) -> int | None:
    raw = stream.read(_MAX_METADATA + 1)
    if len(raw) > _MAX_METADATA:
        return None
    try:
        stamp = json.loads(raw)["photoTakenTime"]["timestamp"]
        if type(stamp) in (str, int):
            value = int(stamp) * 1_000_000_000
            if -(2**63) <= value < 2**63:
                return value
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return None


def takeout_mtime_ns(path: Path) -> int | None:
    """Read only the capture time from a Takeout sidecar next to an exported file."""
    for suffix in _SIDECARS:
        sidecar = path.with_name(path.name + suffix)
        try:
            info = sidecar.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_size <= _MAX_METADATA:
                with sidecar.open("rb") as stream:
                    if (stamp := _capture_ns(stream)) is not None:
                        return stamp
        except OSError:
            continue
    return None


def _regular(info: ZipInfo) -> bool:
    # Only these two ZIP codecs bound the output of each ZipExtFile read.
    return (info.compress_type in (ZIP_STORED, ZIP_DEFLATED)
            and not info.flag_bits & 0x61  # encrypted, patched or strongly encrypted
            and not info.external_attr & 0x10  # DOS directory
            and stat.S_IFMT(info.external_attr >> 16) in (0, stat.S_IFREG)
            and safe_export_path(info.orig_filename))


def _archive_mtime_ns(archive: ZipFile, media: ZipInfo) -> int | None:
    for suffix in _SIDECARS:
        try:
            info = archive.getinfo(media.filename + suffix)
            if _regular(info) and max(info.file_size, info.compress_size) <= _MAX_METADATA:
                with archive.open(info) as stream:
                    if (stamp := _capture_ns(stream)) is not None:
                        return stamp
        except (KeyError, BadZipFile, OSError, ValueError, zlib.error):
            continue
    try:
        # ZIP calendar fields are local wall time.
        return int(datetime(*media.date_time).timestamp()) * 1_000_000_000
    except (OSError, OverflowError, ValueError):
        return None


def archive_media(archive: ZipFile, cancelled: Callable[[], bool]) -> Iterator[MediaItem]:
    """Keep the caller's archive open until selected streams have been copied."""
    for info in archive.infolist():
        if cancelled():
            raise ImportCancelled
        if _regular(info) and PurePosixPath(info.filename).suffix.lower() in LIBRARY_EXTENSIONS:
            yield MediaItem(info.filename, info.file_size, _archive_mtime_ns(archive, info),
                            partial(archive.open, info))

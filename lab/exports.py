"""Import originals from a provider ZIP. Retain its SHA-256, never the archive."""
from __future__ import annotations

import hashlib
import struct
import tempfile
import zlib
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile

from catalog_schema import LIBRARY_EXTENSIONS
from cloud_exports import archive_media
from cloud_media import MediaItem, safe_export_path
from store import MAX_FILE, Problem


MAX_ENTRIES = 4096
MAX_DIRECTORY = 4 * 1024**2
MAX_MEDIA = 200
MAX_RATIO = 200
ZIP_ERRORS = (BadZipFile, EOFError, NotImplementedError, ValueError, struct.error, zlib.error)


def _copy(item, temp):
    """Finish and verify the provider transfer before publishing any members."""
    if type(item.size) is not int or not 0 < item.size <= MAX_FILE:
        raise Problem("Choose a nonempty ZIP export up to 2 GiB.", 413)
    digest = hashlib.sha256()
    with item.open_stream() as stream:
        while chunk := stream.read(min(1024**2, item.size - temp.tell() + 1)):
            if temp.tell() + len(chunk) > item.size:
                raise Problem("The ZIP changed during download. Refresh the folder and retry.", 422)
            temp.write(chunk)
            digest.update(chunk)
    if temp.tell() != item.size:
        raise Problem("The ZIP transfer was incomplete. Refresh the folder and retry.", 422)
    return digest.hexdigest()


def _check_directory(temp, size):
    """Bound ZipFile's up-front allocation, even when the entry count is false."""
    # A classic ZIP ends with a 22-byte record and an optional 16-bit comment.
    # Include the preceding 20 bytes to detect a ZIP64 locator overriding it.
    start = max(0, size - 65535 - 22 - 20)
    temp.seek(start)
    tail = temp.read()
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0 or pos + 22 > len(tail):
        raise BadZipFile()
    disk, directory_disk, on_disk, count, length, offset, comment = struct.unpack_from("<4H2IH", tail, pos + 4)
    if (disk or directory_disk or on_disk != count or pos + 22 + comment != len(tail)
            or offset + length != start + pos or (pos >= 20 and tail[pos-20:pos-16] == b"PK\x06\x07")):
        raise Problem("Choose a complete single-part ZIP without ZIP64 extensions.")
    if count > MAX_ENTRIES or length > MAX_DIRECTORY:
        raise Problem("Choose a smaller ZIP with at most 4,096 entries and a 4 MiB directory.", 413)
    temp.seek(offset)
    directory = temp.read(length)
    cursor = 0
    for _ in range(count):
        if not directory.startswith(b"PK\x01\x02", cursor):
            raise BadZipFile()
        # Each central header has 46 fixed bytes and three variable fields.
        cursor += 46 + sum(struct.unpack_from("<3H", directory, cursor + 28))
    if cursor != length:
        raise BadZipFile()


def _members(archive):
    total, media = 0, 0
    for info in archive.infolist():
        total += info.file_size
        if total > MAX_FILE or info.file_size > MAX_RATIO * info.compress_size:
            raise Problem("ZIP exceeds the 2 GiB expanded size or 200 to 1 compression limit.", 413)
        if PurePosixPath(info.filename).suffix.lower() in LIBRARY_EXTENSIONS and not info.is_dir():
            media += 1
            if media > MAX_MEDIA:
                raise Problem("Choose a ZIP with at most 200 media files.", 413)
    # The desktop reader excludes links, encrypted entries, unsafe names and
    # unsupported compression methods. Check the decoded Unicode path as well.
    items = [entry for entry in archive_media(archive, lambda: False) if safe_export_path(entry.relative)]
    if not items:
        raise Problem("No supported media found in this ZIP. Use an unencrypted media export.")
    if len({entry.relative for entry in items}) != len(items):
        raise Problem("The ZIP contains duplicate media paths. Choose an unambiguous export.")
    return items


def import_zip(store, case_id, item: MediaItem, alias: str) -> dict:
    """Read regular media streams in place without extracting provider paths."""
    if not safe_export_path(item.relative) or not item.relative.lower().endswith(".zip"):
        raise Problem("Choose a ZIP export from an enabled folder.")
    result = dict(id=None, added=0, duplicates=0, failed=0)
    try:
        with tempfile.TemporaryFile() as temp:
            digest = _copy(item, temp)
            _check_directory(temp, item.size)
            with ZipFile(temp) as archive:
                for media in _members(archive):
                    origin = {"archive": item.relative, "archive_sha256": digest, "member": media.relative}
                    try:
                        saved = store.ingest(case_id, media.relative, source=alias, open_stream=media.open_stream,
                                             expected_size=media.size, provenance=origin)
                    except Problem as exc:
                        if exc.status not in (400, 413, 415, 422):
                            raise
                        result["failed"] += 1
                    except ZIP_ERRORS:
                        result["failed"] += 1
                    else:
                        result["id"] = result["id"] or saved["id"]
                        result["duplicates" if saved["duplicate"] else "added"] += 1
    except ZIP_ERRORS:
        raise Problem("Invalid or incomplete ZIP. Try exporting the media again.", 422) from None
    except OSError:
        raise Problem("Could not read the ZIP. Check the cloud connection and available space.") from None
    if not result["id"]:
        raise Problem("No readable media in the ZIP. Try exporting the media again.", 422)
    return result

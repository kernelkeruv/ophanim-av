"""Stage selected cloud media locally so reviews survive offline use and re-imports."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import zlib
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Callable, ContextManager
from zipfile import BadZipFile, ZipFile

from catalog_schema import LIBRARY_EXTENSIONS


@dataclass(frozen=True, slots=True)
class MediaItem:
    relative: str
    size: int
    mtime_ns: int | None
    open_stream: Callable[[], ContextManager[BinaryIO]]


class ImportCancelled(Exception):
    """The user stopped scanning or copying."""


@dataclass
class ImportResult:
    paths: list[Path] = field(default_factory=list)
    added: int = 0
    errors: list[str] = field(default_factory=list)
    stopped: bool = False


def safe_export_path(name):
    """Accept only ordinary relative paths outside Photos packages and Mac metadata."""
    return (isinstance(name, str) and not re.search(r"[\\:\x00-\x1f\x7f]", name)
            and all(part not in ("", ".", "..", "__MACOSX") and not part.startswith("._")
                    and not part.lower().endswith(".photoslibrary") for part in name.split("/")))


@contextmanager
def _local_stream(path, original):
    def check(info):
        if (not os.path.samestat(original, info) or original.st_mtime_ns != info.st_mtime_ns
                or original.st_size != info.st_size):
            raise OSError("Source changed. Wait for syncing to finish and try again.")

    check(path.lstat())
    with path.open("rb") as stream:
        check(os.fstat(stream.fileno()))
        yield stream
        check(os.fstat(stream.fileno()))


def local_media(selections: list[Path], library: Path, stack: ExitStack, cancelled, errors):
    """Scan explicit ZIPs, synced files or exported folders. Never descend into a Photos library."""
    from cloud_exports import archive_media, takeout_mtime_ns

    library = library.resolve()
    for selected in selections:
        if cancelled():
            raise ImportCancelled
        try:
            selected = selected.resolve(strict=True)
            if selected.is_relative_to(library) or any(
                    part.lower().endswith(".photoslibrary") for part in selected.parts):
                raise ValueError("Choose exported originals outside the OphanimAV or Apple Photos library.")
            if selected.is_file() and selected.suffix.lower() == ".zip":
                archive = stack.enter_context(ZipFile(selected))
                yield from archive_media(archive, cancelled)
                continue
            rows = selected.walk(on_error=lambda exc: errors.append(str(exc))) if selected.is_dir() else (
                (selected.parent, [], [selected.name]),)
            for root, dirs, files in rows:
                if cancelled():
                    raise ImportCancelled
                dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__MACOSX"
                           and not d.lower().endswith(".photoslibrary") and root / d != library
                           and not (root / d).is_junction()]
                for name in files:
                    if cancelled():
                        raise ImportCancelled
                    path = root / name
                    if name.startswith("._") or path.suffix.lower() not in LIBRARY_EXTENSIONS:
                        continue
                    try:
                        info = path.lstat()
                        if not stat.S_ISREG(info.st_mode):
                            continue
                        timestamp = takeout_mtime_ns(path)
                        yield MediaItem(path.relative_to(selected.parent).as_posix(), info.st_size,
                                        info.st_mtime_ns if timestamp is None else timestamp,
                                        partial(_local_stream, path, info))
                    except OSError as error:
                        errors.append(str(error))
        except (OSError, ValueError, BadZipFile) as error:
            errors.append(f"{selected.name}: {error}")


def _component(name):
    # No directory separators, device names or alternate data streams on any platform.
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).encode("utf-8")[:120].decode("utf-8", "ignore")
    value = value.strip(" .") or "_"
    return "_" + value if re.match(r"(?i)^(con|nul|prn|aux|com[1-9]|lpt[1-9])(\.|$)", value) else value


def _directory(parent, name):
    directory = parent / _component(name)
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.is_junction() or not directory.is_dir():
        raise OSError("The import destination must be a local directory, not a link.")
    return directory


def _matches(path, size, digest, cancelled):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != size:
        return False
    existing = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            if cancelled():
                raise ImportCancelled
            existing.update(chunk)
    return existing.digest() == digest.digest()


def _publish(conn, temp, target, digest, cancelled):
    # A missing local copy may still have analysis attached to its path. Never
    # let unrelated bytes inherit those results (even if the size matches).
    saved = conn.execute("""
        SELECT sha256 FROM media WHERE source_path=?
        UNION SELECT sha256 FROM media_aliases WHERE source_path=?
    """, (str(target), str(target))).fetchall()
    if any(row[0] != digest.hexdigest() for row in saved):
        return None
    exists = os.path.lexists(target)
    if exists:
        if not _matches(target, temp.stat().st_size, digest, cancelled):
            return None
    elif not saved and conn.execute("""
        SELECT 1 FROM review_sources WHERE path=?
        UNION SELECT 1 FROM review_pruned WHERE path=?
    """, (str(target), str(target))).fetchone():
        return None

    linked = False
    try:
        with conn:
            if not exists:
                os.link(temp, target)
                linked = True
            row = conn.execute("INSERT OR IGNORE INTO review_sources(path,mtime_ns) VALUES(?,?)",
                               (str(target), target.stat().st_mtime_ns))
        return target, row.rowcount
    except (OSError, sqlite3.Error, OverflowError):
        if linked:
            with suppress(OSError):
                if os.path.samestat(target.lstat(), temp.stat()):
                    target.unlink()
        raise


def _copy(conn, item, destination, cancelled, progress):
    """Publish a complete file without overwriting existing copies, links or edits."""
    name = PurePosixPath(item.relative)
    if name.suffix.lower() not in LIBRARY_EXTENSIONS or item.size <= 0:
        raise ValueError("Empty or unsupported file. Download the original first.")
    if name.parent.name:
        destination = _directory(destination, name.parent.name)
    stem = _component(name.stem)
    digest = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=destination, delete_on_close=False) as temp:
        with item.open_stream() as stream:
            while chunk := stream.read(1024 * 1024):
                if cancelled():
                    raise ImportCancelled
                if temp.tell() + len(chunk) > item.size:
                    raise OSError("File exceeds the listed size. Scan the source again.")
                digest.update(chunk)
                temp.write(chunk)
                progress(len(chunk))
        if cancelled():
            raise ImportCancelled
        if temp.tell() != item.size:
            raise OSError("Incomplete file. Download the original and try again.")
        temp.close()
        if item.mtime_ns is not None:
            os.utime(temp.name, ns=(item.mtime_ns, item.mtime_ns))
        for suffix in ("", f" ({digest.hexdigest()[:12]})"):
            target = destination / (stem + suffix + name.suffix)
            published = _publish(conn, Path(temp.name), target, digest, cancelled)
            if published:
                return published
        raise FileExistsError("Both destination names are occupied by different files.")


def import_media(db_path, provider, items, cancelled, progress):
    """Keep successfully catalogued files on cancel, discarding every unfinished transfer."""
    library = db_path.resolve().parent
    total = sum(item.size for item in items)
    if total > shutil.disk_usage(library).free:
        raise OSError("Not enough library space. Select fewer files or free some space.")
    destination = _directory(_directory(library, "cloud-media"), provider)
    result = ImportResult()
    completed = 0
    paths = {}
    with closing(sqlite3.connect(db_path, timeout=5)) as conn:
        for number, item in enumerate(items, 1):
            def advance(count):
                nonlocal completed
                completed += count
                progress(number, completed, total)

            try:
                if cancelled():
                    raise ImportCancelled
                advance(0)
                path, added = _copy(conn, item, destination, cancelled, advance)
                result.added += added
                paths[path] = None
            except ImportCancelled:
                result.stopped = True
                break
            except (OSError, ValueError, BadZipFile, zlib.error, OverflowError, EOFError, sqlite3.Error) as error:
                result.errors.append(f"{item.relative}: {error}")
    result.paths = list(paths)
    return result

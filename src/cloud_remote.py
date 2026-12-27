"""Read files through a configured rclone remote. Authentication stays with rclone."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from pathlib import PurePosixPath

from catalog_schema import LIBRARY_EXTENSIONS
from cloud_media import ImportCancelled, MediaItem, safe_export_path


def _command(*args):
    exe = shutil.which("rclone")
    if not exe:
        raise OSError("Install rclone and set up a remote with ‘rclone config’, or choose local files.")
    return [exe, "--ask-password=false", "--retries=1", *args]


def remote_names() -> list[str]:
    """List configured names only. Never read the config or surface provider diagnostics."""
    try:
        result = subprocess.run(_command("listremotes"), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5, check=True)
    except subprocess.SubprocessError:
        raise OSError("Could not list remotes. Check that ‘rclone listremotes’ works without prompting.") from None
    # Exclude connection strings and, on Windows, names that could be drive letters.
    return [line[:-1] for line in result.stdout.decode("utf-8", errors="replace").splitlines()
            if re.fullmatch(r"\w[\w .-]*:", line) and not (os.name == "nt" and len(line) == 2)]


@contextmanager
def _output(cancelled, *args):
    """Interrupt even a blocked pipe read and check the exit code before accepting the file."""
    if cancelled():
        raise ImportCancelled
    with subprocess.Popen(_command(*args), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as process:
        finished = threading.Event()

        def watch():
            while not finished.wait(0.1):
                if cancelled():
                    process.kill()
                    return

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            with process.stdout as stream:
                yield stream
            status = process.wait()
            if cancelled():
                raise ImportCancelled
            if status:
                raise OSError(f"rclone {args[0]} failed (exit {status}). Check the path, connection and remote access.")
        finally:
            finished.set()
            watcher.join()
            if process.poll() is None:
                process.kill()


def _listing(cancelled, target, *options):
    with _output(cancelled, "lsjson", "--no-mimetype", *options, "--", target) as stream:
        data = stream.read()
    try:
        return json.loads(data)
    except ValueError:
        raise OSError("rclone returned an invalid file listing.") from None


def _mtime_ns(value):
    try:
        stamp = datetime.fromisoformat(value)
        seconds = int(stamp.replace(microsecond=0).timestamp())
        fraction = re.search(r"\.(\d{1,9})", value)
        ns = seconds * 1_000_000_000 + (int(fraction[1].ljust(9, "0")) if fraction else 0)
        if -(2**63) <= ns < 2**63:
            return ns
    except (OSError, TypeError, ValueError, OverflowError):
        pass
    return None


def remote_media(remote: str, path: str, cancelled: Callable[[], bool], *,
                 include_archives: bool = False) -> Iterator[MediaItem]:
    """Scan a file or folder, deferring each transfer until the user confirms the import."""
    if cancelled():
        raise ImportCancelled
    if remote not in remote_names():
        raise ValueError("Choose an existing rclone remote.")
    if path and not safe_export_path(path.removesuffix("/")):
        raise ValueError("Use a relative path with forward slashes and no ‘..’ or remote prefix.")
    path = path.removesuffix("/")
    target = f"{remote}:{path}"
    info = _listing(cancelled, target, "--stat") if path else {"IsDir": True}
    if not isinstance(info, dict) or not isinstance(info.get("IsDir"), bool):
        raise OSError("rclone returned an invalid file description.")
    folder = info["IsDir"]
    rows = _listing(cancelled, target, "--recursive", "--files-only") if folder else [info]
    if not isinstance(rows, list):
        raise OSError("rclone returned an invalid folder listing.")
    extensions = LIBRARY_EXTENSIONS | {".zip"} if include_archives else LIBRARY_EXTENSIONS
    seen = set()
    for row in rows:
        if cancelled():
            raise ImportCancelled
        if not isinstance(row, dict) or row.get("IsDir"):
            continue
        name, size = row.get("Path"), row.get("Size")
        if not safe_export_path(name) or PurePosixPath(name).suffix.lower() not in extensions:
            continue
        if type(size) is not int or size < 0:
            raise OSError("A remote file has no known size. Download it first and choose local files.")
        if name in seen:
            raise OSError("The remote contains duplicate file paths. Rename the duplicates or export them first.")
        seen.add(name)
        source = target + ("/" if path else "") + name if folder else target
        yield MediaItem(name, size, _mtime_ns(row.get("ModTime")), partial(_output, cancelled, "cat", "--", source))

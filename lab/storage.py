"""Owner-selected folders under server-approved cloud storage roots."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path

import sources
from cloud_media import safe_export_path
from store import Problem

# Only direct cloud providers. Local filesystems, wrappers, aliases, interactive
# sessions and command-based backends never become browser-configurable.
BUCKETS = {"s3", "azureblob", "gcs", "google cloud storage", "b2", "swift"}
PROVIDERS = BUCKETS | {"drive", "onedrive", "dropbox", "iclouddrive", "box", "pcloud"}


def _run(*args, output=subprocess.PIPE):
    try:
        return subprocess.run(
            ["rclone", "--ask-password=false", "--retries=1", *args],
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
            timeout=30, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raise Problem("Could not read storage. Check the server connection, remote and folder.") from None


def _remote_types():
    # Modern --long output can include arbitrary descriptions after the type.
    # Use structured fields, keeping descriptions and configuration out of the UI.
    try:
        raw = _run("listremotes", "--json")
    except Problem:
        # Older builds, including Debian's 1.60, only support name: type.
        for line in _run("listremotes", "--long").decode("utf-8", errors="replace").splitlines():
            name, sep, backend = line.partition(":")
            if sep:
                yield name, backend.strip()
        return
    try:
        rows = json.loads(raw)
        if not isinstance(rows, list):
            raise ValueError
        for row in rows:
            name, backend = row["name"], row["type"]
            if not isinstance(name, str) or not isinstance(backend, str):
                raise ValueError
            yield name, backend
    except (KeyError, TypeError, ValueError):
        raise Problem("The storage server returned an invalid account list.") from None


def _providers():
    result = {}
    for name, backend in _remote_types():
        # A config file and environment can declare conflicting remotes.
        result[name] = backend if name not in result else None
    return {name: backend for name, backend in result.items() if backend in PROVIDERS}


def _valid_folder(folder):
    return (isinstance(folder, str) and len(folder) <= 1024 and folder.isprintable()
            and safe_export_path(folder) and not re.search(r"%[0-9a-fA-F]{2}", folder)
            and all(part.strip() == part for part in folder.split("/")))


def _verify(backend, remote, target):
    location = f"{remote}:{target}"
    try:
        info = json.loads(_run("lsjson", "--stat", "--no-mimetype", "--", location))
    except ValueError:
        raise Problem("The storage server returned an invalid folder description.") from None
    if not isinstance(info, dict) or info.get("IsDir") is not True:
        raise Problem("Choose an existing folder.")
    # Object stores can return IsDir for an arbitrary nonexistent prefix.
    if backend in BUCKETS:
        with tempfile.TemporaryFile() as sizes:
            _run("lsf", "--max-depth", "1", "--format", "s", "--", location, output=sizes)
            if not sizes.tell():
                raise Problem("Choose a storage prefix with at least one object or folder.")


def configure(data: Path):
    try:
        fixed = sources._sources()
        roots = json.loads(os.getenv("OPHANIM_LAB_STORAGE_ROOTS") or "{}")
    except ValueError as error:
        raise Problem("Check the Lab storage environment settings.") from error
    if not isinstance(roots, dict) or any(
            not re.fullmatch(r"\w[\w .-]*", remote) or remote != remote.strip()
            or (os.name == "nt" and len(remote) == 1) or not _valid_folder(folder)
            for remote, folder in roots.items()):
        raise Problem("OPHANIM_LAB_STORAGE_ROOTS must map configured remote names to specific folders.")
    return Storage(data / "lab.sqlite3", fixed, roots)


class Storage:
    def __init__(self, db, fixed, roots):
        self.db, self.fixed, self.roots = db, fixed, roots
        providers = _providers() if roots else {}
        self.available = {name: providers[name] for name in roots if name in providers}
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS storage_sources (
                name TEXT PRIMARY KEY, remote TEXT NOT NULL, provider TEXT NOT NULL,
                root TEXT NOT NULL, folder TEXT NOT NULL)""")

    def _configured(self, conn):
        entries = {name: dict(name=name, remote=remote, folder=folder, managed=False)
                   for name, (remote, folder) in self.fixed.items()}
        for name, remote, provider, root, folder in conn.execute(
                "SELECT name,remote,provider,root,folder FROM storage_sources ORDER BY name COLLATE NOCASE"):
            if (name not in entries and self.available.get(remote) == provider
                    and self.roots.get(remote) == root and (not folder or _valid_folder(folder))):
                entries[name] = dict(name=name, remote=remote, folder=folder, managed=True)
        return entries

    def state(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return {"configured": list(self._configured(conn).values()), "available": list(self.available)}

    def names(self):
        with closing(sqlite3.connect(self.db)) as conn:
            return list(self._configured(conn))

    def _target(self, remote, folder):
        if (not isinstance(remote, str) or remote not in self.available
                or _providers().get(remote) != self.available[remote]):
            raise Problem("Choose an approved storage account.")
        return self.roots[remote] + ("/" + folder if folder else "")

    def resolve(self, name):
        with closing(sqlite3.connect(self.db)) as conn:
            entry = self._configured(conn).get(name) if isinstance(name, str) else None
        if not entry:
            raise Problem("Choose a configured storage source.")
        remote, folder = entry["remote"], entry["folder"]
        return remote, self._target(remote, folder) if entry["managed"] else folder

    def add(self, name, remote, folder):
        if not isinstance(name, str) or not name.strip() or not name.isprintable() or len(name) > 100:
            raise Problem("Choose a source name of up to 100 characters.")
        name = name.strip()
        if folder != "" and not _valid_folder(folder):
            raise Problem("Enter a relative subfolder without a remote prefix, leading slash or traversal.")
        target = self._target(remote, folder)
        _verify(self.available[remote], remote, target)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if any(name.casefold() == existing.casefold() for existing in self._configured(conn)):
                raise Problem("That source name is already in use.", 409)
            conn.execute("INSERT OR REPLACE INTO storage_sources VALUES(?,?,?,?,?)",
                         (name, remote, self.available[remote], self.roots[remote], folder))

    def remove(self, name):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            entry = self._configured(conn).get(name) if isinstance(name, str) else None
            if not entry or not entry["managed"]:
                raise Problem("Choose an owner-managed source.")
            conn.execute("DELETE FROM storage_sources WHERE name=?", (name,))

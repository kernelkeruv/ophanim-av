"""Read only media listed beneath folders that the lab administrator enabled."""
from __future__ import annotations

import json
import os
import re
from itertools import islice

from cloud_media import MediaItem, safe_export_path
from cloud_remote import remote_media
from store import MAX_FILE


LIST_LIMIT = 200


def _sources():
    try:
        config = json.loads(os.getenv("OPHANIM_LAB_REMOTES") or "{}")
    except ValueError:
        raise ValueError("Check the lab's remote folder configuration.") from None
    if not isinstance(config, dict):
        raise ValueError("Configure a mapping of aliases to remote folders.")
    folders = {}
    for alias, spec in config.items():
        remote, _, folder = spec.partition(":") if isinstance(spec, str) else ("", "", "")
        folder = folder.removesuffix("/")
        if (not alias.strip() or not alias.isprintable() or len(alias) > 100
                or not re.fullmatch(r"\w[\w .-]*", remote) or not safe_export_path(folder)):
            raise ValueError("Each source needs a display name and a configured remote:folder.")
        folders[alias] = remote, folder
    return folders


def names() -> list[str]:
    return list(_sources())


def _fixed(alias):
    sources = _sources()
    if not isinstance(alias, str) or alias not in sources:
        raise ValueError("Choose an enabled cloud source.")
    return sources[alias]


def _files(alias, path, manager):
    if path != "" and not safe_export_path(path):
        raise ValueError("Choose a relative file or folder within the source.")
    # Only resolve actual entries beneath an approved source. The browser
    # filter and selected file are never passed to rclone as command arguments.
    remote, folder = manager.resolve(alias) if manager else _fixed(alias)
    for item in remote_media(remote, folder, lambda: False, include_archives=True):
        if 0 < item.size <= MAX_FILE:
            yield item


def list_files(alias: str, path: str, manager=None) -> list[dict]:
    if isinstance(path, str) and path != "/":
        path = path.removesuffix("/")
    matches = ({"path": item.relative, "size": item.size} for item in _files(alias, path, manager)
               if not path or item.relative == path or item.relative.startswith(path + "/"))
    return list(islice(matches, LIST_LIMIT))


def fetch(alias: str, path: str, manager=None) -> MediaItem:
    match = None
    for item in _files(alias, path, manager):
        # Consume the listing so the adapter can reject ambiguous duplicate names.
        if item.relative == path:
            match = item
    if not match:
        raise ValueError("That media file is unavailable. Refresh the source and try again.")
    return match

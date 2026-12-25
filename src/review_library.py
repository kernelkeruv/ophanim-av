"""Lightweight catalog records for the review player. Dates use local calendar days."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache

from catalog_schema import IMAGE_EXTENSIONS, MEDIA_EXTENSIONS, VIDEO_EXTENSIONS
from PySide6.QtGui import QFont
from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QThread

DATE = re.compile(r"(?<!\d)((?:19|20)\d\d)([-_.]?)(\d\d)\2(\d\d)(?!\d)")
TRIBUNAL = re.compile(r"(?<![A-Za-z0-9])(HRTO|LTB)(?![A-Za-z0-9])", re.I)
HEADERS = ("Date", "Recording", "Type", "Size", "Format", "Duration", "Case / collection", "Folder", "Analysis")
SORT_FIELDS = ("day", "name", "kind", "size_bytes", "file_format", "duration", "labels", "folder", "status")
GROUPS = ("None", "Type", "Format", "Size", "Folder", "Date", "Analysis")
STATUS_NAMES = {
    "processing": "Incomplete", "complete": "Complete", "failed": "Failed", "queued": "Queued", "new": "New",
    "transcribed": "Transcribed", "detected": "Vision analyzed", "reviewed": "AV reviewed",
}


def saved_labels(conn):
    """Map names to their saved spelling, most frequently used first."""
    names = {}
    for (label,) in conn.execute(
        "SELECT label FROM review_labels GROUP BY label ORDER BY COUNT(*) DESC, label COLLATE NOCASE"
    ):
        if label.strip():
            names.setdefault(label.strip().casefold(), label)
    return names


def add_label(conn, paths, name):
    """Add to each path once, within the caller's transaction."""
    name = name.strip()
    if not name:
        raise ValueError("Enter a tag, case or collection name.")
    name = saved_labels(conn).get(name.casefold(), name)
    result = conn.executemany(
        "INSERT OR IGNORE INTO review_labels(path, label) VALUES (?, ?)",
        ((path, name) for path in paths),
    )
    return name, result.rowcount


def named_day(name):
    for match in DATE.finditer(name):
        try:
            return dt.date(*(int(match[i]) for i in (1, 3, 4))).isoformat()
        except ValueError:
            continue
    return ""


@lru_cache(maxsize=8192)
def folder_day(folder):
    parent, name = os.path.split(folder)
    return named_day(name) or (folder_day(parent) if parent != folder else "")


def recording_day(path, folder, name, override, mtime_ns):
    if override:
        return override, "Entered in review"
    day = named_day(name)
    if day:
        return day, "Filename"
    day = folder_day(folder)
    if day:
        return day, "Folder name"
    if mtime_ns is None:
        try:
            mtime_ns = os.stat(path).st_mtime_ns
        except OSError:
            pass
    if mtime_ns is not None:
        try:
            return dt.date.fromtimestamp(mtime_ns / 1e9).isoformat(), "File modification time"
        except (TypeError, OverflowError, OSError, ValueError):
            pass
    return "", "Unknown date"


@dataclass(slots=True)
class Recording:
    path: str
    name: str
    folder: str
    day: str
    basis: str
    labels: tuple[str, ...]
    tribunals: set[str]
    status: str
    media_id: int | None
    search: str
    duration: float
    error: str
    kind: str = "Unknown"
    file_format: str = ""
    size_bytes: int | None = None
    mtime_ns: int | None = None


def load_recordings(conn, registry_path):
    sources = {path: (None, stamp, "Library only", 0, "") for path, stamp in
               conn.execute("SELECT path, mtime_ns FROM review_sources")}
    sizes, kinds = {}, {}
    hidden = {row[0] for row in conn.execute("SELECT path FROM review_pruned")} if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='review_pruned'").fetchone() else set()
    registry_error = ""
    if registry_path.is_file():
        try:
            registry = json.loads(registry_path.read_text(encoding="utf-8"))
            if not isinstance(registry, list):
                raise ValueError("Expected a list of recordings")
            for entry in registry:
                if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"]:
                    path = entry["path"]
                    if path in hidden and path not in sources:
                        continue
                    sources.setdefault(path, (None, entry.get("mtime_ns"), "Library only", 0, ""))
                    if isinstance(entry.get("size_bytes"), int):
                        sizes[path] = entry["size_bytes"]
        except (OSError, ValueError) as error:
            registry_error = str(error)
    for row in conn.execute("SELECT source_path, id, mtime_ns, status, duration, error, media_type, size_bytes FROM media"):
        kinds[row[0]], sizes[row[0]] = row[6], row[7]
        status = STATUS_NAMES.get(row[3], row[3])
        sources[row[0]] = row[1], row[2], status, row[4] or 0, row[5] or ""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='media_aliases'").fetchone():
        for path, media_id, stamp, status, duration, error, kind, size in conn.execute("""
            SELECT a.source_path, m.id, r.mtime_ns, m.status, m.duration, m.error, m.media_type, m.size_bytes
            FROM media_aliases a JOIN media m ON m.id=a.media_id AND m.sha256=a.sha256
            LEFT JOIN review_sources r ON r.path=a.source_path
        """):
            kinds[path], sizes[path] = kind, size
            sources[path] = media_id, stamp, STATUS_NAMES.get(status, status), duration or 0, error or ""
    dates = dict(conn.execute("SELECT path, day FROM review_dates"))
    labels = defaultdict(list)
    for path, label in conn.execute("SELECT path, label FROM review_labels ORDER BY label COLLATE NOCASE"):
        labels[path].append(label)
    records = []
    for raw, (media_id, stamp, status, duration, error) in sources.items():
        folder, name = os.path.split(raw)
        ext = os.path.splitext(name)[1].lower()
        file_format = ext[1:].upper() or "Unknown"
        kind = kinds.get(raw, "").lower()
        if kind not in {"video", "audio", "image"}:
            kind = ("video" if ext in VIDEO_EXTENSIONS else "image" if ext in IMAGE_EXTENSIONS
                    else "audio" if ext in MEDIA_EXTENSIONS else "unknown")
        size = sizes.get(raw)
        if size is None or stamp is None:
            try:
                info = os.stat(raw)
                size, stamp = info.st_size, info.st_mtime_ns if stamp is None else stamp
            except OSError:
                pass
        day, basis = recording_day(raw, folder, name, dates.get(raw), stamp)
        tags = tuple(labels.get(raw, ()))
        terms = " ".join((raw, *tags))
        tribunals = {s.upper() for s in TRIBUNAL.findall(terms)}
        search = " ".join((terms, day, status, kind, file_format)).casefold()
        records.append(Recording(raw, name, folder, day, basis, tags, tribunals,
                                 status, media_id, search, duration, error, kind.title(), file_format, size, stamp))
    records.sort(key=lambda row: row.path.casefold())
    return records, registry_error


class CatalogReader(QThread):
    def __init__(self, db_path, registry_path, parent):
        super().__init__(parent)
        self.db_path = db_path
        self.registry_path = registry_path
        self.snapshot = None
        self.error = ""

    def run(self):
        try:
            with closing(sqlite3.connect(self.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
                conn.execute("BEGIN")
                records, warning = load_recordings(conn, self.registry_path)
            folders = {row.folder for row in records}
            for folder in tuple(folders):
                parent = os.path.dirname(folder)
                while parent and parent not in folders:
                    folders.add(parent)
                    parent = os.path.dirname(parent)
            labels = {}
            for row in records:
                for name in row.labels:
                    labels.setdefault(name.strip().casefold(), name)
            self.snapshot = records, sorted(folders, key=str.casefold), sorted(labels.values(), key=str.casefold), warning
        except Exception as error:
            self.error = str(error)


def display_size(size):
    if size is None:
        return "—"
    amount = size
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{size} B" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024


def sort_recordings(rows, column, descending):
    field = SORT_FIELDS[column]
    def key(row):
        value = getattr(row, field)
        return value.casefold() if isinstance(value, str) else value
    if field == "size_bytes":
        known = [row for row in rows if row.size_bytes is not None]
        return sorted(known, key=key, reverse=descending) + [row for row in rows if row.size_bytes is None]
    return sorted(rows, key=key, reverse=descending)


@dataclass(frozen=True)
class GroupHeading:
    title: str
    count: int


def group_key(row, group):
    if group == "Size":
        if row.size_bytes is not None:
            for i, (limit, label) in enumerate(((2**20, "Under 1 MiB"), (10*2**20, "1 to <10 MiB"),
                                                (100*2**20, "10 to <100 MiB"), (2**30, "100 MiB to <1 GiB"))):
                if row.size_bytes < limit:
                    return i, label
            return 4, "1 GiB and over"
        return 5, "Unknown size"
    field = {"Type": "kind", "Format": "file_format", "Folder": "folder", "Date": "day", "Analysis": "status"}[group]
    title = getattr(row, field) or "Unknown"
    return title.casefold(), title


class LibraryModel(QAbstractTableModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []

    def record_at(self, index):
        if 0 <= index < len(self.rows) and isinstance(self.rows[index], Recording):
            return self.rows[index]
        return None

    def show_rows(self, rows, group="None"):
        if group != "None":
            groups = defaultdict(list)
            for row in rows:
                groups[group_key(row, group)].append(row)
            rows = []
            for (_, title), items in sorted(groups.items()):
                rows.append(GroupHeading(title, len(items)))
                rows.extend(items)
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(HEADERS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return HEADERS[section]
        return super().headerData(section, orientation, role)

    def flags(self, index):
        if index.isValid() and self.record_at(index.row()) is None:
            return Qt.ItemIsEnabled
        return super().flags(index)

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        if isinstance(row, GroupHeading):
            if role == Qt.DisplayRole:
                return {0: f"{row.count:,} {'item' if row.count == 1 else 'items'}", 1: row.title}.get(index.column())
            if role == Qt.FontRole:
                font = QFont()
                font.setBold(True)
                return font
            if role == Qt.ToolTipRole:
                return row.title
            return None
        if role == Qt.ToolTipRole:
            if index.column() == 3 and row.size_bytes is not None:
                return f"{row.size_bytes:,} bytes"
            labels = f"\nCase / collection   {', '.join(row.labels)}" if row.labels else ""
            return f"{row.path}\n{row.day or '—'} · {row.basis}{labels}" + (f"\n{row.error}" if row.error else "")
        if role == Qt.DisplayRole:
            return (row.day or "—", row.name, row.kind, display_size(row.size_bytes), row.file_format,
                    str(dt.timedelta(seconds=int(row.duration))) if row.duration else "—",
                    ", ".join(row.labels), row.folder, row.status)[index.column()]
        return None


def in_folder(row, folder):
    return not folder or row.folder == folder or row.folder.startswith(folder.rstrip(os.sep) + os.sep)

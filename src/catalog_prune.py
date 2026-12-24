"""Reconcile missing video paths without deleting media or derivative files."""
import datetime as dt
import errno
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from collections import Counter, defaultdict
from contextlib import closing

from catalog_schema import VIDEO_EXTENSIONS, init_db

MISSING = {errno.ENOENT, errno.ENOTDIR}


def unescape_mount(text):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), text)


class Volumes:
    def __init__(self):
        self.mounted, self.expected, self.devices = {}, {}, {}
        info = Path("/proc/self/mountinfo")
        if info.exists():
            for line in info.read_text().splitlines():
                fields = line.split()
                target = unescape_mount(fields[4])
                self.mounted[target] = fields[2]
                self.devices[target] = unescape_mount(fields[fields.index("-")+2])
        try:
            config = Path("/etc/fstab").read_text()
        except OSError:
            config = ""
        for line in config.splitlines():
            fields = line.split("#")[0].split()
            if len(fields) >= 3 and fields[1].startswith("/") and fields[1] != "/":
                self.expected[unescape_mount(fields[1])] = unescape_mount(fields[0])

    def state(self, raw):
        path = Path(raw)
        if not path.is_absolute():
            return "unavailable"
        try:
            st = path.stat()
        except OSError as error:
            if error.errno not in MISSING:
                return "unavailable"
        else:
            return "present" if stat.S_ISREG(st.st_mode) else "unavailable"
        try:
            actual = path.resolve(strict=False)
            for parent in (actual, *actual.parents, *path.parents):
                if str(parent) in self.expected and not self.expected_volume(parent):
                    return "unavailable"
            for base in (Path("/mnt"), Path("/run/media")/Path.home().name, Path("/Volumes"),
                         Path("/media")/Path.home().name, Path("/media")):
                if actual.is_relative_to(base):
                    rel = actual.relative_to(base)
                    if rel.parts:
                        volume = base / rel.parts[0]
                        if not any(self.is_mounted(p) for p in (volume, *actual.parents)
                                   if p == volume or p.is_relative_to(volume)):
                            return "unavailable"
                    break
            # A vanished parent outside a known volume could be a disconnected custom mount.
            if not actual.parent.is_dir() and not any(str(p) in self.mounted and str(p) not in
                    ("/", "/home", str(Path.home())) for p in actual.parents):
                return "unavailable"
        except (OSError, RuntimeError):
            return "unavailable"
        return "missing"

    def expected_volume(self, parent):
        if not self.is_mounted(parent):
            return False
        spec = self.expected[str(parent)]
        aliases = {"UUID=": "by-uuid", "PARTUUID=": "by-partuuid", "LABEL=": "by-label"}
        for prefix, directory in aliases.items():
            if spec.startswith(prefix):
                spec = str(Path("/dev/disk") / directory / spec.removeprefix(prefix).strip('"'))
                break
        device = self.devices.get(str(parent), "")
        if spec.startswith("/dev/") and device.startswith("/dev/"):
            try:
                return os.stat(spec).st_rdev == os.stat(device).st_rdev
            except OSError:
                return False
        return True

    def is_mounted(self, path):
        return str(path) in self.mounted or (not self.mounted and path.is_mount())


def verified_copy(raw, size, digest):
    try:
        path = Path(raw)
        before = path.stat()
        if before.st_size != size or not stat.S_ISREG(before.st_mode):
            return None
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                return None
        after = path.stat()
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) == (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            return after
    except OSError:
        pass
    return None


def snapshot_records(conn, derived, tables, pending, promotions):
    """Keep the affected catalog rows, including SQL-only transcripts, before removal."""
    directory = derived / "prune-history"
    directory.mkdir(mode=0o700, exist_ok=True)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ-")
    promoted = {old for old, _, _, _ in promotions}
    missing = set(pending)
    paths = missing | {new for _, new, _, _ in promotions}
    temp = None
    try:
        with tempfile.NamedTemporaryFile(prefix=stamp, suffix=".jsonl.gz.tmp", dir=directory,
                                         delete=False) as raw:
            temp = Path(raw.name)
            with gzip.open(raw, "wt", encoding="utf-8") as out:
                out.write(json.dumps({"snapshot": "Ophanim video catalog before cleanup", "version": 1,
                                      "promotions": [[old, new] for old, new, _, _ in promotions]}) + "\n")
                def save(table, key, value):
                    if table not in tables:
                        return
                    cursor = conn.execute(f"SELECT * FROM {table} WHERE {key}=?", (value,))
                    names = [field[0] for field in cursor.description]
                    for record in cursor:
                        out.write(json.dumps({table: dict(zip(names, record))}, ensure_ascii=False) + "\n")
                for _, _, media_id, _ in promotions:
                    save("media_aliases", "media_id", media_id)
                for path in sorted(paths):
                    out.write(json.dumps({"path": path, "missing": path in missing}, ensure_ascii=False) + "\n")
                    for table in ("review_sources", "review_labels", "review_dates", "review_bookmarks",
                                  "review_speakers"):
                        save(table, "path", path)
                    save("media_aliases", "source_path", path)
                    save("media", "source_path", path)
                    if path in promoted or "media" not in tables:
                        continue
                    row = conn.execute("SELECT id FROM media WHERE source_path=?", (path,)).fetchone()
                    if row:
                        for table in ("transcript", "transcript_words", "events"):
                            save(table, "media_id", row[0])
            raw.flush()
            os.fsync(raw.fileno())
        final = temp.with_suffix("")
        os.replace(temp, final)
        return final
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def reconcile(derived, *, only=None, dry=False, emit=print):
    db = derived / "catalog.sqlite3"
    registry = derived / "intake-sources.json"
    legacy = {}
    try:
        contents = registry.read_text(encoding="utf-8")
    except FileNotFoundError:
        contents = None
    if contents is not None:
        entries = json.loads(contents)
        if not isinstance(entries, list):
            raise ValueError("Expected a list in intake-sources.json")
        legacy = {e["path"]: e.get("sha256") for e in entries if isinstance(e, dict) and isinstance(e.get("path"), str)}
    counts = Counter(removed=0, promoted=0, deferred=0, restored=0)
    if db.is_file():
        mode = "ro" if dry else "rw"
        conn = sqlite3.connect(db.resolve().as_uri()+f"?mode={mode}", uri=True, timeout=15)
    elif legacy:
        conn = sqlite3.connect(":memory:") if dry else init_db(db)
    else:
        emit("No video catalog found.")
        return counts
    with closing(conn), conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN" if dry else "BEGIN IMMEDIATE")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        sources = {r[0] for r in conn.execute("SELECT path FROM review_sources")} if "review_sources" in tables else set()
        hidden = {r[0] for r in conn.execute("SELECT path FROM review_pruned")} if "review_pruned" in tables else set()
        media = {r[0]: r[1:] for r in conn.execute(
            "SELECT source_path,id,sha256,size_bytes,media_type FROM media")} if "media" in tables else {}
        aliases = dict(conn.execute("SELECT source_path,media_id FROM media_aliases")) if "media_aliases" in tables else {}
        types_by_id = {row[0]: row[3].lower() for row in media.values()}
        by_id, by_hash = defaultdict(list), defaultdict(list)
        for path, media_id in aliases.items():
            by_id[media_id].append(path)
        for path, digest in legacy.items():
            if isinstance(digest, str) and digest:
                by_hash[digest].append(path)
        volumes = Volumes()
        paths = set(media) | set(aliases) | sources | set(legacy)
        if only is not None:
            paths &= {str(only)}
        pending, promotions, reserved = [], [], set()
        for path in sorted(paths):
            row = media.get(path)
            kind = row[3].lower() if row else types_by_id.get(aliases.get(path))
            is_video = kind == "video" if kind in {"audio", "image", "video"} else Path(path).suffix.lower() in VIDEO_EXTENSIONS
            if not is_video:
                continue
            state = volumes.state(path)
            if path in hidden and path not in sources and path not in media and path not in aliases:
                if state == "present" and path in legacy:
                    counts["restored"] += 1
                    if not dry:
                        conn.execute("DELETE FROM review_pruned WHERE path=?", (path,))
                continue
            if state == "present":
                continue
            if state == "unavailable":
                counts["deferred"] += 1
                if only:
                    emit(f"Deferred unavailable location: {path}")
                continue
            if row:
                media_id, digest, size, _ = row
                candidates = sorted((set(by_id[media_id]) | set(by_hash[digest])) - {path})
                uncertain = False
                for candidate in candidates:
                    status = volumes.state(candidate)
                    if status == "missing":
                        continue
                    if status == "unavailable" or candidate in media or candidate in reserved or aliases.get(candidate, media_id) != media_id:
                        uncertain = True
                        continue
                    info = verified_copy(candidate, size, digest)
                    if info is None:
                        uncertain = True
                        continue
                    promotions.append((path, candidate, media_id, info))
                    reserved.add(candidate)
                    break
                else:
                    if uncertain:
                        counts["deferred"] += 1
                        if dry or only:
                            emit(f"Deferred; a possible copy could not be verified: {path}")
                        continue
            pending.append(path)

        if pending and not dry:
            archive = snapshot_records(conn, derived, tables, pending, promotions)
            emit(f"Saved affected index records to {archive}")
        for old, new, media_id, info in promotions:
            counts["promoted"] += 1
            if dry or only:
                emit(f"Promote verified copy: {old} -> {new}")
            if not dry:
                if "media_aliases" in tables:
                    conn.execute("DELETE FROM media_aliases WHERE source_path=?", (new,))
                    conn.execute("UPDATE media_aliases SET canonical_path=? WHERE media_id=?", (new, media_id))
                conn.execute("UPDATE media SET source_path=?,mtime_ns=? WHERE id=?", (new, info.st_mtime_ns, media_id))
                if "review_labels" in tables:
                    conn.execute("INSERT OR IGNORE INTO review_labels SELECT ?,label FROM review_labels WHERE path=?", (new, old))
                if "review_dates" in tables:
                    conn.execute("INSERT OR IGNORE INTO review_dates SELECT ?,day FROM review_dates WHERE path=?", (new, old))
        if pending and not dry:
            conn.execute("CREATE TABLE IF NOT EXISTS review_pruned (path TEXT PRIMARY KEY)")
        for path in pending:
            counts["removed"] += 1
            if dry or only:
                emit(f"Remove missing video path: {path}")
            if dry:
                continue
            if path in aliases:
                conn.execute("DELETE FROM media_aliases WHERE source_path=?", (path,))
            if path in media:
                conn.execute("DELETE FROM media WHERE source_path=?", (path,))
            if path in sources:
                conn.execute("DELETE FROM review_sources WHERE path=?", (path,))
            if path in legacy:
                conn.execute("INSERT OR IGNORE INTO review_pruned VALUES (?)", (path,))
        if pending and not dry:
            current = Volumes()
            if (current.mounted != volumes.mounted or any(current.state(p) != "missing" for p in pending)):
                raise OSError("Storage changed during cleanup. The transaction was rolled back. Run again.")
            for _, candidate, _, info in promotions:
                after = Path(candidate).stat()
                if (info.st_ino, info.st_dev, info.st_size, info.st_mtime_ns) != (
                        after.st_ino, after.st_dev, after.st_size, after.st_mtime_ns):
                    raise OSError("A verified copy changed during cleanup. Run again.")
    verb = "Dry run" if dry else "Video catalog"
    emit(f"{verb} · {counts['removed']} missing paths · {counts['promoted']} verified copies promoted"
         f" · {counts['deferred']} deferred · {counts['restored']} restored")
    return counts

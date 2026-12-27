"""Shared media catalog schema for review and analysis."""
import sqlite3
from pathlib import Path

from image_fingerprint import HEIF_EXTENSIONS

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".webm", ".mts", ".m2ts", ".ts", ".mpg", ".mpeg", ".ogv"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".aax", ".aif", ".aiff", ".amr"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"} | HEIF_EXTENSIONS
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS
LIBRARY_EXTENSIONS = MEDIA_EXTENSIONS | IMAGE_EXTENSIONS


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS media (
            id INTEGER PRIMARY KEY,
            source_path TEXT NOT NULL UNIQUE,
            sha256 TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            duration REAL NOT NULL DEFAULT 0,
            media_type TEXT NOT NULL,
            work_dir TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            error TEXT,
            indexed_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_media_sha256 ON media(sha256);
        CREATE TABLE IF NOT EXISTS media_aliases (
            source_path TEXT PRIMARY KEY,
            sha256 TEXT NOT NULL,
            media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
            canonical_path TEXT NOT NULL,
            added_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_media_aliases_sha256 ON media_aliases(sha256);
        CREATE TABLE IF NOT EXISTS transcript (
            id INTEGER PRIMARY KEY,
            media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
            start REAL NOT NULL,
            end REAL NOT NULL,
            text TEXT NOT NULL,
            confidence REAL,
            speaker TEXT,
            sentiment_label TEXT,
            sentiment_score REAL
        );
        CREATE INDEX IF NOT EXISTS idx_transcript_media_start ON transcript(media_id, start);
        CREATE TABLE IF NOT EXISTS transcript_words (
            id INTEGER PRIMARY KEY,
            media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
            segment_start REAL NOT NULL,
            start REAL NOT NULL,
            end REAL NOT NULL,
            word TEXT NOT NULL,
            probability REAL
        );
        CREATE INDEX IF NOT EXISTS idx_transcript_words_media_start
            ON transcript_words(media_id, start);
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY,
            media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE,
            start REAL NOT NULL,
            end REAL NOT NULL,
            kind TEXT NOT NULL,
            label TEXT NOT NULL,
            confidence REAL,
            metadata_json TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_events_media_start ON events(media_id, start);
        CREATE INDEX IF NOT EXISTS idx_events_kind_label ON events(kind, label);
        """
    )
    return conn


def init_review(conn):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS review_sources (
            path TEXT PRIMARY KEY, mtime_ns INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS review_pruned (path TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS review_exports (
            path TEXT NOT NULL, size_bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            output_path TEXT NOT NULL, output_size INTEGER NOT NULL, output_mtime_ns INTEGER NOT NULL,
            PRIMARY KEY(path, size_bytes, mtime_ns, output_path)
        );
        CREATE TABLE IF NOT EXISTS review_dates (
            path TEXT PRIMARY KEY, day TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS review_labels (
            path TEXT NOT NULL, label TEXT NOT NULL COLLATE NOCASE,
            PRIMARY KEY(path, label)
        );
        CREATE TABLE IF NOT EXISTS review_feedback (
            scope TEXT NOT NULL, path TEXT NOT NULL, size_bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            rating TEXT NOT NULL, impact TEXT NOT NULL, note TEXT NOT NULL, position_ms INTEGER,
            reviewed_day TEXT NOT NULL, revision TEXT NOT NULL,
            PRIMARY KEY(scope, path, size_bytes, mtime_ns)
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS review_focus (
            scope TEXT PRIMARY KEY, aliases TEXT NOT NULL, topics TEXT NOT NULL,
            learning INTEGER NOT NULL, goal INTEGER NOT NULL, revision TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS review_speakers (
            path TEXT NOT NULL, size_bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            review_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(path, size_bytes, mtime_ns)
        );
        CREATE TABLE IF NOT EXISTS review_speaker_history (
            path TEXT NOT NULL, size_bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            revision INTEGER NOT NULL, edits TEXT NOT NULL,
            PRIMARY KEY(path, size_bytes, mtime_ns),
            FOREIGN KEY(path, size_bytes, mtime_ns)
                REFERENCES review_speakers(path, size_bytes, mtime_ns) ON DELETE CASCADE
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS review_voice_cache (
            path TEXT NOT NULL, size_bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            model TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
            embedding BLOB NOT NULL,
            PRIMARY KEY(path, size_bytes, mtime_ns, model, start_ms, end_ms),
            FOREIGN KEY(path, size_bytes, mtime_ns)
                REFERENCES review_speakers(path, size_bytes, mtime_ns) ON DELETE CASCADE
        ) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS review_bookmarks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            position_us INTEGER NOT NULL CHECK(position_us >= 0),
            title TEXT NOT NULL CHECK(length(trim(title)) > 0),
            note TEXT NOT NULL DEFAULT '',
            in_events INTEGER NOT NULL DEFAULT 1 CHECK(in_events IN (0, 1)),
            revision INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(path, size_bytes, mtime_ns, position_us)
        );
    """)

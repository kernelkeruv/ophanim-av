"""Persistent owner workspace. Originals are immutable, results belong to a case."""
from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import sqlite3
import tempfile
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path

from catalog_schema import AUDIO_EXTENSIONS, IMAGE_EXTENSIONS, VIDEO_EXTENSIONS
from cloud_media import safe_export_path


MAX_FILE = 2 * 1024**3
KINDS = {ext: kind for kind, group in (("image", IMAGE_EXTENSIONS), ("audio", AUDIO_EXTENSIONS),
                                        ("video", VIDEO_EXTENSIONS)) for ext in group}


# Only inspection can populate technical media properties. Optional stages own
# their summaries and cannot rewrite the source recording's duration or tags.
STAGE_FIELDS = {
    "inspect": {"codec", "duration", "width", "height", "Frame rate", "Inspection", "captured",
                "Audio", "waveform", "Sample peak", "Mean brightness", "Preview pHash", "Inspect events"},
    "context": {"Scene changes", "Motion intervals", "Context events", "Context coverage"},
    "speech": {"Language", "Speech segments", "Speech events", "Speech coverage"},
    "objects": {"Frames checked", "Object classes", "Objects events", "Objects coverage"},
}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def new_id():
    return secrets.token_hex(12)


class Problem(Exception):
    """An error safe to display to the owner."""
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def text(value, description, limit, *, optional=False):
    if (not isinstance(value, str) or len(value) > limit or (not optional and not value.strip())
            or any(ord(c) < 32 and c not in "\t\n\r" or ord(c) == 127 for c in value)):
        raise Problem(f"Enter a valid {description} (up to {limit} characters).")
    try:
        value.encode()
    except UnicodeError:
        raise Problem(f"Invalid characters in {description}.") from None
    return value.strip()


def _one(db, statement, *args):
    row = db.execute(statement, args).fetchone()
    if row is None:
        raise Problem("Record not found.", 404)
    return dict(row)


def _audit(db, case_id, action, detail, evidence_id=None):
    db.execute("INSERT INTO audit(case_id,created,action,detail,evidence_id) VALUES(?,?,?,?,?)",
               (case_id, now(), action, detail, evidence_id))


def _matches(path, digest):
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest() == digest
    except OSError:
        return False


class Store:
    def __init__(self, data: Path):
        self.data = data.expanduser().resolve()
        if self.data.is_relative_to(Path(__file__).resolve().parents[1]):
            raise RuntimeError("Choose a private lab directory outside the source tree.")
        self.data.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.originals = self.data / "originals"
        self.previews = self.data / "previews"
        for folder in (self.originals, self.previews):
            folder.mkdir(mode=0o700, exist_ok=True)
            if folder.is_symlink() or not folder.is_dir():
                raise RuntimeError("The lab needs private local storage.")
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS cases(
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, reference TEXT NOT NULL, created TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS evidence(
                    id TEXT PRIMARY KEY, case_id TEXT NOT NULL REFERENCES cases(id), name TEXT NOT NULL,
                    kind TEXT NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL, ext TEXT NOT NULL,
                    source TEXT NOT NULL, created TEXT NOT NULL, metadata TEXT NOT NULL DEFAULT '{}',
                    events TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'queued',
                    error TEXT NOT NULL DEFAULT '', UNIQUE(case_id,sha256));
                CREATE INDEX IF NOT EXISTS by_digest ON evidence(sha256);
                CREATE TABLE IF NOT EXISTS provenance(
                    evidence_id TEXT NOT NULL REFERENCES evidence(id), created TEXT NOT NULL,
                    source TEXT NOT NULL, details TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS results(
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id), completed TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS reviews(
                    id TEXT PRIMARY KEY, evidence_id TEXT NOT NULL REFERENCES evidence(id),
                    provider TEXT NOT NULL, model TEXT NOT NULL, resource TEXT NOT NULL,
                    created TEXT NOT NULL, completed TEXT, time REAL NOT NULL, prompt TEXT NOT NULL,
                    jpeg_sha256 TEXT, answer TEXT, error TEXT);
                CREATE INDEX IF NOT EXISTS reviews_by_file ON reviews(evidence_id);
                CREATE TABLE IF NOT EXISTS notes(
                    id TEXT PRIMARY KEY, evidence_id TEXT NOT NULL REFERENCES evidence(id),
                    time REAL NOT NULL, text TEXT NOT NULL, created TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS audit(
                    case_id TEXT REFERENCES cases(id), created TEXT NOT NULL, action TEXT NOT NULL,
                    detail TEXT NOT NULL, evidence_id TEXT REFERENCES evidence(id));
                CREATE TABLE IF NOT EXISTS devices(
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, token_hash TEXT UNIQUE, last_seen TEXT);
                CREATE TABLE IF NOT EXISTS shares(
                    device_id TEXT NOT NULL REFERENCES devices(id),
                    evidence_id TEXT NOT NULL REFERENCES evidence(id), PRIMARY KEY(device_id,evidence_id));
                CREATE TABLE IF NOT EXISTS jobs(
                    id TEXT PRIMARY KEY, evidence_id TEXT NOT NULL REFERENCES evidence(id), stage TEXT NOT NULL,
                    device_id TEXT REFERENCES devices(id), status TEXT NOT NULL DEFAULT 'queued',
                    created TEXT NOT NULL, error TEXT NOT NULL DEFAULT '');
                CREATE INDEX IF NOT EXISTS pending ON jobs(device_id,status);
                CREATE TABLE IF NOT EXISTS claims(
                    job_id TEXT PRIMARY KEY REFERENCES jobs(id), expires INTEGER NOT NULL);
            """)

    @contextmanager
    def db(self, write=False):
        with closing(sqlite3.connect(self.data / "lab.sqlite3", timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def create_case(self, title, reference=""):
        case_id = new_id()
        title = text(title, "case title", 140)
        reference = text(reference, "case reference", 80, optional=True)
        with self.db(write=True) as db:
            db.execute("INSERT INTO cases VALUES(?,?,?,?)", (case_id, title, reference, now()))
            _audit(db, case_id, "Case created", title)
        return case_id

    def get(self, evidence_id):
        with self.db() as db:
            return _one(db, "SELECT * FROM evidence WHERE id=?", evidence_id)

    def original(self, item):
        return self.originals / (item["sha256"] + item["ext"])

    def preview(self, item):
        return self.previews / (item["id"] + ".jpg")

    def ingest(self, case_id, name, stream=None, source="Upload", *, open_stream=None,
               device_id=None, expected_size=None, expected_sha=None, provenance=None):
        name = text(name, "filename", 1024).replace("\\", "/").split("/")[-1]
        name = text(name, "filename", 255)
        ext = Path(name).suffix.lower()
        source = text(source, "source", 255)
        if not safe_export_path(name):
            raise Problem("Choose a supported media file with a plain filename.")
        if ext not in KINDS:
            raise Problem("Choose a supported photo, video or audio recording.", 415)
        if expected_size is not None and not 0 < expected_size <= MAX_FILE:
            raise Problem("Choose a nonempty file of up to 2 GiB.", 413)
        with self.db() as db:
            _one(db, "SELECT id FROM cases WHERE id=?", case_id)
        digest = hashlib.sha256()
        with tempfile.NamedTemporaryFile(dir=self.originals, delete_on_close=False) as temp:
            # Finish the remote transfer (including checking its exit code) before publication.
            with open_stream() if open_stream else nullcontext(stream) as reader:
                while chunk := reader.read(1024 * 1024):
                    if temp.tell() + len(chunk) > MAX_FILE:
                        raise Problem("The file exceeds the 2 GiB import limit.", 413)
                    digest.update(chunk)
                    temp.write(chunk)
            size = temp.tell()
            if not size:
                raise Problem("The selected media file is empty.")
            sha = digest.hexdigest()
            if ((expected_size is not None and size != expected_size)
                    or (expected_sha is not None and expected_sha != sha)):
                raise Problem("The uploaded bytes do not match the source. Please retry.", 422)
            temp.flush()
            os.fsync(temp.fileno())
            temp.close()
            with self.db(write=True) as db:
                if device_id:
                    self._device(db, device_id)
                duplicate = db.execute("SELECT id,ext FROM evidence WHERE case_id=? AND sha256=?",
                                       (case_id, sha)).fetchone()
                target = self.originals / (sha + (duplicate["ext"] if duplicate else ext))
                try:
                    os.link(temp.name, target)
                except FileExistsError:
                    if not _matches(target, sha):
                        raise Problem("The stored original failed verification. Check the library.", 409)
                item_id = duplicate["id"] if duplicate else new_id()
                if not duplicate:
                    db.execute("""INSERT INTO evidence(id,case_id,name,kind,size,sha256,ext,source,created)
                                  VALUES(?,?,?,?,?,?,?,?,?)""",
                               (item_id, case_id, name, KINDS[ext], size, sha, ext, source, now()))
                if provenance:
                    db.execute("INSERT INTO provenance VALUES(?,?,?,?)",
                               (item_id, now(), source, json.dumps(provenance)))
                if duplicate:
                    _audit(db, case_id, "Duplicate skipped", f"{name} · {source}", item_id)
                    return {"id": item_id, "duplicate": True}
                _audit(db, case_id, "Original imported", f"{name} · {source}", item_id)
                if device_id:
                    db.execute("INSERT INTO shares VALUES(?,?)", (device_id, item_id))
                self._queue(db, item_id, "inspect", None)
        return {"id": item_id, "duplicate": False}

    def verify(self, evidence_id):
        item = self.get(evidence_id)
        valid = _matches(self.original(item), item["sha256"])
        with self.db(write=True) as db:
            _audit(db, item["case_id"], "SHA-256 verified" if valid else "Verification failed",
                   item["name"], evidence_id)
        return valid

    def add_note(self, evidence_id, body, time=0):
        body = text(body, "note", 8000)
        if type(time) not in (float, int) or not 0 <= time <= 1e9 or not math.isfinite(time):
            raise Problem("Choose a nonnegative time in seconds.")
        note_id = new_id()
        with self.db(write=True) as db:
            item = _one(db, "SELECT case_id,name FROM evidence WHERE id=?", evidence_id)
            db.execute("INSERT INTO notes VALUES(?,?,?,?,?)", (note_id, evidence_id, time, body, now()))
            _audit(db, item["case_id"], "Note added", item["name"], evidence_id)
        return note_id

    @staticmethod
    def _device(db, device_id):
        text(device_id, "device ID", 24)
        return _one(db, "SELECT id,name FROM devices WHERE id=? AND token_hash IS NOT NULL", device_id)

    def pair(self, name):
        name = text(name, "device name", 90)
        token, device_id = secrets.token_urlsafe(32), new_id()
        with self.db(write=True) as db:
            db.execute("INSERT INTO devices(id,name,token_hash) VALUES(?,?,?)",
                       (device_id, name, hashlib.sha256(token.encode()).hexdigest()))
            _audit(db, None, "Device paired", name)
        return {"id": device_id, "token": token}

    def authenticate(self, token):
        with self.db(write=True) as db:
            device = db.execute("""UPDATE devices SET last_seen=? WHERE token_hash=?
                                   RETURNING id,name""",
                                (now(), hashlib.sha256(token.encode()).hexdigest())).fetchone()
            if device is None:
                raise Problem("Invalid device credentials.", 401)
            self._expire(db)
            return dict(device)

    def revoke(self, device_id):
        with self.db(write=True) as db:
            device = self._device(db, device_id)
            db.execute("UPDATE devices SET token_hash=NULL WHERE id=?", (device_id,))
            db.execute("DELETE FROM shares WHERE device_id=?", (device_id,))
            unfinished = db.execute("""SELECT * FROM jobs WHERE device_id=?
                                       AND status IN ('queued','running')""", (device_id,)).fetchall()
            for job in unfinished:
                self._finish(db, job, None, "Device revoked.")
            _audit(db, None, "Device revoked", device["name"])

    def share(self, evidence_id, device_id, grant=True):
        with self.db(write=True) as db:
            device = self._device(db, device_id)
            item = _one(db, "SELECT case_id,name FROM evidence WHERE id=?", evidence_id)
            if grant:
                db.execute("INSERT OR IGNORE INTO shares VALUES(?,?)", (device_id, evidence_id))
            else:
                db.execute("DELETE FROM shares WHERE device_id=? AND evidence_id=?", (device_id, evidence_id))
            _audit(db, item["case_id"], "File shared" if grant else "Share removed",
                   f"{item['name']} · {device['name']}", evidence_id)

    def download(self, evidence_id, device_id=None):
        with self.db(write=True) as db:
            actor = "Owner"
            if device_id is not None:
                actor = self._device(db, device_id)["name"]
                if not db.execute("""SELECT 1 FROM shares WHERE evidence_id=? AND device_id=?
                                     UNION ALL SELECT 1 FROM jobs JOIN claims ON jobs.id=claims.job_id
                                     WHERE evidence_id=? AND device_id=? AND expires>unixepoch()""",
                                  (evidence_id, device_id, evidence_id, device_id)).fetchone():
                    raise Problem("This original is not shared with the device.", 403)
            item = _one(db, "SELECT * FROM evidence WHERE id=?", evidence_id)
            _audit(db, item["case_id"], "Original requested", f"{item['name']} · {actor}", evidence_id)
            return item

    def _queue(self, db, evidence_id, stage, device_id):
        item = _one(db, "SELECT name,case_id,kind FROM evidence WHERE id=?", evidence_id)
        compatible = {"video": ("context", "speech", "objects"), "image": ("objects",), "audio": ("speech",)}
        if stage != "inspect" and stage not in compatible[item["kind"]]:
            raise Problem("Choose an analysis supported by this type of media.")
        target = "Lab" if device_id is None else self._device(db, device_id)["name"]
        if db.execute("""SELECT 1 FROM jobs WHERE evidence_id=? AND stage=?
                         AND status IN ('queued','running')""", (evidence_id, stage)).fetchone():
            raise Problem("This analysis is already in progress.", 409)
        job_id = new_id()
        db.execute("INSERT INTO jobs(id,evidence_id,stage,device_id,created) VALUES(?,?,?,?,?)",
                   (job_id, evidence_id, stage, device_id, now()))
        db.execute("UPDATE evidence SET status='queued', error='' WHERE id=? AND status!='running'", (evidence_id,))
        _audit(db, item["case_id"], "Analysis queued", f"{item['name']} · {stage} · {target}", evidence_id)
        return job_id

    def enqueue(self, evidence_id, stage, device_id=None):
        with self.db(write=True) as db:
            self._expire(db)
            return self._queue(db, evidence_id, stage, device_id)

    def _expire(self, db):
        """Limit access to a claimed original even if its worker disappears."""
        overdue = db.execute("""SELECT j.* FROM jobs j LEFT JOIN claims c ON j.id=c.job_id
                                WHERE j.status='running' AND j.device_id IS NOT NULL
                                AND (c.expires IS NULL OR c.expires<=unixepoch())""").fetchall()
        for job in overdue:
            self._finish(db, job, None, "The device did not finish within two hours. Queue the analysis again.")

    def recover(self):
        """Only cloud tasks belong to the server process. A paired worker may still be running."""
        with self.db(write=True) as db:
            db.execute("UPDATE jobs SET status='queued' WHERE device_id IS NULL AND status='running'")
            db.execute("""UPDATE evidence SET status='queued' WHERE status='running'
                          AND NOT EXISTS (SELECT 1 FROM jobs WHERE evidence_id=evidence.id AND status='running')""")

    def claim(self, device_id=None):
        with self.db(write=True) as db:
            self._expire(db)
            if device_id is not None:
                self._device(db, device_id)
            row = db.execute("""SELECT j.id,j.stage,j.evidence_id,e.name,e.sha256,e.case_id FROM jobs j
                                JOIN evidence e ON e.id=j.evidence_id
                                WHERE j.device_id IS ? AND j.status='queued' ORDER BY j.rowid LIMIT 1""",
                             (device_id,)).fetchone()
            if row is None:
                return None
            job = dict(row)
            db.execute("UPDATE jobs SET status='running' WHERE id=?", (job["id"],))
            if device_id is not None:
                db.execute("INSERT INTO claims VALUES(?,unixepoch()+7200)", (job["id"],))
            db.execute("UPDATE evidence SET status='running' WHERE id=?", (job["evidence_id"],))
            _audit(db, job.pop("case_id"), "Analysis started", f"{job['name']} · {job['stage']}", job["evidence_id"])
            return job

    def finish(self, job_id, device_id, *, result=None, error=None):
        if (result is None) == (error is None):
            raise Problem("Provide a result or an error.")
        if error is not None:
            error = text(error, "failure message", 1000)
        if result is not None:
            validate_result(result)
        with self.db(write=True) as db:
            if device_id is not None:
                self._device(db, device_id)
            job = _one(db, "SELECT * FROM jobs WHERE id=? AND device_id IS ?", job_id, device_id)
            if job["status"] != "running":
                raise Problem("This job is not running.", 409)
            if result and device_id and not result["metadata"].keys() <= STAGE_FIELDS[job["stage"]]:
                raise Problem("Unexpected metadata for this stage.")
            self._finish(db, job, result, error)

    @staticmethod
    def _finish(db, job, result, error):
        eid = job["evidence_id"]
        item = _one(db, "SELECT * FROM evidence WHERE id=?", eid)
        outcome = "failed" if error else "ready"
        if result:
            metadata, events = json.loads(item["metadata"]), json.loads(item["events"])
            # Retain every successful result in the exported record, even on reruns.
            db.execute("INSERT INTO results VALUES(?,?,?)", (job["id"], now(), json.dumps(result)))
            for key in STAGE_FIELDS[job["stage"]]:
                metadata.pop(key, None)
            if job["stage"] == "inspect" and job["device_id"] is None:
                metadata.pop("Preview unavailable", None)
            metadata.update(result["metadata"])
            events[job["stage"]] = result["events"]
            db.execute("UPDATE evidence SET metadata=?,events=? WHERE id=?",
                       (json.dumps(metadata), json.dumps(events), eid))
        db.execute("UPDATE jobs SET status=?,error=? WHERE id=?", (outcome, error or "", job["id"]))
        db.execute("DELETE FROM claims WHERE job_id=?", (job["id"],))
        active = db.execute("""SELECT status FROM jobs WHERE evidence_id=? AND status IN ('running','queued')
                               ORDER BY status DESC LIMIT 1""", (eid,)).fetchone()
        db.execute("UPDATE evidence SET status=?,error=? WHERE id=?",
                   (active["status"] if active else outcome, error or "", eid))
        _audit(db, item["case_id"], "Analysis failed" if error else "Analysis finished",
               f"{item['name']} · {job['stage']}", eid)

    def begin_review(self, eid, descriptor, at, prompt, jpeg_hash):
        """Record the proposed disclosure before the outbound call, excluding credentials."""
        review = new_id()
        with self.db(write=True) as db:
            item = _one(db, "SELECT case_id,name FROM evidence WHERE id=?", eid)
            db.execute("""INSERT INTO reviews(id,evidence_id,provider,model,resource,created,time,prompt,jpeg_sha256)
                          VALUES(?,?,?,?,?,?,?,?,?)""",
                       (review, eid, descriptor["provider"], descriptor["model"], descriptor["resource"],
                        now(), at, prompt, jpeg_hash))
            transfer = "text and one JPEG" if jpeg_hash else "text only"
            _audit(db, item["case_id"], "AI request approved",
                   f"{item['name']} · {descriptor['provider']} / {descriptor['model']} · {transfer}", eid)
        return review

    def end_review(self, review, answer=None, error=None):
        with self.db(write=True) as db:
            row = _one(db, """SELECT r.evidence_id,r.provider,r.model,e.case_id,e.name FROM reviews r
                              JOIN evidence e ON e.id=r.evidence_id WHERE r.id=? AND r.completed IS NULL""", review)
            db.execute("UPDATE reviews SET completed=?,answer=?,error=? WHERE id=?", (now(), answer, error, review))
            _audit(db, row["case_id"], "AI request failed" if error else "AI response received",
                   f"{row['name']} · {row['provider']} / {row['model']}", row["evidence_id"])

    def interrupt_reviews(self):
        # A request may have reached a paid provider. Never replay it on startup.
        with self.db() as db:
            pending = db.execute("SELECT id FROM reviews WHERE completed IS NULL").fetchall()
        for row in pending:
            self.end_review(row["id"], error="Server interrupted. Provider status unknown. No automatic retry.")

    def cases(self):
        with self.db() as db:
            return [dict(row) for row in db.execute("SELECT id,title,reference FROM cases ORDER BY rowid DESC")]

    def snapshot(self, case_id=None, *, manifest=False):
        """Read a consistent case snapshot. Exports never contain other cases or access credentials."""
        with self.db() as db:
            db.execute("BEGIN")

            def rows(sql, *args):
                return [dict(row) for row in db.execute(sql, args)]

            cases = rows("""SELECT c.id,c.title,c.reference,c.created,count(e.id) AS count FROM cases c
                            LEFT JOIN evidence e ON e.case_id=c.id GROUP BY c.id ORDER BY c.rowid DESC""")
            if case_id is None:
                case_id = cases[0]["id"] if cases else None
            elif not any(case["id"] == case_id for case in cases):
                raise Problem("Case not found.", 404)
            items = rows("""SELECT id,name,kind,size,sha256,source,created,metadata,events,status,error
                            FROM evidence WHERE case_id=? ORDER BY rowid DESC""", case_id)
            catalog = {item["id"]: item for item in items}
            for item in items:
                item["metadata"] = json.loads(item["metadata"])
                events = json.loads(item["events"])
                item["events"] = sorted(({**event, "stage": stage} for stage, group in events.items()
                                         for event in group), key=lambda event: event["time"])
                item["notes"] = []
                item["reviews"] = []
                item["provenance"] = []
                if not manifest:
                    item["shared_with"] = []
            for review in rows("""SELECT r.* FROM reviews r JOIN evidence e ON e.id=r.evidence_id
                                  WHERE e.case_id=? ORDER BY r.rowid DESC""", case_id):
                catalog[review.pop("evidence_id")]["reviews"].append(review)
            for source in rows("""SELECT p.* FROM provenance p JOIN evidence e ON e.id=p.evidence_id
                                  WHERE e.case_id=? ORDER BY p.rowid""", case_id):
                source["details"] = json.loads(source["details"])
                catalog[source.pop("evidence_id")]["provenance"].append(source)
            for note in rows("""SELECT n.* FROM notes n JOIN evidence e ON e.id=n.evidence_id
                                WHERE e.case_id=? ORDER BY n.rowid DESC""", case_id):
                catalog[note.pop("evidence_id")]["notes"].append(note)
            jobs = rows("""SELECT j.* FROM jobs j JOIN evidence e ON e.id=j.evidence_id
                           WHERE e.case_id=? ORDER BY j.rowid DESC""", case_id)
            audit = rows("""SELECT created,action,detail,evidence_id FROM audit
                            WHERE case_id=? OR (? AND case_id IS NULL) ORDER BY rowid DESC""", case_id, not manifest)
            state = dict(evidence=items, jobs=jobs, audit=audit)
            if manifest:
                by_job = {job["id"]: job for job in jobs}
                for row in rows("""SELECT r.* FROM results r JOIN jobs j ON r.job_id=j.id
                                   JOIN evidence e ON e.id=j.evidence_id WHERE e.case_id=?""", case_id):
                    job = by_job[row["job_id"]]
                    job["completed"] = row["completed"]
                    job["result"] = json.loads(row["payload"])
                return dict(case=next(case for case in cases if case["id"] == case_id), exported=now(), **state)
            for share in rows("""SELECT s.* FROM shares s JOIN evidence e ON e.id=s.evidence_id
                                 WHERE e.case_id=?""", case_id):
                catalog[share["evidence_id"]]["shared_with"].append(share["device_id"])
            devices = rows("SELECT id,name,last_seen FROM devices WHERE token_hash IS NOT NULL ORDER BY rowid DESC")
            return dict(cases=cases, case_id=case_id, devices=devices, **state)


def validate_result(result):
    """Accept a small structured result from the worker, never paths or executable artifacts."""
    if (not isinstance(result, dict) or set(result) != {"metadata", "events"}
            or not isinstance(result.get("metadata"), dict)):
        raise Problem("Analysis metadata must be an object.")
    metadata, events = result["metadata"], result.get("events")
    if not isinstance(events, list) or len(events) > 500 or len(metadata) > 128:
        raise Problem("Invalid result size.")

    def finite(value):
        return type(value) in (int, float) and -1e15 <= value <= 1e15

    for key, value in metadata.items():
        text(key, "metadata key", 64)
        if key == "waveform":
            if not isinstance(value, list) or len(value) > 256 or not all(finite(v) and 0 <= v <= 1 for v in value):
                raise Problem("Invalid waveform.")
        elif key in {"width", "height", "duration"}:
            if not finite(value) or value < 0:
                raise Problem("Invalid dimensions or duration.")
        elif isinstance(value, str) or key in {"Audio", "captured", "codec", "Frame rate"}:
            text(value, "metadata value", 512, optional=True)
        elif value is not None and not isinstance(value, bool) and not finite(value):
            raise Problem("Invalid metadata value.")
    for event in events:
        if not isinstance(event, dict) or not finite(event.get("time")) or event["time"] < 0:
            raise Problem("Invalid event time.")
        text(event.get("label"), "event label", 64)
        text(event.get("detail"), "event details", 800, optional=True)
        if set(event) != {"time", "label", "detail"}:
            raise Problem("Unexpected event fields.")

"""Local library search and example-based review. Suggestions never write user decisions."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date
from itertools import groupby
from math import log, sqrt
from pathlib import Path
import re
import uuid

from review_bookmarks import source_key
from speaker_review import decode_review

RATINGS = {"excellent": "Excellent", "useful": "Useful", "limited": "Low value", "unsure": "Needs context"}
IMPACT = {"unknown": "Undecided", "supports": "Supports me", "concern": "Could hurt me",
          "mixed": "Cuts both ways", "neutral": "Neutral"}


@dataclass(frozen=True, slots=True)
class Decision:
    rating: str
    impact: str = "unknown"
    note: str = ""
    position: int | None = None
    day: str = ""
    revision: str = ""


@dataclass(frozen=True)
class Focus:
    aliases: str = ""
    topics: str = ""
    learning: bool = True
    goal: int = 10
    revision: str = ""

    @property
    def phrases(self):
        return tuple(dict.fromkeys(t.strip().casefold() for t in
                                   (self.aliases + "," + self.topics).split(",") if t.strip()))


def key(row):
    return row.path, row.size_bytes, row.mtime_ns


def belongs(row, scope):
    return not scope or any(t.strip().casefold() == scope for t in row.labels)


def _changed():
    raise ValueError("This review has changed. Refresh the map before saving.")


def _check_scope(conn, scope, row):
    if not belongs(row, scope) or (scope and scope not in {
            name.strip().casefold() for (name,) in conn.execute(
                "SELECT label FROM review_labels WHERE path=?", (row.path,))}):
        raise ValueError("The recording is no longer in this collection. Refresh the map.")


def load_scope(conn, scope, rows):
    saved = conn.execute("SELECT aliases,topics,learning,goal,revision FROM review_focus WHERE scope=?",
                         (scope,)).fetchone()
    decisions = {}
    for path, size, stamp, *values in conn.execute("""
            SELECT path,size_bytes,mtime_ns,rating,impact,note,position_ms,reviewed_day,revision
            FROM review_feedback WHERE scope=?""", (scope,)):
        row = rows.get(path)
        if row and key(row) == (path, size, stamp) and belongs(row, scope):
            decisions[path] = Decision(*values)
    return Focus(*saved) if saved else Focus(), decisions


def save_focus(conn, scope, focus):
    if not 1 <= focus.goal <= 500:
        raise ValueError("Choose a daily goal between 1 and 500.")
    new = replace(focus, revision=uuid.uuid4().hex)
    with conn:
        vals = (new.aliases, new.topics, int(new.learning), new.goal, new.revision, scope)
        if focus.revision:
            result = conn.execute("""UPDATE review_focus SET aliases=?,topics=?,learning=?,goal=?,revision=?
                                     WHERE scope=? AND revision=?""", (*vals, focus.revision))
        else:
            result = conn.execute("""INSERT OR IGNORE INTO review_focus(aliases,topics,learning,goal,revision,scope)
                                     VALUES(?,?,?,?,?,?)""", vals)
        if not result.rowcount:
            _changed()
    return new


def save_decision(conn, scope, row, before, new):
    if key(row) != source_key(Path(row.path)):
        raise ValueError("The source changed. Refresh or re-index it before reviewing this copy.")
    if new:
        if new.rating not in RATINGS or new.impact not in IMPACT:
            raise ValueError("Choose a rating and an impact.")
        if new.position is not None and (new.position < 0 or row.kind == "Image"
                                        or row.duration and new.position > round(row.duration * 1000) + 1):
            raise ValueError("Choose a time within this recording.")
        new = replace(new, day=new.day or date.today().isoformat(), revision=uuid.uuid4().hex)
    identity = (scope, *key(row))
    with conn:
        _check_scope(conn, scope, row)
        if before:
            deleted = conn.execute("""DELETE FROM review_feedback WHERE scope=? AND path=? AND size_bytes=?
                                    AND mtime_ns=? AND revision=?""", (*identity, before.revision))
            if not deleted.rowcount:
                _changed()
        if new:
            added = conn.execute("""INSERT OR IGNORE INTO review_feedback
                (scope,path,size_bytes,mtime_ns,rating,impact,note,position_ms,reviewed_day,revision)
                VALUES(?,?,?,?,?,?,?,?,?,?)""", (*identity, new.rating, new.impact, new.note, new.position,
                                                 new.day, new.revision))
            if not added.rowcount:
                _changed()
    return new


@dataclass(frozen=True, slots=True)
class Cue:
    ms: int
    kind: str
    text: str


@dataclass(frozen=True, slots=True)
class Hint:
    rating: str
    impact: str
    examples: tuple
    terms: tuple


# Ignore generic camera names and common conversation words. Terms are never identity matches.
SKIP = set("""the and for but how are you your this that was were have has just what they why with one
there from she him his her our when can would should did not who about their been yeah yes like okay
well think all here know right then want some going out get now really also into could had them what
this xxx recording new audio video image file camera photo img mov dsc copy screenshot unknown
object detection compensated motion scene change sound possible""".split())
TOKEN = re.compile(r"[^\W_]{3,}", re.UNICODE)


def terms(text):
    return (word for word in TOKEN.findall(text.casefold())
            if word not in SKIP and not word.isdecimal() and len(word) < 40)


def phrase_pattern(texts):
    if not texts:
        return None
    return re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, texts)) + r")(?!\w)", re.IGNORECASE)


class Guide:
    """A read-only, in-memory snapshot. Keep speech shared by aliases unless corrected locally."""

    def __init__(self):
        self.media = {}
        self.extra = {}
        self.edited = {}
        self.hashes = {}
        self.text = {}
        self.vectors = {}
        self.postings = defaultdict(list)
        self._links = {}
        self._cached_pairs = 0

    def cues(self, row):
        yield from self.extra.get(row.path, ())
        yield from self.edited.get(row.path, self.media.get(row.media_id, ()))

    def _content(self, row):
        if row.path in self.edited:
            return self.text[row.path]
        return self.text.get(row.media_id, "")

    def searchable(self, row):
        extra = " ".join(c.text for c in self.extra.get(row.path, ())).casefold()
        return row.search, extra, self._content(row)

    def mentions(self, rows, focus, checkpoint=lambda: None):
        phrases = focus.phrases
        match = phrase_pattern(phrases)
        found = {}
        if match:
            for i, r in enumerate(rows):
                if not i % 256:
                    checkpoint()
                _, extra, content = self.searchable(r)
                # Folder names often include the computer account name on every file.
                for text in (extra, content, r.name.casefold()):
                    if any(t in text for t in phrases) and (hit := match.search(text)):
                        found[r.path] = hit.group().casefold()
                        break
        return found

    def search(self, row, words, decision):
        if not words:
            return True
        fields = self.searchable(row)
        note = decision.note.casefold() if decision else ""
        return all(any(word in field for field in fields) or word in note for word in words)

    def passages(self, row, words=(), focus="", limit=60):
        # Exact whole-person names are hints. Do not identify a voice from a mere mention.
        selected = []
        for cue in self.cues(row):
            if words and not any(w in cue.text.casefold() for w in words):
                continue
            selected.append(cue)
        selected.sort(key=lambda c: (bool(focus) and focus not in c.text.casefold(), c.ms))
        return selected[:limit]

    def _prepare_vectors(self, rows, checkpoint):
        """Bounded TF-IDF vectors and postings for nearest-neighbour retrieval."""
        counts = {}
        frequencies = Counter()
        shared = {}
        for i, row in enumerate(rows):
            if i % 256 == 0:
                checkpoint()
            belongs_to_copy = row.path in self.edited
            identity = row.path if belongs_to_copy else row.media_id
            if identity not in shared:
                content = self.edited[row.path] if belongs_to_copy else self.media.get(row.media_id, ())
                summary = Counter()
                for cue in content:
                    summary.update(terms(cue.text))
                shared[identity] = dict(summary.most_common(80))
            values = Counter(shared[identity])
            for cue in self.extra.get(row.path, ()):
                for token in terms(cue.text):
                    values[token] += 4
            for token in terms(row.name.rsplit(".", 1)[0]):
                values[token] += 2
            if values:
                counts[row.path] = values
                frequencies.update(values.keys())
        for i, (path, values) in enumerate(counts.items()):
            if i % 256 == 0:
                checkpoint()
            weights = {t: (1 + log(n)) * (1 + log((1 + len(counts)) / (1 + frequencies[t])))
                       for t, n in values.items() if frequencies[t] <= max(40, len(counts) * .35)}
            norm = sqrt(sum(w * w for w in weights.values()))
            if norm:
                self.vectors[path] = {t: w / norm for t, w in weights.items()}
                for token in weights:
                    self.postings[token].append(path)

    def related(self, path):
        source = self.vectors.get(path, {})
        scores = defaultdict(float)
        for token, weight in source.items():
            for other in self.postings[token]:
                if other != path:
                    scores[other] += weight * self.vectors[other][token]
        return scores

    def common(self, a, b):
        first, second = self.vectors[a], self.vectors[b]
        return sorted(first.keys() & second.keys(), key=lambda t: (-first[t] * second[t], t))

    def _matches(self, path):
        """Similarity is independent of ratings. Reuse it until the index snapshot changes."""
        if path in self._links:
            return self._links[path]
        vector = self.vectors.get(path, {})
        if len(vector) < 2:
            return ()
        links = tuple((other, score) for other, score in self.related(path).items()
                      if score >= .17 and len(vector.keys() & self.vectors[other].keys()) >= 2)
        if self._cached_pairs + len(links) <= 250_000:
            self._links[path] = links
            self._cached_pairs += len(links)
        return links

    def suggest(self, rows, decisions, scope, checkpoint=lambda: None):
        """Vote from close, distinct human-rated sources only. Never train on a recommendation."""
        candidates = defaultdict(dict)
        for path in decisions:
            checkpoint()
            if path not in rows or not belongs(rows[path], scope):
                continue
            source = rows[path]
            identity = self.hashes.get(source.media_id) or path
            for candidate, score in self._matches(path):
                if candidate in decisions or candidate not in rows:
                    continue
                target = rows[candidate]
                if not belongs(target, scope) or (not scope and set(source.labels) != set(target.labels)):
                    continue
                if identity == self.hashes.get(target.media_id):
                    continue
                if score > candidates[candidate].get(identity, (0,))[0]:
                    candidates[candidate][identity] = score, path
                    if len(candidates[candidate]) > 5:
                        bucket = candidates[candidate]
                        del bucket[min(bucket, key=bucket.get)]
        result = {}
        for path, votes in candidates.items():
            checkpoint()
            neighbours = sorted(votes.values(), reverse=True)
            if len(neighbours) < 2:
                continue
            def majority(field, ignore):
                counts = Counter(getattr(decisions[p], field) for _, p in neighbours)
                value, n = counts.most_common(1)[0]
                return value if n >= 2 and n > len(neighbours)/2 and value != ignore else ""
            rating, impact = majority("rating", "unsure"), majority("impact", "unknown")
            if rating or impact:
                examples = tuple(p for _, p in neighbours)
                shared = Counter(t for p in examples for t in self.common(p, path)[:6])
                result[path] = Hint(rating, impact, examples, tuple(t for t, _ in shared.most_common(4)))
        return result


def read_index(conn, rows, checkpoint=lambda: None, progress=lambda message: None):
    """Read one catalog snapshot without opening source media or running any detectors."""
    guide = Guide()
    by_path = {row.path: row for row in rows}
    guide.hashes = dict(conn.execute("SELECT id,sha256 FROM media"))
    extra = defaultdict(list)
    corrections = defaultdict(list)
    progress("Reading bookmarks and confirmed voices…")
    for path, size, stamp, pos, title, note in conn.execute(
            "SELECT path,size_bytes,mtime_ns,position_us,title,note FROM review_bookmarks"):
        if path in by_path and key(by_path[path]) == (path, size, stamp):
            extra[path].append(Cue(round(pos/1000), "Bookmark", title + (" · " + note if note else "")))
    for path, size, stamp, payload, revision in conn.execute(
            "SELECT path,size_bytes,mtime_ns,review_json,revision FROM review_speakers"):
        row = by_path.get(path)
        if not row or key(row) != (path, size, stamp):
            continue
        review = decode_review(payload, revision)
        for turn in review.turns:
            if turn.confirmed and turn.speaker in review.names:
                extra[path].append(Cue(turn.start, "Confirmed speaker", review.names[turn.speaker]))
        if review.corrections:
            corrections[row.media_id].append((path, review))
    guide.extra = dict(extra)
    progress("Reading timed transcripts…")
    query = conn.execute("SELECT media_id,start,end,text FROM transcript ORDER BY media_id,start,id")
    for media, group in groupby(query, key=lambda r: r[0]):
        checkpoint()
        cues = []
        original = []
        for _, a, b, text in group:
            cues.append(Cue(round(a*1000), "Transcript", text))
            if media in corrections:
                original.append(dict(start=a, end=b, text=text))
        guide.media[media] = cues
        for path, review in corrections[media]:
            guide.edited[path] = [Cue(round(r["start"]*1000), "Edited words" if r.get("edited") else "Transcript",
                                      r["text"]) for r in review.transcript_rows(original)]
    progress("Finding the first occurrence of each detection…")
    # One entry per distinct visual or sound label, not one per frame.
    names = {"object": "Object", "person": "Person", "motion": "Motion",
             "loud": "Loud sound", "cry": "Possible cry", "scene": "Scene"}
    for media, kind, label, start in conn.execute("""
        SELECT media_id,kind,label,MIN(start) FROM events WHERE kind IN
        ('object','person','motion','loud','cry','scene') GROUP BY media_id,kind,label"""):
        checkpoint()
        cue = Cue(round(start*1000), "Detection", f"{names[kind]} · {label}")
        guide.media.setdefault(media, []).append(cue)
        for path, _ in corrections.get(media, ()):
            if path in guide.edited:
                guide.edited[path].append(cue)
    progress("Linking words, objects and filenames…")
    for collection in (guide.media, guide.edited):
        for identity, cues in collection.items():
            guide.text[identity] = "\n".join(c.text for c in cues).casefold()
    guide._prepare_vectors(rows, checkpoint)
    return guide

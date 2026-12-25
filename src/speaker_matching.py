"""Local voice suggestions from explicitly confirmed, isolated speech only."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from speaker_diarization import EMBED_SHA, MAX_SAMPLE_MS, MIN_SAMPLE_MS, VECTOR_SIZE
from speaker_review import decode_review

CACHE_MODEL = "isolated-v1-" + EMBED_SHA


def clean_spans(turns):
    """Pick the longest interval in each turn with exactly one active voice."""
    events = []
    for i, turn in enumerate(turns):
        events.extend(((turn.start, True, i), (turn.end, False, i)))
    active, best = set(), {}
    last = 0
    for at, start, index in sorted(events):
        duration = at - last
        if len(active) == 1 and duration >= MIN_SAMPLE_MS:
            i = next(iter(active))
            if i not in best or duration > best[i][1] - best[i][0]:
                best[i] = last, at
        if start:
            active.add(index)
        else:
            active.discard(index)
        last = at
    for i, (start, end) in best.items():
        if end - start > MAX_SAMPLE_MS:
            start += (end - start - MAX_SAMPLE_MS) // 2
            best[i] = start, start + MAX_SAMPLE_MS
    return best


def load_vectors(conn, key):
    rows = conn.execute("""
        SELECT start_ms,end_ms,embedding FROM review_voice_cache
        WHERE path=? AND size_bytes=? AND mtime_ns=? AND model=?
    """, (*key, CACHE_MODEL))
    return {(start, end): blob for start, end, blob in rows if len(blob) == VECTOR_SIZE * 4}


def cache_vectors(conn, key, revision, vectors):
    # An older background job must never restore data after learning was disabled.
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("""
            SELECT 1 FROM review_speakers
            WHERE path=? AND size_bytes=? AND mtime_ns=? AND revision=?
              AND coalesce(json_extract(review_json,'$.learning'),1)
        """, (*key, revision)).fetchone()
        if not current:
            return False
        conn.executemany("""
            INSERT OR REPLACE INTO review_voice_cache
            (path,size_bytes,mtime_ns,model,start_ms,end_ms,embedding) VALUES (?,?,?,?,?,?,?)
        """, ((*key, CACHE_MODEL, a, b, blob) for (a, b), blob in vectors.items()))
    return True


def voice_sets(conn):
    return [r[0] for r in conn.execute("""
        SELECT DISTINCT json_extract(review_json,'$.voice_set') AS name
        FROM review_speakers WHERE name <> '' ORDER BY name COLLATE NOCASE
    """)]


def name_key(name):
    return " ".join(name.split()).casefold()


def named_groups(review):
    groups = defaultdict(list)
    for n in review.groups:
        if name := review.names.get(n):
            groups[name_key(name)].append(n)
    return groups


def references(conn, key, voice_set, *, include_remembered=False):
    """Only explicitly remembered groups can contribute examples outside a chosen set."""
    if not voice_set and not include_remembered:
        return {}
    rows = conn.execute("""
        SELECT path,size_bytes,mtime_ns,review_json,revision FROM review_speakers
        WHERE path<>? AND ((?<>'' AND json_extract(review_json,'$.voice_set')=?)
                           OR (? AND json_array_length(review_json,'$.remembered')>0))
    """, (key[0], voice_set, voice_set, include_remembered))
    result = defaultdict(list)
    for path, size, mtime, payload, revision in rows:
        try:
            stat = Path(path).stat()
        except OSError:
            continue
        if (stat.st_size, stat.st_mtime_ns) != (size, mtime):
            continue
        review = decode_review(payload, revision)
        if not review.learning:
            continue
        unique = {ids[0] for ids in named_groups(review).values() if len(ids) == 1}
        if not voice_set or review.voice_set != voice_set:
            unique.intersection_update(review.remembered)
        if not unique:
            continue
        vectors = load_vectors(conn, (path, size, mtime))
        for index, span in clean_spans(review.turns).items():
            t = review.turns[index]
            if t.confirmed and t.speaker in unique and span in vectors:
                result[review.names[t.speaker]].append(vectors[span])
    return dict(result)


def unit(blob):
    if len(blob) != VECTOR_SIZE * 4:
        return None
    v = np.frombuffer(blob, dtype="<f4")
    norm = np.linalg.norm(v)
    if np.isfinite(norm) and norm > 1e-6:
        return v / norm
    return None


@dataclass(frozen=True)
class Match:
    target: int | str  # Existing local id, or a name requiring explicit creation.
    examples: int
    similarity: float


def suggest(review, spans, vectors, shared, *, include_remembered=False):
    """Rebuild voice prototypes from current decisions. Never train on predictions."""
    if not review.learning:
        return {}, 0
    examples, candidates = defaultdict(list), {}
    for i, span in spans.items():
        t = review.turns[i]
        v = unit(vectors.get(span, b""))
        if v is None:
            continue
        if not t.confirmed:
            candidates[i] = v
        elif t.speaker:
            examples[t.speaker].append(v)

    if review.voice_set or include_remembered:
        local = named_groups(review)
        external = {}
        for name, blobs in shared.items():
            key = name_key(name)
            ids = local.get(key, [])
            if len(ids) > 1:
                continue
            target = ids[0] if ids else external.setdefault(key, name)
            for blob in blobs:
                if (v := unit(blob)) is not None:
                    examples[target].append(v)

    count = sum(map(len, examples.values()))
    if not examples or not candidates:
        return {}, count
    profiles, targets = [], []
    for target, samples in examples.items():
        centroid = np.mean(samples, axis=0)
        length = np.linalg.norm(centroid)
        if length >= .5:
            profiles.append(centroid / length)
            targets.append(target)
    if not profiles:
        return {}, count

    matches = {}
    # Block the comparison so even long recordings need only a small score matrix.
    ids = list(candidates)
    matrix = np.stack(profiles).T
    for offset in range(0, len(ids), 256):
        batch = ids[offset:offset + 256]
        scores = np.einsum("ij,jk->ik", np.stack([candidates[i] for i in batch]), matrix)
        for i, row in zip(batch, scores):
            best = int(row.argmax())
            top = float(row[best])
            runner_up = np.partition(row, -2)[-2] if len(row) > 1 else -1
            target = targets[best]
            n = len(examples[target])
            # Similarity is a ranking score, never an identity probability.
            minimum = .55 if n == 1 else .46
            if isinstance(target, str):
                minimum = max(minimum, .58)
            if top >= minimum and top - runner_up >= .09:
                matches[i] = Match(target, n, top)
    return matches, count

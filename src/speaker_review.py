"""Recording-specific speaker proposals and explicit human decisions."""
from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field, replace


@dataclass
class Turn:
    start: int  # milliseconds
    end: int
    suggested: int  # stable machine group, 0 denotes an unmatched transcript cue
    speaker: int
    score: float
    reason: str = ""
    confirmed: bool = False

    @property
    def uncertain(self):
        return bool(self.reason and not self.confirmed)


def speech_cues(rows):
    for row in rows:
        text = row["text"].strip()
        if not text or re.fullmatch(r"(?:\[[^]]*\]\s*)+", text):
            continue
        start, end = round(row["start"] * 1000), round(row["end"] * 1000)
        if 0 <= start < end:
            yield start, end, text


def overlaps(turns, cues):
    """Both sequences are sorted by start. Keep simultaneous speakers."""
    first = 0
    for start, end, text in cues:
        while first < len(turns) and turns[first].end <= start:
            first += 1
        matches = []
        for i in range(first, len(turns)):
            turn = turns[i]
            if turn.start >= end:
                break
            duration = min(turn.end, end) - max(turn.start, start)
            if duration >= min(150, (end - start) / 2, (turn.end - turn.start) / 2):
                matches.append(i)
        yield start, end, text, matches


@dataclass
class SpeakerReview:
    model: str
    turns: list[Turn]
    names: dict[int, str] = field(default_factory=dict)
    revision: int = 0
    voice_set: str = ""
    learning: bool = True
    colours: dict[int, int] = field(default_factory=dict)

    def __post_init__(self):
        # An older review can already have gaps. Give its first active voice
        # the first swatch, then keep each swatch through subsequent merges.
        if not self.colours:
            self.colours = {n: i for i, n in enumerate(self.groups, 1)}

    @classmethod
    def from_analysis(cls, result, rows=()):
        groups = {}
        turns = []
        for start, end, group, score in result["turns"]:
            number = groups.setdefault(group, len(groups) + 1)
            turns.append(Turn(start, end, number, number, score))
        counts = Counter(t.speaker for t in turns)
        furthest_end = 0
        for i, turn in enumerate(turns):
            reasons = []
            if turn.start < furthest_end or (i+1 < len(turns) and turns[i+1].start < turn.end):
                reasons.append("overlap")
            furthest_end = max(furthest_end, turn.end)
            if turn.end - turn.start < 1200:
                reasons.append("short")
            if turn.score < 0.45:
                reasons.append("weak match")
            if counts[turn.speaker] == 1:
                reasons.append("single example")
            turn.reason = ", ".join(reasons)
        # Keep missed transcript passages reviewable without inventing an extra voice.
        missing = [Turn(start, end, 0, 0, 0, "no voice match")
                   for start, end, _, hits in overlaps(turns, speech_cues(rows)) if not hits]
        return cls(result["model"], sorted(turns + missing, key=lambda t: t.start))

    @property
    def estimated(self):
        return len({t.suggested for t in self.turns if t.suggested})

    @property
    def groups(self):
        return sorted({t.speaker for t in self.turns if t.speaker})

    @property
    def labels(self):
        """Compact display numbers. Storage IDs never change when another group disappears."""
        return {n: f"Speaker {i}" + (f" · {self.names[n]}" if self.names.get(n) else "")
                for i, n in enumerate(self.groups, 1)}

    def label(self, number):
        return self.labels.get(number, "Unassigned")

    def examples(self, number):
        indices = [i for i, t in enumerate(self.turns) if t.speaker == number]

        def rank(i):
            t = self.turns[i]
            return (t.confirmed, "overlap" not in t.reason, t.end - t.start >= 1200,
                    t.score, min(t.end - t.start, 6000))

        return sorted(indices, key=rank, reverse=True)

    def name(self, number, name):
        if number not in self.groups:
            raise ValueError("Select a speaker first.")
        if name.strip():
            self.names[number] = name.strip()
        else:
            self.names.pop(number, None)

    def merge(self, source, target):
        if source == target or not {source, target}.issubset(self.groups):
            raise ValueError("Choose two different speakers.")
        if source in self.names:
            self.names.setdefault(target, self.names.pop(source))
        self.colours.pop(source, None)
        for turn in self.turns:
            if turn.speaker == source:
                turn.speaker = target

    def confirm(self, index, number, new_name=None):
        if new_name is not None:
            number = max([self.estimated, *self.groups, *self.names]) + 1
        elif number != 0 and number not in self.groups:
            raise ValueError("Choose a speaker for this passage.")
        turn = self.turns[index]
        previous = turn.speaker
        turn.speaker = number
        turn.confirmed = True
        if previous != number and previous not in self.groups:
            self.names.pop(previous, None)
            self.colours.pop(previous, None)
        if new_name is not None:
            self.colours[number] = max(self.colours.values(), default=0) + 1
            self.name(number, new_name)

    def split(self, index, at):
        """Keep the initial prediction on both sides of a missed speaker change."""
        turn = self.turns[index]
        if not turn.start + 150 <= at <= turn.end - 150:
            raise ValueError("Choose a point inside the passage.")
        tail = replace(turn, start=at, reason="check split", confirmed=False)
        turn.end = at
        # Overlapping voices may begin between the original start and the cut.
        insert = index + 1
        while insert < len(self.turns) and self.turns[insert].start < at:
            insert += 1
        self.turns.insert(insert, tail)
        return insert

    def transcript_speakers(self, rows):
        labels = {}
        speakers = self.labels
        for start, end, _, hits in overlaps(self.turns, speech_cues(rows)):
            by_speaker = {}
            for i in hits:
                turn = self.turns[i]
                if turn.speaker or turn.confirmed:
                    by_speaker[turn.speaker] = by_speaker.get(turn.speaker, True) and turn.confirmed
            if by_speaker:
                labels[start, end] = [
                    (self.colours.get(n, 0), (self.names.get(n) or speakers[n]) + (" · confirmed" if confirmed else " · suggested")
                     if n else "Unclear / no speech") for n, confirmed in by_speaker.items()]
        return labels

    def transcript_labels(self, rows):
        return {key: " / ".join(text for _, text in people)
                for key, people in self.transcript_speakers(rows).items()}


def decode_review(payload, revision):
    data = json.loads(payload)
    return SpeakerReview(data["model"], [Turn(**t) for t in data["turns"]],
                         {int(n): name for n, name in data["names"].items()}, revision,
                         data.get("voice_set", ""), data.get("learning", True),
                         {int(n): slot for n, slot in data.get("colours", {}).items()})


def load_review(conn, key):
    row = conn.execute("""
        SELECT review_json, revision FROM review_speakers WHERE path=? AND size_bytes=? AND mtime_ns=?
    """, key).fetchone()
    if row is None:
        return None
    return decode_review(row[0], row[1])


def save_review(conn, key, review):
    payload = json.dumps({"model": review.model, "turns": [asdict(t) for t in review.turns],
                          "names": review.names, "voice_set": review.voice_set,
                          "learning": review.learning, "colours": review.colours}, ensure_ascii=False, allow_nan=False)
    with conn:
        if review.revision == 0:
            result = conn.execute("""
                INSERT OR IGNORE INTO review_speakers(path,size_bytes,mtime_ns,review_json)
                VALUES (?,?,?,?)
            """, (*key, payload))
        else:
            result = conn.execute("""
                UPDATE review_speakers SET review_json=?, revision=revision+1, updated_at=CURRENT_TIMESTAMP
                WHERE path=? AND size_bytes=? AND mtime_ns=? AND revision=?
            """, (payload, *key, review.revision))
        if not result.rowcount:
            raise ValueError("This review changed in another window. Reopen Confirm speakers.")
        if not review.learning:
            conn.execute("DELETE FROM review_voice_cache WHERE path=? AND size_bytes=? AND mtime_ns=?", key)
    review.revision += 1

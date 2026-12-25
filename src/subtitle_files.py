"""Local subtitle files and speaker-labelled snapshots for the review player."""
from __future__ import annotations

import hashlib
import html
import json
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from shutil import which

from PySide6.QtCore import QProcess, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QProgressDialog

from review_bookmarks import source_key, timestamp
from review_captions import CaptionTrack, available_tracks
from speaker_review import load_review, speech_cues
from speech_languages import TRANSLATION_CODES


@dataclass(frozen=True)
class Output:
    title: str
    path: Path
    suggested_name: str = ""  # Empty for analysis outputs which only have Open and Show in folder.


def _filename(stem, ending):
    """Leave room for the extension on filesystems with 255-byte names."""
    raw = stem.encode("utf-8")
    limit = 255 - len(ending.encode("utf-8"))
    if len(raw) > limit:
        tag = "-" + hashlib.sha256(raw).hexdigest()[:10]
        stem = raw[:limit - len(tag)].decode("utf-8", errors="ignore") + tag
    return stem + ending


def recording_filename(source, role, reviewed=False):
    """Use the recording name for the primary transcript and keep other tracks distinct."""
    stem, ext = os.path.splitext(role)
    if stem == "transcript.speakers":
        qualifier = ""
    elif stem == "transcript":
        qualifier = ".original" if reviewed and ext != ".json" else ""
    else:
        qualifier = "." + stem
    return _filename(source.stem, qualifier + ext)


def write_new(path, data):
    """Exclusive creation also protects originals if a file appears during Save As."""
    with open(path, "xb", opener=lambda name, flags: os.open(name, flags, 0o600)) as handle:
        try:
            handle.write(data)
            handle.flush()
        except OSError:
            handle.close()
            path.unlink(missing_ok=True)
            raise


def subtitle_bytes(cues, extension, labels=None, heading=""):
    """Keep each cue once, including text shared by multiple overlapping voices."""
    lines = ["WEBVTT", ""] if extension == "vtt" else [heading, ""] if heading else []
    for i, (start, end, words) in enumerate(cues, 1):
        a, b = timestamp(start * 1000), timestamp(end * 1000)
        if labels and (label := labels.get((start, end))):
            words = f"[{label}] {words}"
        if extension == "txt":
            lines.append(f"[{a} – {b}] {words}")
            continue
        if extension == "srt":
            a, b = a.replace(".", ","), b.replace(".", ",")
            lines.append(str(i))
        lines.extend([f"{a} --> {b}", html.escape(words, quote=False), ""])
    return ("\n".join(lines) + "\n").encode("utf-8")


def combined_cues(original, translation):
    times = sorted({ms for track in (original, translation) for a, b, _ in track.cues for ms in (a, b)})
    for start, end in zip(times, times[1:]):
        words = "\n".join(filter(None, (original.at(start), translation.at(start))))
        if words:
            yield start, end, words


def speaker_turns(source, review):
    labels = review.labels
    turns = []
    for i, turn in enumerate(review.turns, 1):
        speaker = labels.get(turn.speaker, "Unclear / no speech" if turn.confirmed else "Unassigned")
        turns.append(dict(passage=i, start_ms=turn.start, end_ms=turn.end, speaker=speaker,
                          confirmed=turn.confirmed))
    return (json.dumps(dict(recording=source.name, revision=review.revision, turns=turns),
                       ensure_ascii=False, indent=2) + "\n").encode("utf-8")


class SubtitleFiles:
    """Resolve one recording at a time, independently of playback or the visible transcript page."""

    def __init__(self, conn, derived, source, media_id, work, *, external=(), expected_key=None):
        self.source = source
        self.conn = conn
        self.destination = derived / "exports"
        self.items = []
        self.errors = []
        self.key = None
        self.review = None
        self.suggestions = {}
        self._seen = set()
        if work:
            for title, filename in (("SRT captions", "transcript.srt"), ("WebVTT captions", "transcript.vtt"),
                                    ("Plain transcript", "transcript.txt"), ("Transcript JSON", "transcript.json"),
                                    ("Original diarization", "diarization.json")):
                self._existing(title, work / filename)
        rows = conn.execute("SELECT start, end, text, speaker FROM transcript WHERE media_id=? ORDER BY start, id",
                            (media_id,)).fetchall() if media_id is not None else []
        srt = work / "transcript.srt" if work else None
        catalog = rows if not (srt and srt.is_file() and srt.stat().st_size) else ()
        tracks = list(available_tracks(source, work, catalog))
        tracks.extend(("loaded", f"Loaded · {path.name}", path) for path in external)
        for code, title, path in tracks:
            if path and code != "loaded":
                self._existing(title + " captions", path)
                if code in TRANSLATION_CODES:
                    for ext, kind in ((".vtt", "WebVTT"), (".txt", "transcript"), (".json", "JSON")):
                        self._existing(f"{title} {kind}", path.with_suffix(ext))
        try:
            self.key = source_key(source)
            if expected_key and self.key != expected_key:
                self.key = None
                raise ValueError("Recording changed. Reopen it before exporting speaker labels.")
            self.review = load_review(conn, self.key)
            self.corrected = []
            if self.review and self.review.corrections:
                edited = self.review.transcript_rows(rows)
                if any(r.get("edited") for r in edited):
                    self.corrected = edited
            if self.review and not self.review.turns and not self.corrected:
                self.review = None
            self.suggestions = {(round(r["start"] * 1000), round(r["end"] * 1000)): f'{r["speaker"]} · suggested'
                                for r in rows if r["speaker"]}
            identity = hashlib.sha256(json.dumps(self.key).encode()).hexdigest()[:24]
            self.root = derived / "review-files" / identity
            self._name_analysis_files(work)
            self._generate(tracks, rows)
            for code, title, path in tracks:
                if code == "loaded":
                    self._existing(title + " captions", path)
            self.items.sort(key=lambda f: not f.title.startswith(("Speaker-labelled ", "Speaker passages", "Corrected ")))
            for name, size, modified in conn.execute("""
                    SELECT output_path, output_size, output_mtime_ns FROM review_exports
                    WHERE path=? AND size_bytes=? AND mtime_ns=? ORDER BY rowid DESC
                    """, self.key):
                path = Path(name)
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if (stat.st_size, stat.st_mtime_ns) == (size, modified):
                    self._existing("Exported copy · " + path.name, path)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as error:
            self.errors.append(str(error))

    def _existing(self, title, path, *, suggested_name=None):
        if path not in self._seen and path.is_file() and path.stat().st_size:
            self._seen.add(path)
            if not suggested_name:
                suggested_name = (path.name if path.name.startswith(self.source.stem + ".")
                                  else f"{self.source.stem}.{path.name}")
            self.items.append(Output(title, path, suggested_name))

    def _name_analysis_files(self, work):
        # The indexer and translation checks still read the fixed names in the analysis folder.
        # Give Files and Show in folder recording-specific copies without touching those inputs.
        groups = {}
        for item in self.items:
            path = item.path
            if path.parent == work and (path.stem in ("transcript", "diarization")
                                        or path.stem.startswith("translation.")):
                groups.setdefault(path.stem, []).append(item)
        for group in groups.values():
            self._snapshot([(item.title, item.path.name, item.path.read_bytes()) for item in group])
            for item in group:
                self.items.remove(item)

    def _snapshot(self, files):
        # Hash the stable roles so older links and the new filenames share the same folder.
        digest = hashlib.sha256()
        for _, filename, data in files:
            digest.update(filename.encode())
            digest.update(hashlib.sha256(data).digest())
        folder = self.root / digest.hexdigest()[:24]
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        for title, role, data in files:
            filename = recording_filename(self.source, role, bool(self.review or self.suggestions))
            path = folder / filename
            try:
                write_new(path, data)
            except FileExistsError:
                if path.is_symlink() or path.read_bytes() != data:
                    self.errors.append(f"Local copy changed outside OphanimAV. Move it aside first.\n{path}")
                    continue
            self._existing(title, path, suggested_name=filename)

    def labels(self, cues):
        rows = [dict(start=a / 1000, end=b / 1000, text=text) for a, b, text in cues]
        labels = self.review.transcript_labels(rows) if self.review else {}
        for start, end, _ in speech_cues(rows):
            key = (start, end)
            labels.setdefault(key, self.suggestions.get(key, "Unassigned"))
        return labels

    def _generate(self, tracks, rows):
        original = None
        seen = set()
        speaker_labels = bool((self.review and self.review.turns) or self.suggestions)
        for code, title, path in tracks:
            if path in seen:
                continue
            seen.add(path)
            try:
                track = CaptionTrack(path, rows=rows if path is None else ())
            except OSError as error:
                self.errors.append(str(error))
                continue
            if code == "original" and not track.cues and rows:
                track = CaptionTrack(rows=rows)
            if not track.cues:
                continue
            if code == "original":
                original = track
                if track.path is None:
                    self._snapshot([("Catalog captions · SRT", "transcript.srt", subtitle_bytes(track.cues, "srt"))])
                if self.corrected:
                    track = CaptionTrack(rows=self.corrected)
            if code in TRANSLATION_CODES and original:
                both = list(combined_cues(original, track))
                self._snapshot([(f"Original + {title} · SRT", f"both.{code}.srt", subtitle_bytes(both, "srt"))])
            if not speaker_labels and not (code == "original" and self.corrected):
                continue
            if code == "loaded" and (path.is_relative_to(self.root) or path.stem.endswith(".speakers")):
                continue
            if code == "original":
                base = "transcript"
            elif code in TRANSLATION_CODES:
                base = f"translation.{code}"
            else:
                base = "sidecar"
            prefix = "" if code == "original" else title + " · "
            cues = track.cues
            labels = self.labels(cues) if speaker_labels else {}
            if not labels and not self.review:
                continue
            files = []
            for ext, kind in (("txt", "transcript"), ("srt", "SRT"), ("vtt", "WebVTT")):
                # The TXT mirrors the Transcript tab, even when its source SRT has been edited.
                if ext == "txt" and code == "original" and rows and not self.corrected:
                    text_cues = CaptionTrack(rows=rows).cues
                    data = subtitle_bytes(text_cues, ext, self.labels(text_cues), self.source.name)
                else:
                    data = subtitle_bytes(cues, ext, labels, self.source.name if ext == "txt" else "")
                title = "Speaker-labelled " if speaker_labels else "Corrected "
                files.append((prefix + title + kind, f"{base}.speakers.{ext}", data))
            self._snapshot(files)
        if self.review and self.review.turns:
            self._snapshot([("Speaker passages · JSON", "speaker-turns.json", speaker_turns(self.source, self.review))])

    def export(self, parent, item, *, data=None):
        try:
            target = choose_destination(parent, self.destination, item.suggested_name)
            if not target:
                return
            if source_key(self.source) != self.key:
                raise ValueError("Recording changed. Reopen it before exporting.")
            write_new(target, data if data is not None else item.path.read_bytes())
        except (ValueError, OSError) as error:
            QMessageBox.warning(parent, "Could not export file", str(error))
            return
        box = QMessageBox(parent)
        box.setTextFormat(Qt.PlainText)
        box.setWindowTitle("Export complete")
        box.setText(f"Saved a new copy\n{target}")
        try:
            with self.conn:
                self.conn.execute("INSERT OR REPLACE INTO review_exports VALUES (?,?,?,?,?,?)",
                                  (*self.key, *source_key(target)))
        except (OSError, sqlite3.Error) as error:
            box.setInformativeText(f"Could not add the copy to Files.\n{error}")
        reveal = box.addButton("Show in folder", QMessageBox.ActionRole)
        open_file = box.addButton("Open file", QMessageBox.ActionRole)
        box.setStandardButtons(QMessageBox.Close)
        box.exec()
        if box.clickedButton() in (reveal, open_file):
            open_local(parent, target, reveal=box.clickedButton() == reveal)
        return target

    def export_embedded(self, parent, index, speakers):
        try:
            if not self.key or source_key(self.source) != self.key:
                raise ValueError("Recording changed. Reopen it before exporting.")
            data = extract_embedded(parent, self.source, index)
            if data is None:
                return
            suffix = ".speakers" if speakers else ""
            if speakers:
                track = CaptionTrack(text=data.decode("utf-8-sig").replace("\r\n", "\n"))
                if not track.cues:
                    raise ValueError("No readable text cues in this subtitle stream.")
                data = subtitle_bytes(track.cues, "srt", self.labels(track.cues))
            name = _filename(self.source.stem, f".embedded-{index + 1}{suffix}.srt")
            item = Output("Embedded", self.source, name)
            return self.export(parent, item, data=data)
        except (OSError, ValueError) as error:
            QMessageBox.warning(parent, "Could not extract subtitles", str(error))


def extract_embedded(parent, source, index):
    """Demux only the requested text stream, keeping long recordings cancellable."""
    progress = QProgressDialog("Extracting embedded subtitles…", "Cancel", 0, 0, parent)
    progress.setWindowTitle("Export subtitles")
    progress.setWindowModality(Qt.WindowModal)
    progress.setMinimumDuration(0)
    progress.finished.connect(progress.deleteLater)
    process = QProcess(progress)
    process.finished.connect(progress.accept)
    process.errorOccurred.connect(progress.reject)
    process.start("ffmpeg", ["-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe",
                             "-i", str(source), "-map", f"0:s:{index}", "-c:s", "srt", "-f", "srt", "pipe:1"])
    if not progress.exec():
        if process.state() != QProcess.NotRunning:
            process.kill()
            process.waitForFinished()
        if process.error() == QProcess.FailedToStart:
            raise ValueError("FFmpeg is required to extract embedded subtitles.")
        return None
    data = bytes(process.readAllStandardOutput())
    if process.exitCode() or not data.strip():
        raise ValueError("No text subtitles could be extracted. Image-based subtitles require OCR.")
    return data


def choose_destination(parent, directory, filename):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    proposed = directory / filename
    suffix = proposed.suffix
    i = 2
    while proposed.exists() or proposed.is_symlink():
        proposed = directory / _filename(Path(filename).stem, f" ({i}){suffix}")
        i += 1
    while True:
        result, _ = QFileDialog.getSaveFileName(parent, "Export a new copy", str(proposed),
                                                f"{suffix[1:].upper()} (*{suffix})",
                                                options=QFileDialog.DontConfirmOverwrite)
        if not result:
            return None
        proposed = Path(result)
        if proposed.suffix.lower() != suffix.lower():
            proposed = proposed.with_name(proposed.name + suffix)
        if not proposed.exists() and not proposed.is_symlink():
            return proposed
        QMessageBox.information(parent, "File already exists", "Choose a new name to keep both files.")


def open_local(parent, path, *, reveal=False):
    if path.is_file():
        if reveal:
            if sys.platform == "darwin":
                command, args = "open", ["-R", str(path)]
            elif sys.platform == "win32":
                command, args = "explorer", ["/select,", str(path)]
            else:
                command, args = "dolphin", ["--new-window", "--select", str(path)]
            if which(command) and QProcess.startDetached(command, args)[0]:
                return
        if QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.parent if reveal else path))):
            return
    QMessageBox.warning(parent, "Could not open file", str(path))


def file_actions(menu, parent, item, export=None):
    path = item.path
    menu.addAction("Open file", lambda: open_local(parent, path))
    menu.addAction("Show in folder", lambda: open_local(parent, path, reveal=True))
    menu.addAction("Copy path", lambda: QApplication.clipboard().setText(str(path)))
    if export:
        menu.addSeparator()
        menu.addAction("Export a copy…", export)

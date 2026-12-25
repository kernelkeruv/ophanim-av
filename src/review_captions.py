"""Local subtitle tracks shared between video and audio playback."""
from __future__ import annotations

import hashlib
import html
import json
import re
from bisect import bisect_right
from pathlib import Path

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QMenu,
    QMessageBox,
    QPushButton,
    QToolButton,
    QWidget,
)

from review_languages import language_name
from speech_languages import TRANSLATION_CODES, cue_digest, language_metadata

STAMP = r"(?:\d+:)?\d{2}:\d{2}[,.]\d{3}"
CUE = re.compile(rf"(?m)^({STAMP})[ \t]*-->[ \t]*({STAMP})[^\n]*\n(.+?)(?=\n[ \t]*\n|\Z)", re.DOTALL)


def milliseconds(stamp):
    *hours, m, s, ms = (int(v) for v in re.split(r"[:,.]", stamp))
    return (((hours[0] if hours else 0)*60+m)*60+s)*1000+ms


class CaptionTrack:
    def __init__(self, path=None, *, rows=(), text=""):
        self.path = path
        if path:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        cues = [(round(r["start"] * 1000), round(r["end"] * 1000), r["text"].strip())
                for r in rows if r["end"] > r["start"] and r["text"].strip()]
        for start, end, words in CUE.findall(text):
            words = html.unescape(re.sub(r"</?(?:i|b|u|font|c|v|ruby|rt)(?:[ .][^>]*)?>", "", words.strip()))
            a, b = milliseconds(start), milliseconds(end)
            if b > a and words:
                cues.append((a, b, words))
        self.cues = sorted(cues)
        self.starts = [cue[0] for cue in self.cues]

    def at(self, ms):
        i = bisect_right(self.starts, ms) - 1
        return self.cues[i][2] if i >= 0 and ms < self.cues[i][1] else ""


def available_tracks(source, work, catalog=()):
    """Skip outdated translations after a transcript is replaced or edited."""
    original = work / "transcript.srt" if work else None
    if catalog or (original and original.is_file() and original.stat().st_size):
        metadata = language_metadata(work)
        code = "mixed" if metadata.get("requested_language") == "mixed" else metadata.get("language")
        title = "Original · " + language_name(code) if code else "Original"
        yield "original", title, None if catalog else original
    elif work and (work / "transcript.vtt").is_file():
        yield "original", "Original", work / "transcript.vtt"
    for suffix in (".srt", ".vtt"):
        sidecar = source.with_suffix(suffix)
        if sidecar.is_file() and sidecar != original:
            yield suffix, f"Sidecar · {suffix[1:].upper()}", sidecar
    if not work or not work.is_dir():
        return
    digest = None
    if not catalog and original.is_file():
        with original.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
    for path in sorted(work.glob("translation.*.srt")):
        code = path.stem.split(".")[-1]
        try:
            data = json.loads(path.with_suffix(".meta.json").read_text(encoding="utf-8"))
            matches = (data.get("source_cues_sha256") == cue_digest(catalog)
                       if catalog else digest and data["source_srt_sha256"] == digest)
            if code in TRANSLATION_CODES and data["target"] == code and matches:
                yield code, language_name(code), path
        except (OSError, ValueError, KeyError, TypeError):
            continue


class CaptionControls(QWidget):
    changed = Signal()
    transcribe = Signal()
    filesRequested = Signal(object)
    tracksChanged = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.source = None
        self.choices = {}
        self.current = None
        self.button = QPushButton("CC")
        self.button.setCheckable(True)
        self.button.setChecked(True)
        self.button.setAccessibleName("Show subtitles")
        self.button.setObjectName("captions")
        self.button.setToolTip("Show or hide subtitles (C)")
        self.selector = QToolButton()
        self.selector.setObjectName("captionChoice")
        self.selector.setToolTip("Choose or load subtitles. Right-click to open, locate or export files.")
        self.selector.setPopupMode(QToolButton.InstantPopup)
        self.menu = QMenu(self)
        self.file_menu = QMenu("Subtitle and transcript files", self)
        self.file_menu.aboutToShow.connect(lambda: self.filesRequested.emit(self.file_menu))
        self.selector.setMenu(self.menu)
        self.selector.setMaximumWidth(210)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        layout.addWidget(self.button)
        layout.addWidget(self.selector)
        self.button.clicked.connect(self._toggle)
        self.external = {}
        self.reset(None, None)

    def _toggle(self):
        if not self.choices:
            self.button.setChecked(False)
            self.menu.popup(self.button.mapToGlobal(self.button.rect().bottomLeft()))
        else:
            self._refresh_menu()
        self.changed.emit()

    def reset(self, source, work, preferred=None, *, embedded=False, catalog=(), corrected=()):
        same = source == self.source
        if not same:
            self.external.clear()
        previous = self.current if same else None
        enabled = self.button.isChecked() if same else True
        self.source = source
        self.choices = {}
        base = None
        if source:
            if corrected:
                self.choices["corrected"] = ("Corrected transcript", [CaptionTrack(rows=corrected)])
            try:
                for code, name, path in available_tracks(source, work, catalog):
                    try:
                        track = CaptionTrack(path, rows=catalog if path is None else ())
                    except OSError:
                        continue
                    if not track.cues:
                        continue
                    self.choices[code] = (name, [track])
                    if code == "original":
                        base = track
                    elif base and code in TRANSLATION_CODES:
                        self.choices["both-" + code] = ("Both · " + name, [base, track])
            except OSError:
                pass
            self.choices.update(self.external)
        if embedded:
            self.choices["embedded"] = ("Embedded subtitles", [])
        self.current = next((key for key in (preferred, previous) if key in self.choices),
                            next(iter(self.choices), None))
        self.button.setChecked(bool(self.current and (preferred or enabled)))
        self.setEnabled(bool(source))
        self._refresh_menu()
        self.changed.emit()

    def add_embedded(self):
        if self.source and "embedded" not in self.choices:
            self.choices["embedded"] = ("Embedded subtitles", [])
            if not self.current:
                self.current = "embedded"
                self.button.setChecked(True)
            self._refresh_menu()
            self.changed.emit()
            self.tracksChanged.emit()

    def _refresh_menu(self):
        self.menu.clear()
        for key, (name, tracks) in self.choices.items():
            action = self.menu.addAction(name.replace("&", "&&"))
            action.setCheckable(True)
            action.setChecked(key == self.current and self.button.isChecked())
            action.setToolTip("\n".join(str(track.path or "Saved transcript") for track in tracks))
            action.triggered.connect(lambda checked=False, k=key: self.select(k))
        if self.choices:
            self.menu.addSeparator()
        self.menu.addMenu(self.file_menu)
        self.menu.addAction("Load subtitles…", self._load)
        self.menu.addAction("Transcribe / translate…", lambda: self.transcribe.emit())
        self.selector.setText(self.choices[self.current][0] if self.current else "Subtitles…")

    def select(self, key):
        self.current = key
        self.button.setChecked(True)
        self._refresh_menu()
        self.changed.emit()

    def _load(self):
        path, _ = QFileDialog.getOpenFileName(self, "Load subtitles", str(self.source.parent),
                                              "Subtitles (*.srt *.vtt *.SRT *.VTT)")
        if not path:
            return
        try:
            track = CaptionTrack(Path(path))
            if not track.cues:
                raise ValueError("This subtitle file has no readable timed cues.")
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "Could not load subtitles", str(error))
            return
        self.external[path] = (track.path.name, [track])
        self.choices[path] = self.external[path]
        self.select(path)
        self.tracksChanged.emit()

    def at(self, ms):
        if not self.button.isChecked() or self.current is None:
            return ""
        return "\n".join(filter(None, (t.at(ms) for t in self.choices[self.current][1])))

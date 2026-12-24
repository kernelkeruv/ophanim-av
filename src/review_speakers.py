"""Local diarization task and listening controls for the review player."""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QProcess, QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSlider,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from review_bookmarks import source_key, timestamp
from review_theme import voice_colour
from speaker_diarization import VECTOR_SIZE
from speaker_matching import cache_vectors, clean_spans, load_vectors, references, suggest, voice_sets
from speaker_review import (
    SpeakerReview,
    load_review,
    overlaps,
    save_review,
    speech_cues,
)


def analyze_dialog(parent, path):
    """Keep inference outside the player. Closing the progress window cancels it."""
    dialog = QDialog(parent)
    dialog.setWindowTitle("Confirm speakers")
    dialog.setMinimumWidth(430)
    layout = QVBoxLayout(dialog)
    status = QLabel("Reading the audio track locally…")
    layout.addWidget(status)
    bar = QProgressBar()
    bar.setRange(0, 0)
    layout.addWidget(bar)
    cancel = QPushButton("Cancel")
    cancel.clicked.connect(dialog.reject)
    layout.addWidget(cancel, 0, Qt.AlignRight)
    job = QProcess(dialog)
    errors = []

    def progress():
        for line in bytes(job.readAllStandardError()).decode(errors="replace").splitlines():
            fields = line.split()
            if len(fields) == 3 and fields[0] == "progress" and all(s.isdigit() for s in fields[1:]):
                status.setText("Grouping voices on this computer…")
                bar.setRange(0, int(fields[2]))
                bar.setValue(int(fields[1]))
            elif line.startswith("Speaker analysis failed."):
                errors.append(line)

    job.readyReadStandardError.connect(progress)
    job.finished.connect(dialog.accept)
    job.start(sys.executable, [str(Path(__file__).with_name("speaker_diarization.py")), "--recording", str(path)])
    try:
        if not job.waitForStarted(3000):
            raise ValueError("Could not start local speaker analysis.")
        if dialog.exec() != QDialog.Accepted:
            return None
        progress()
        if job.exitStatus() != QProcess.NormalExit or job.exitCode():
            raise ValueError(errors[-1] if errors else "Speaker analysis stopped before completion.")
        return json.loads(bytes(job.readAllStandardOutput()))
    finally:
        if job.state() != QProcess.NotRunning:
            job.kill()
            job.waitForFinished(3000)
        dialog.deleteLater()


def confirm_speakers(parent, path, conn, media_id):
    key = source_key(path)
    review = load_review(conn, key)
    rows = conn.execute("SELECT start, end, text FROM transcript WHERE media_id=? ORDER BY start, id",
                        (media_id,)).fetchall()
    if review is None:
        result = analyze_dialog(parent, path)
        if result is None:
            return
        review = SpeakerReview.from_analysis(result, rows)
        if not review.turns:
            QMessageBox.information(parent, "No speech detected",
                                    "No voices were detected. Try transcribing the audio first to review missed passages.")
            return
        if source_key(path) != key:
            raise ValueError("Recording changed during analysis. Reopen the recording and try again.")
        save_review(conn, key, review)
    dialog = SpeakerDialog(parent, path, conn, key, review, rows)
    try:
        dialog.exec()
    finally:
        dialog.preview.stop()
        dialog.preview.setSource(QUrl())
        dialog.deleteLater()


def button(text, action):
    widget = QPushButton(text)
    widget.setAutoDefault(False)
    widget.clicked.connect(action)
    return widget


def row(layout, *widgets):
    line = QHBoxLayout()
    for widget in widgets:
        if widget is None:
            line.addStretch()
        else:
            line.addWidget(widget)
    layout.addLayout(line)


def voice_picker(width):
    box = QComboBox()
    box.setView(QListView())
    box.setMaxVisibleItems(12)
    box.setStyleSheet("QComboBox { combobox-popup: 0; } QComboBox QAbstractItemView::item { padding: 4px; }")
    box.setMinimumWidth(width)
    box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
    return box


def voice_dot(colour):
    pixmap = QPixmap(16, 16)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QColor(colour))
    painter.drawEllipse(2, 2, 12, 12)
    painter.end()
    return QIcon(pixmap)


class PassageModel(QAbstractTableModel):
    """Keep chronological line numbers independent of the current review filter."""
    columns = ("#", "Time", "Speaker", "Review", "Voice match", "Transcript")

    def __init__(self, dialog):
        super().__init__(dialog)
        self.dialog = dialog
        self.indices = []

    def refresh(self):
        self.beginResetModel()
        d = self.dialog
        mode = d.mode.currentIndex()
        self.indices = [i for i, t in enumerate(d.review.turns)
                        if (True, t.uncertain, not t.confirmed, t.confirmed, i in d.matches,
                            i in d.matches and d.matches[i].target != t.speaker)[mode]]
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.indices)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self.columns[section]

    def data(self, index, role):
        if not index.isValid():
            return
        d = self.dialog
        i, col = self.indices[index.row()], index.column()
        t = d.review.turns[i]
        match = d.matches.get(i)
        number = match.target if col == 4 and match else t.speaker
        theme = d.parent().theme
        if role == Qt.DecorationRole and (col == 2 or col == 4 and match):
            return d.icons.get(number)
        if role == Qt.ForegroundRole:
            if col == 3:
                return QColor(theme["success" if t.confirmed else "warning" if t.uncertain else "muted"])
            if col in (2, 4, 5):
                return QColor(d.colours.get(number, theme["link"] if number else theme["muted"]))
            return QColor(theme["muted"])
        if role == Qt.TextAlignmentRole and col == 0:
            return Qt.AlignCenter
        if role not in (Qt.DisplayRole, Qt.ToolTipRole):
            return
        if col == 0:
            return str(i + 1)
        if col == 1:
            return timestamp(t.start * 1000)
        if col == 2:
            return d.labels.get(t.speaker, "Unclear / no speech" if t.confirmed else "Unassigned")
        if col == 3:
            return "✓ Confirmed" if t.confirmed else t.reason.capitalize() or "Suggested"
        if col == 4:
            if match:
                if role == Qt.ToolTipRole:
                    return (f"Confirmed examples used · {match.examples}. "
                            f"Voice similarity {match.similarity:.2f}. Listen before confirming.")
                return d.labels.get(number, f"{number} · voice set")
            return ""
        return " ".join(d.snippets[i])


class SpeakerDialog(QDialog):
    def __init__(self, parent, path, conn, key, review, rows):
        super().__init__(parent)
        self.path, self.conn, self.key, self.review = path, conn, key, review
        self.setWindowTitle(f"Confirm speakers · {path.name}")
        self.resize(1120, 700)
        self.job = None
        self.matches = {}
        self.vectors = load_vectors(conn, key) if review.learning else {}
        self.shared = references(conn, key, review.voice_set) if review.learning else {}
        self.spans = clean_spans(review.turns)
        self.finished.connect(self._cancel_job)
        self.clip_end = None
        self.pending_clip = None
        self.preview = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.preview.setAudioOutput(self.audio)
        self.preview.positionChanged.connect(self._position)
        self.preview.mediaStatusChanged.connect(self._loaded)
        self.finished.connect(self._stop)
        self.cues = list(speech_cues(rows))
        self._collect_snippets()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(9)
        self.summary = QLabel()
        self.summary.setObjectName("speakerTitle")
        self.summary.setToolTip(f"Original estimate · {review.estimated} groups\n{review.model}")
        self.learn = QCheckBox("Learn from confirmations")
        self.learn.setChecked(review.learning)
        self.learn.setToolTip("Compare isolated speech locally. Turn off to clear cached voice samples for this recording.")
        self.learn.clicked.connect(self._toggle_learning)
        self.set_button = button("Voice set…", self._choose_set)
        self.set_button.setToolTip("Optionally match named speakers across selected recordings on this computer.")
        row(layout, self.summary, None, self.learn, self.set_button)
        self.match_status = QLabel()
        self.match_status.setTextFormat(Qt.PlainText)
        self.match_status.setObjectName("summary")
        self.match_status.setWordWrap(True)
        layout.addWidget(self.match_status)

        self.voices = QWidget()
        voice_layout = QVBoxLayout(self.voices)
        voice_layout.setContentsMargins(0, 2, 0, 6)
        self.group = voice_picker(232)
        self.group.setAccessibleName("Speaker group")
        self.group.activated.connect(self._choose_group)
        self.name = QLineEdit()
        self.name.setMaxLength(90)
        self.name.setPlaceholderText("Optional name, then Enter")
        self.name.returnPressed.connect(self._name_next)
        self.save_name = button("Save name && next", self._name_next)
        self.save_name.setToolTip("Name this voice and play the next example. Confirm individual passages below.")
        row(voice_layout, self.group, self.name, self.save_name)
        self.merge_target = voice_picker(232)
        self.merge_target.setAccessibleName("Merge into speaker")
        self.merge_button = button("Merge…", self._merge)
        row(voice_layout, button("Another example", self._another), None,
            QLabel("Same voice as"), self.merge_target, self.merge_button)
        layout.addWidget(self.voices)
        self.mode = QComboBox()
        self.mode.addItems(["All passages", "Uncertain only", "All unconfirmed", "Confirmed only",
                            "Voice matches", "Different speaker suggested"])
        self.mode.activated.connect(self._filter)
        self.replay = button("Replay passage", self._play)
        self.pause = button("Pause", self._toggle_preview)
        self.preview.playingChanged.connect(lambda playing: self.pause.setText("Pause" if playing else "Play"))
        jump = button("Go to #…", self._jump)
        jump.setShortcut("Ctrl+G")
        jump.setToolTip("Go to a passage by number (Ctrl+G)")
        row(layout, QLabel("Check passages"), self.mode, jump, None, self.replay, self.pause)
        self.listing = QTableView()
        self.model = PassageModel(self)
        self.listing.setModel(self.model)
        self.listing.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.listing.setSelectionMode(QAbstractItemView.SingleSelection)
        self.listing.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.listing.setShowGrid(False)
        self.listing.setWordWrap(False)
        self.listing.verticalHeader().hide()
        self.listing.verticalHeader().setDefaultSectionSize(max(26, self.fontMetrics().height() + 8))
        header = self.listing.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(True)
        for col, width in enumerate((54, 115, 205, 182, 185, 220)):
            self.listing.setColumnWidth(col, width)
        self.listing.setAlternatingRowColors(True)
        self.listing.selectionModel().currentRowChanged.connect(lambda *_: self._select(self._current()))
        self.listing.doubleClicked.connect(lambda _: self._play())
        layout.addWidget(self.listing, 1)
        self.scrub = QSlider(Qt.Horizontal)
        self.scrub.setAccessibleName("Position within this passage")
        self.scrub.sliderPressed.connect(self._stop)
        self.scrub.sliderReleased.connect(self._seek)
        self.clock = QLabel()
        self.split = button("Split here", self._split)
        self.split.setToolTip("Split a passage at the slider to assign its second part to a different speaker")
        self.scrub.valueChanged.connect(self._clock)
        row(layout, self.clock, self.scrub, self.split)
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.setWordWrap(True)
        self.detail.setMinimumHeight(45)
        layout.addWidget(self.detail)
        self.assignment = voice_picker(260)
        self.assignment.setAccessibleName("Who spoke here?")
        self.confirm = button("Confirm && next", self._confirm)
        self.confirm.setShortcut("Ctrl+Return")
        self.confirm.setToolTip("Confirm this passage and play the next one (Ctrl+Enter)")
        self.assignment.currentIndexChanged.connect(
            lambda index: self.confirm.setEnabled(index >= 0 and self._current() >= 0))
        self.confirm.setObjectName("playSelected")
        self.reopen = button("Undo confirmation", self._reopen)
        self.reopen.setToolTip("Mark the selected passage as unconfirmed and stop using it as an example.")
        self.files = button("Speaker files…", self._files)
        self.files.setToolTip("Open, locate or export the speaker-labelled transcript, subtitles and passage times")
        row(layout, QLabel("Who spoke here?"), self.assignment, self.confirm, self.reopen, None,
            self.files, button("Done", self.accept))
        footer = QLabel("Names apply to a group. Voice matches are suggestions. Listen before confirming each passage.")
        footer.setWordWrap(True)
        footer.setObjectName("summary")
        layout.addWidget(footer)
        self.preview.errorOccurred.connect(lambda *_: self.detail.setText("Cannot play this example. " + self.preview.errorString()))
        self.preview.setSource(QUrl.fromLocalFile(str(path)))
        self._refresh()
        self._select_example(self.review.groups[0] if self.review.groups else 0)
        QTimer.singleShot(0, self, self._show_current)
        self._start_job()

    def _files(self):
        self._stop()
        number = self.group.currentData()
        if number and self.name.text().strip() != self.review.names.get(number, ""):
            QMessageBox.information(self, "Unsaved speaker name", "Press Enter to save the name before opening files.")
            self.name.setFocus()
            return
        if self.parent().speaker_key != self.key:
            QMessageBox.warning(self, "Recording changed", "Reopen the recording before exporting.")
            return
        self.parent()._caption_context_menu(self.files.mapToGlobal(self.files.rect().bottomLeft()), parent=self)

    def _choose_set(self):
        self._stop()
        options = ["This recording only", *voice_sets(self.conn)]
        current = options.index(self.review.voice_set) if self.review.voice_set in options else 0
        name, ok = QInputDialog.getItem(
            self, "Local voice set",
            "Choose a set or type a new set name.\n"
            "Only recordings in this set share confirmed examples of named speakers.\n"
            "Use the same unique name for the same person. Choose This recording only to leave.",
            options, current, True)
        if not ok:
            return
        name = " ".join(name.split())[:90]
        name = next((v for v in options if v.casefold() == name.casefold()), name)
        self.review.voice_set = "" if name == options[0] else name
        self._settings_changed()

    def _toggle_learning(self, enabled):
        if not enabled:
            if QMessageBox.question(
                    self, "Turn off voice matching?",
                    "Clear local voice features for this recording and leave its voice set? "
                    "Names and confirmed passages will be kept.",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                self.learn.setChecked(True)
                return
            self._cancel_job()
            self.vectors.clear()
            self.review.voice_set = ""
        self.review.learning = enabled
        self._settings_changed()

    def _settings_changed(self):
        i = self._current()
        self.shared = references(self.conn, self.key, self.review.voice_set)
        if self._save():
            self._next_visible(max(0, i))
            self._start_job()

    def _cancel_job(self):
        job, self.job = self.job, None
        if job is not None:
            job.kill()
            job.waitForFinished(3000)
            job.deleteLater()

    def _start_job(self):
        if not self.review.learning or self.job is not None:
            return
        missing = sorted(set(self.spans.values()) - self.vectors.keys())
        if not missing:
            return
        self.match_status.setText("Preparing voice matches locally… You can keep reviewing.")
        job = self.job = QProcess(self)

        def status():
            if self.job is not job:
                return
            for line in bytes(job.readAllStandardError()).splitlines():
                parts = line.split()
                if len(parts) == 3 and parts[0] == b"progress" and parts[1].isdigit():
                    self.match_status.setText(f"Preparing local voice matches  {int(parts[1])}/{len(missing)}"
                                              "    ·    You can keep reviewing.")

        def finished(*_):
            if self.job is not job:
                return
            self.job = None
            job.deleteLater()
            width = VECTOR_SIZE * 4
            raw = bytes(job.readAllStandardOutput())
            if job.exitStatus() != QProcess.NormalExit or job.exitCode() or len(raw) != width * len(missing):
                self.match_status.setText("Voice matching unavailable. Check the speaker model and audio track. "
                                          "You can still confirm passages manually.")
                return
            try:
                if source_key(self.path) != self.key:
                    raise ValueError("Recording changed during voice matching. Reopen it to continue.")
                vectors = {span: raw[k * width:(k + 1) * width] for k, span in enumerate(missing)}
                if not cache_vectors(self.conn, self.key, self.review.revision, vectors):
                    raise ValueError("Review changed in another window. Reopen Confirm speakers.")
            except (OSError, sqlite3.Error, ValueError) as error:
                self.match_status.setText(f"Could not save local voice features. {error}")
                return
            self.vectors.update(vectors)
            i = self._current()
            self._match()
            if i in self.model.indices:
                self._highlight(i)
                self._offer(i, preselect=False)
            else:
                self._next_visible(0)
            # A split made while the job was running may need two new samples.
            self._start_job()

        job.readyReadStandardError.connect(status)
        job.finished.connect(finished)
        job.errorOccurred.connect(lambda error: finished() if error == QProcess.FailedToStart else None)
        job.start(sys.executable, [str(Path(__file__).with_name("speaker_diarization.py")),
                                   "--voice-samples", str(self.path)])
        job.write(json.dumps(missing).encode())
        job.closeWriteChannel()

    def _collect_snippets(self):
        self.snippets = defaultdict(list)
        for _, _, text, hits in overlaps(self.review.turns, self.cues):
            for i in hits:
                self.snippets[i].append(text)

    def _refresh(self):
        self.labels = self.review.labels
        self.colours = {n: voice_colour(self.review.colours[n], self.parent().theme) for n in self.labels}
        self.icons = {n: voice_dot(colour) for n, colour in self.colours.items()}
        turns = self.review.turns
        self.summary.setText(f"Speakers  {len(self.labels)}     ·     Uncertain  {sum(t.uncertain for t in turns)}"
                             f"     ·     Confirmed  {sum(t.confirmed for t in turns)}/{len(turns)}")
        self.voices.setVisible(bool(self.labels))
        self.set_button.setEnabled(self.review.learning)
        self.group.clear()
        self.assignment.clear()
        for number, label in self.labels.items():
            for box in (self.group, self.assignment):
                box.addItem(self.icons[number], label, number)
        self.assignment.addItem("New speaker…", -1)
        self.assignment.addItem("Unclear / no speech", 0)
        if self.labels:
            self._set_group(next(iter(self.labels)))
        self._match()

    def _match(self):
        self.matches, examples = suggest(self.review, self.spans, self.vectors, self.shared)
        self.listing.setColumnHidden(4, not self.matches)
        if self.job is None:
            scope = f"Voice set · {self.review.voice_set}" if self.review.voice_set else "This recording only"
            example_label = "example" if examples == 1 else "examples"
            match_label = "match" if len(self.matches) == 1 else "matches"
            status = (f"{scope}    ·    {examples} confirmed voice {example_label}"
                      f"    ·    {len(self.matches)} possible {match_label}")
            if not self.review.learning:
                status = "Voice matching off. Saved names and confirmations are unchanged."
            elif not examples:
                status = f"{scope}    ·    Confirm clear speech of at least 1.2 seconds to start matching voices."
            self.match_status.setText(status)
        self._apply_filter()

    def _current(self):
        row = self.listing.currentIndex().row()
        return self.model.indices[row] if 0 <= row < len(self.model.indices) else -1

    def _apply_filter(self):
        scrollbar = self.listing.verticalScrollBar()
        position = scrollbar.value()
        with QSignalBlocker(self.listing.selectionModel()):
            self.model.refresh()
        scrollbar.setValue(position)

    def _filter(self):
        self._apply_filter()
        self._next_visible(0)

    def _next_visible(self, start):
        indices = self.model.indices
        self._go(next((i for i in indices if i >= start), indices[0] if indices else -1))

    def _jump(self):
        self._stop()
        number, ok = QInputDialog.getInt(self, "Go to passage", "Passage number",
                                         max(1, self._current() + 1), 1, len(self.review.turns))
        if ok:
            if number - 1 not in self.model.indices:
                self.mode.setCurrentIndex(0)
                self._apply_filter()
            self._go(number - 1)

    def _show_current(self):
        if self.listing.currentIndex().isValid():
            self.listing.scrollTo(self.listing.currentIndex(), QAbstractItemView.EnsureVisible)

    def _highlight(self, i):
        with QSignalBlocker(self.listing.selectionModel()):
            if i >= 0:
                self.listing.selectRow(self.model.indices.index(i))
                self._show_current()
            else:
                self.listing.setCurrentIndex(QModelIndex())

    def _go(self, i):
        self._highlight(i)
        self._select(i)

    def _select(self, i):
        self._stop()
        self.reopen.setVisible(i >= 0 and self.review.turns[i].confirmed)
        for control in (self.assignment, self.confirm, self.replay, self.scrub, self.pause):
            control.setEnabled(i >= 0)
        if i < 0:
            self.split.setEnabled(False)
            self.clock.clear()
            self.detail.setText("No passages in this view. Choose All passages to review another moment.")
            return
        turn = self.review.turns[i]
        self.scrub.setRange(turn.start, turn.end)
        self.scrub.setValue(turn.start)
        self._clock(turn.start)
        if turn.speaker:
            self._set_group(turn.speaker)
        self._offer(i)
        self._play()

    def _offer(self, i, *, preselect=True):
        turn, match = self.review.turns[i], self.matches.get(i)
        target = match.target if match else turn.speaker
        if isinstance(target, str) and self.assignment.findData(target) < 0:
            self.assignment.insertItem(0, f"{target} · voice set", target)
        # A background result may arrive while the reviewer is making a choice.
        if preselect:
            choice = self.assignment.findData(target) if target or turn.confirmed else -1
            self.assignment.setCurrentIndex(choice)
            self.assignment.setPlaceholderText("Choose a speaker…")
            self.confirm.setEnabled(choice >= 0)
        stamp = f"#{i + 1}   ·   {timestamp(turn.start * 1000)} – {timestamp(turn.end * 1000)}"
        if match:
            label = self.labels.get(match.target, match.target)
            examples = "example" if match.examples == 1 else "examples"
            stamp += f"   ·   Possible match — {label} ({match.examples} confirmed {examples})"
        elif turn.confirmed:
            stamp += "   ·   ✓ Confirmed"
        else:
            stamp += "   ·   " + (turn.reason.capitalize() or "Suggested")
        self.detail.setToolTip(f"Original detection group {turn.suggested}" if turn.suggested else "Unmatched transcript")
        self.detail.setText(stamp + "\n" + " ".join(self.snippets[i])[:190])

    def _set_group(self, number):
        self.group.setCurrentIndex(self.group.findData(number))
        self.name.setText(self.review.names.get(number, ""))
        self.merge_target.clear()
        for other, label in self.labels.items():
            if other != number:
                self.merge_target.addItem(self.icons[other], label, other)
        self.merge_button.setEnabled(self.merge_target.count() > 0)
        self.merge_target.setEnabled(self.merge_target.count() > 0)

    def _choose_group(self):
        self._select_example(self.group.currentData())

    def _select_example(self, number, step=False):
        current = self._current()
        self.mode.setCurrentIndex(0)
        self._apply_filter()
        if number:
            examples = self.review.examples(number)
            offset = examples.index(current) + 1 if step and current in examples else 0
            self._go(examples[offset % len(examples)])
            self.name.setFocus()
            self.name.selectAll()
        else:
            self._next_visible(0)

    def _another(self):
        draft = self.name.text()
        self._select_example(self.group.currentData(), step=True)
        self.name.setText(draft)

    def _save(self):
        try:
            if source_key(self.path) != self.key:
                raise ValueError("The recording changed. Reopen it before reviewing speakers.")
            save_review(self.conn, self.key, self.review)
        except (sqlite3.Error, ValueError, OSError) as error:
            self._stop()
            QMessageBox.warning(self, "Could not save this change", str(error))
            self.reject()
            return False
        self._refresh()
        return True

    def _name_next(self):
        number = self.group.currentData()
        if not number:
            return
        self.review.name(number, self.name.text())
        if self._save():
            next_group = next((n for n in self.review.groups if n > number), None)
            if next_group:
                self._select_example(next_group)
            else:
                self.mode.setCurrentIndex(1 if any(t.uncertain for t in self.review.turns) else 2)
                self._filter()
                self.listing.setFocus()

    def _merge(self):
        source, target = self.group.currentData(), self.merge_target.currentData()
        self._stop()
        box = QMessageBox(self)
        box.setWindowTitle("Merge speakers?")
        box.setTextFormat(Qt.PlainText)
        box.setText(f"Move every passage from {self.review.label(source)} into {self.review.label(target)}? "
                    f"The group count will fall from {len(self.labels)} to {len(self.labels) - 1}. "
                    "The destination keeps its colour and name. Unconfirmed passages still need review.")
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        if box.exec() != QMessageBox.Yes:
            return
        self.review.merge(source, target)
        if self._save():
            self._select_example(target)

    def _reopen(self):
        i = self._current()
        if i >= 0 and self.review.turns[i].confirmed:
            self.review.turns[i].confirmed = False
            if self._save():
                self._next_visible(i)

    def _confirm(self):
        i = self._current()
        number = self.assignment.currentData()
        if i < 0 or number is None:
            return
        name = None
        if isinstance(number, str):
            name = number
        elif number == -1:
            self._stop()
            name, ok = QInputDialog.getText(self, "New speaker", "Optional speaker name")
            if not ok:
                return
        elif number and number == self.group.currentData() and self.name.isModified():
            self.review.name(number, self.name.text())
        self.review.confirm(i, number, name)
        if self._save():
            self._next_visible(i + 1)

    def _loaded(self, status):
        if status == QMediaPlayer.LoadedMedia:
            QTimer.singleShot(0, self, self._start_pending)

    def _start_pending(self):
        self.preview.setActiveVideoTrack(-1)
        if self.pending_clip is not None:
            self._play()

    def _play(self):
        i = self._current()
        if i < 0:
            return
        turn = self.review.turns[i]
        if self.preview.mediaStatus() in (QMediaPlayer.NoMedia, QMediaPlayer.LoadingMedia):
            self.pending_clip = i
            return
        self._stop()
        self.preview.setPosition(max(0, turn.start - 150))
        self.clip_end = turn.end + 150
        self.preview.play()

    def _toggle_preview(self):
        if self.preview.isPlaying():
            self._stop()
        elif self.scrub.value() >= self.scrub.maximum():
            self._play()
        else:
            self._seek()

    def _seek(self):
        self._stop()
        self.preview.setPosition(self.scrub.value())
        self.clip_end = self.scrub.maximum() + 150
        self.preview.play()

    def _clock(self, ms):
        self.clock.setText(timestamp(ms * 1000))
        self.split.setEnabled(self.scrub.minimum() + 150 <= ms <= self.scrub.maximum() - 150)

    def _split(self):
        self._stop()
        i = self._current()
        at = self.scrub.value()
        question = f"Split at {timestamp(at * 1000)}? You can then assign the second part to a different voice."
        if QMessageBox.question(self, "Split this passage?", question,
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        tail = self.review.split(i, at)
        self.spans = clean_spans(self.review.turns)
        self._collect_snippets()
        self.mode.setCurrentIndex(0)
        if self._save():
            self._go(tail)
            self._start_job()

    def _position(self, ms):
        if self.clip_end is not None and not self.scrub.isSliderDown():
            self.scrub.setValue(ms)
        if self.clip_end is not None and ms >= self.clip_end:
            self._stop()

    def _stop(self):
        self.pending_clip = self.clip_end = None
        if self.preview.isPlaying():
            self.preview.pause()

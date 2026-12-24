"""Local diarization task and listening controls for the review player."""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from PySide6.QtCore import QProcess, QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QColor
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from review_bookmarks import GOLD, source_key, timestamp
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


class SpeakerDialog(QDialog):
    def __init__(self, parent, path, conn, key, review, rows):
        super().__init__(parent)
        self.path, self.conn, self.key, self.review = path, conn, key, review
        self.setWindowTitle(f"Confirm speakers · {path.name}")
        self.resize(830, 610)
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
        self.summary.setStyleSheet("font-size: 17px; font-weight: 600; color: #85d7de")
        self.summary.setToolTip(review.model)
        layout.addWidget(self.summary)
        hint = QLabel("These are estimates. Noise and overlapping voices can split one speaker into several groups.")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.voices = QWidget()
        voice_layout = QVBoxLayout(self.voices)
        voice_layout.setContentsMargins(0, 2, 0, 6)
        self.group = QComboBox()
        self.group.setMinimumWidth(170)
        self.group.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.group.activated.connect(self._choose_group)
        self.name = QLineEdit()
        self.name.setMaxLength(90)
        self.name.setPlaceholderText("Optional name, then Enter")
        self.name.returnPressed.connect(self._name_next)
        self.save_name = button("Save name && next", self._name_next)
        self.save_name.setToolTip("Name this voice and play the next example. Confirm individual passages below.")
        row(voice_layout, self.group, self.name, self.save_name)
        self.merge_target = QComboBox()
        self.merge_target.setMinimumWidth(170)
        self.merge_target.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.merge_button = button("Merge…", self._merge)
        row(voice_layout, button("Another example", self._another), None,
            QLabel("Same voice as"), self.merge_target, self.merge_button)
        layout.addWidget(self.voices)
        self.mode = QComboBox()
        self.mode.addItems(["All passages", "Uncertain only", "All unconfirmed", "Confirmed only"])
        self.mode.activated.connect(self._filter)
        self.replay = button("Replay passage", self._play)
        self.pause = button("Pause", self._toggle_preview)
        self.preview.playingChanged.connect(lambda playing: self.pause.setText("Pause" if playing else "Play"))
        row(layout, QLabel("Check passages"), self.mode, None, self.replay, self.pause)
        self.listing = QListWidget()
        self.listing.setUniformItemSizes(True)
        self.listing.setAlternatingRowColors(True)
        self.listing.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.listing.currentRowChanged.connect(self._select)
        self.listing.itemDoubleClicked.connect(lambda _: self._play())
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
        self.assignment = QComboBox()
        self.assignment.setMinimumWidth(210)
        self.assignment.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.confirm = button("Confirm && next", self._confirm)
        self.assignment.currentIndexChanged.connect(
            lambda index: self.confirm.setEnabled(index >= 0 and self.listing.currentRow() >= 0))
        self.confirm.setObjectName("playSelected")
        row(layout, QLabel("Who spoke here?"), self.assignment, self.confirm, None, button("Done", self.accept))
        footer = QLabel("Saved locally for this recording. Names apply to the group. Confirmation applies to the selected passage.")
        footer.setWordWrap(True)
        footer.setStyleSheet("color: #afc1cf")
        layout.addWidget(footer)
        self.preview.errorOccurred.connect(lambda *_: self.detail.setText("Cannot play this example. " + self.preview.errorString()))
        self.preview.setSource(QUrl.fromLocalFile(str(path)))
        self._refresh()
        self._select_example(self.review.groups[0] if self.review.groups else 0)

    def _collect_snippets(self):
        self.snippets = defaultdict(list)
        for _, _, text, hits in overlaps(self.review.turns, self.cues):
            for i in hits:
                self.snippets[i].append(text)

    def _refresh(self):
        groups = self.review.groups
        turns = self.review.turns
        self.summary.setText(f"Estimated speakers  {self.review.estimated}     ·     Current  {len(groups)}"
                             f"     ·     Uncertain  {sum(t.uncertain for t in turns)}"
                             f"     ·     Confirmed  {sum(t.confirmed for t in turns)}/{len(turns)}")
        self.voices.setVisible(bool(groups))
        self.group.clear()
        self.assignment.clear()
        for number in groups:
            for box in (self.group, self.assignment):
                box.addItem(self.review.label(number), number)
        self.assignment.addItem("New speaker…", -1)
        self.assignment.addItem("Unclear / no speech", 0)
        if groups:
            self._set_group(groups[0])
        with QSignalBlocker(self.listing):
            self.listing.clear()
            for i, turn in enumerate(turns):
                label = self.review.label(turn.speaker)
                if not turn.speaker and turn.confirmed:
                    label = "Unclear / no speech"
                state = "✓ Confirmed" if turn.confirmed else turn.reason or "Suggested"
                stamp = timestamp(turn.start * 1000)
                snippet = " ".join(self.snippets[i])[:100]
                item = QListWidgetItem(f"{stamp}    {label}    ·    {state}    {snippet}")
                if turn.uncertain:
                    item.setForeground(QColor(GOLD))
                elif turn.confirmed:
                    item.setForeground(QColor("#82d9c2"))
                self.listing.addItem(item)
            self._apply_filter()

    def _apply_filter(self):
        mode = self.mode.currentIndex()
        for i, t in enumerate(self.review.turns):
            visible = (True, t.uncertain, not t.confirmed, t.confirmed)[mode]
            self.listing.item(i).setHidden(not visible)

    def _filter(self):
        self._apply_filter()
        self._next_visible(0)

    def _next_visible(self, start):
        n = self.listing.count()
        for j in range(n):
            i = (start + j) % n
            if not self.listing.item(i).isHidden():
                self._go(i)
                return
        self._go(-1)

    def _go(self, i):
        with QSignalBlocker(self.listing):
            self.listing.setCurrentRow(i)
        self._select(i)

    def _select(self, i):
        self._stop()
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
        self.assignment.setCurrentIndex(self.assignment.findData(turn.speaker) if turn.speaker or turn.confirmed else -1)
        self.assignment.setPlaceholderText("Choose a speaker…")
        self.confirm.setEnabled(self.assignment.currentIndex() >= 0)
        original = f"Speaker {turn.suggested}" if turn.suggested else "unmatched transcript"
        text = " ".join(self.snippets[i])[:190]
        self.detail.setText(f"{timestamp(turn.start * 1000)} – {timestamp(turn.end * 1000)}   ·   "
                            f"Original estimate — {original}   {turn.reason}\n{text}")
        self._play()

    def _set_group(self, number):
        self.group.setCurrentIndex(self.group.findData(number))
        self.name.setText(self.review.names.get(number, ""))
        self.merge_target.clear()
        for other in self.review.groups:
            if other != number:
                self.merge_target.addItem(self.review.label(other), other)
        self.merge_button.setEnabled(self.merge_target.count() > 0)
        self.merge_target.setEnabled(self.merge_target.count() > 0)

    def _choose_group(self):
        self._select_example(self.group.currentData())

    def _select_example(self, number, step=False):
        self.mode.setCurrentIndex(0)
        self._apply_filter()
        if number:
            examples = self.review.examples(number)
            current = self.listing.currentRow()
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
                    "The destination name takes priority. Unconfirmed passages will still need review.")
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        if box.exec() != QMessageBox.Yes:
            return
        self.review.merge(source, target)
        if self._save():
            self._select_example(target)

    def _confirm(self):
        i = self.listing.currentRow()
        number = self.assignment.currentData()
        if i < 0 or number is None:
            return
        name = None
        if number == -1:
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
        i = self.listing.currentRow()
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
        i = self.listing.currentRow()
        at = self.scrub.value()
        question = f"Split at {timestamp(at * 1000)}? You can then assign the second part to a different voice."
        if QMessageBox.question(self, "Split this passage?", question,
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        tail = self.review.split(i, at)
        self._collect_snippets()
        self.mode.setCurrentIndex(0)
        if self._save():
            self._go(tail)

    def _position(self, ms):
        if self.clip_end is not None and not self.scrub.isSliderDown():
            self.scrub.setValue(ms)
        if self.clip_end is not None and ms >= self.clip_end:
            self._stop()

    def _stop(self):
        self.pending_clip = self.clip_end = None
        if self.preview.isPlaying():
            self.preview.pause()

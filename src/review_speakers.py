"""Local diarization task and listening controls for the review player."""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QEvent, QModelIndex, QProcess, QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPixmap, QShortcut, QTextCursor
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSlider,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from review_bookmarks import source_key, timestamp
from index_control import paused
from review_index import IndexPill, ready
from review_theme import voice_colour
from speaker_diarization import VECTOR_SIZE
from speaker_matching import cache_vectors, clean_spans, load_vectors, name_key, references, suggest, unit, voice_sets
from speaker_review import (
    ReviewHistory,
    SpeakerReview,
    load_review,
    overlaps,
    save_review,
)


def analyze_dialog(parent, path):
    """Keep inference outside the player. Closing the progress window cancels it."""
    if not ready(parent):
        return None
    dialog = QDialog(parent)
    dialog.setWindowTitle("Confirm speakers")
    dialog.setMinimumWidth(430)
    layout = QVBoxLayout(dialog)
    status = QLabel("Reading the audio track locally…")
    layout.addWidget(IndexPill(dialog))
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
    if review is None or not review.turns:
        result = analyze_dialog(parent, path)
        if result is None:
            return
        previous = review
        review = SpeakerReview.from_analysis(result, rows)
        if not review.turns:
            QMessageBox.information(parent, "No speech detected",
                                    "No voices were detected. Try transcribing the audio first to review missed passages.")
            return
        if source_key(path) != key:
            raise ValueError("Recording changed during analysis. Reopen the recording and try again.")
        if previous:
            review.revision = previous.revision
            review.corrections = previous.corrections
            ReviewHistory(conn, key, review).commit()
        else:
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


def edit_words(parent, review, rows):
    """Pick exactly one timed cue even when a passage spans multiple lines."""
    if not rows:
        return False
    if len(rows) > 1:
        options = [f"{i+1}  ·  {timestamp(round(r['start']*1_000_000))}  {r['text'][:85]}"
                   for i, r in enumerate(rows)]
        selected, ok = QInputDialog.getItem(parent, "Edit words", "Choose a transcript line", options, 0, False)
        if not ok:
            return False
        cue = rows[options.index(selected)]
    else:
        cue = rows[0]
    text, ok = QInputDialog.getMultiLineText(
        parent, "Edit transcript words",
        f"{timestamp(round(cue['start']*1_000_000))} – {timestamp(round(cue['end']*1_000_000))}\n"
        "Correct this line. The original transcript is kept.", cue["text"])
    if not ok or text == cue["text"]:
        return False
    try:
        review.edit_words(cue, text)
    except ValueError as error:
        QMessageBox.information(parent, "Edit words", str(error))
        return False
    return True


class SplitDialog(QDialog):
    """Preview both sides before committing the speaker and optional word boundary together."""

    def __init__(self, parent, i, at):
        super().__init__(parent)
        self.setWindowTitle(f"Split and assign · passage #{i + 1}")
        self.setMinimumWidth(560)
        self.turn = t = parent.review.turns[i]
        self.result_parts = None
        layout = QVBoxLayout(self)
        self.when = QDoubleSpinBox()
        self.when.setDecimals(3)
        self.when.setRange(.15, (t.end - t.start - 150) / 1000)
        self.when.setSingleStep(.05)
        self.when.setSuffix(" s")
        if not t.start + 150 <= at <= t.end - 150:
            at = (t.start + t.end) // 2
        self.when.setValue((at - t.start) / 1000)
        self.stamp = QLabel()
        row(layout, QLabel("Split after"), self.when, self.stamp, None)
        self.pickers = []
        for side, title in enumerate(("First part", "Second part")):
            box = voice_picker(250)
            box.addItem("Review later" if side else "Keep current assignment", None)
            for number, label in parent.labels.items():
                box.addItem(parent.icons[number], label, number)
            box.addItem("New speaker…", -1)
            box.addItem("Unclear / no speech", 0)
            self.pickers.append(box)
            row(layout, QLabel(title), box, None, button("Listen", lambda checked=False, s=side: self._listen(s)))
        self.line = QComboBox()
        self.line.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.divide = QCheckBox("Split these words at the text cursor")
        self.words = QPlainTextEdit()
        self.words.setReadOnly(True)
        self.words.setMaximumHeight(130)
        self.words.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        for widget in (self.line, self.divide, self.words, self.hint):
            layout.addWidget(widget)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Save split")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.when.valueChanged.connect(self._update)
        self.line.currentIndexChanged.connect(self._load_line)
        self.finished.connect(parent._stop)
        self._update()

    def cut(self):
        return self.turn.start + round(self.when.value() * 1000)

    def _listen(self, side):
        a, b = (self.cut(), self.turn.end) if side else (self.turn.start, self.cut())
        self.parent()._start_clip(a, b, a)

    def _update(self):
        at = self.cut()
        self.stamp.setText(timestamp(at * 1000))
        crossing = [r for r in self.parent().text_rows if round(r["start"]*1000) < at < round(r["end"]*1000)]
        if getattr(self, "crossing", None) == crossing:
            return
        self.crossing = crossing
        with QSignalBlocker(self.line):
            self.line.clear()
            self.line.addItems([r["text"][:85] for r in crossing])
        self.line.setVisible(len(crossing) > 1)
        self.words.setVisible(bool(crossing))
        self.divide.setVisible(bool(crossing))
        self.hint.setText("Click between the two speakers’ words, then check the box to divide this subtitle too. "
                          "Leave it unchecked to keep one shared subtitle." if crossing else
                          "No subtitle crosses this time. Existing words will stay in place.")
        self._load_line()

    def _load_line(self):
        self.divide.setChecked(False)
        if self.crossing:
            self.words.setPlainText(self.crossing[self.line.currentIndex()]["text"])

    def _accept(self):
        self.parent()._stop()
        self.word_split = None
        if self.divide.isChecked():
            cursor = self.words.textCursor()
            cursor.clearSelection()
            right = QTextCursor(cursor)
            cursor.movePosition(QTextCursor.Start, QTextCursor.KeepAnchor)
            right.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
            parts = [c.selectedText().replace("\u2029", "\n").strip() for c in (cursor, right)]
            if not all(parts):
                QMessageBox.information(self, "Split words", "Click between the first and second speaker’s words.")
                return
            self.word_split = self.crossing[self.line.currentIndex()], *parts
        choices = []
        for box in self.pickers:
            number, name = box.currentData(), None
            if number == -1:
                name, ok = QInputDialog.getText(self, "New speaker", "Optional speaker name")
                if not ok:
                    return
                name = name.strip()[:90]
            choices.append((number, name))
        self.result_parts = choices
        self.accept()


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
                return d.labels.get(number, f"{number} · saved voice")
            return ""
        return " ".join(d.snippets[i])


class SpeakerDialog(QDialog):
    def __init__(self, parent, path, conn, key, review, rows):
        super().__init__(parent)
        self.path, self.conn, self.key, self.review = path, conn, key, review
        self.history = ReviewHistory(conn, key, review)
        self.setWindowTitle(f"Confirm speakers · {path.name}")
        self.resize(1160, 760)
        self.job = None
        self.matches = {}
        self.vectors = load_vectors(conn, key) if review.learning else {}
        self.shared = self._references()
        self.spans = clean_spans(review.turns)
        self.finished.connect(self._cancel_job)
        self.clip_end = None
        self.clip_start = None
        self.comparing = False
        self.pending_clip = None
        self.selection = None
        self.recent = []
        self.preview = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.preview.setAudioOutput(self.audio)
        self.preview.positionChanged.connect(self._position)
        self.preview.mediaStatusChanged.connect(self._loaded)
        self.finished.connect(self._stop)
        self.source_rows = rows
        self._collect_snippets()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 14)
        layout.setSpacing(9)
        self.summary = QLabel()
        self.summary.setObjectName("speakerTitle")
        self.summary.setToolTip(f"Original estimate · {review.estimated} groups\n{review.model}")
        self.learn = QCheckBox("Learn from confirmations")
        self.learn.setChecked(review.learning)
        self.learn.setToolTip("Compare isolated speech with confirmed examples and remembered voices on this computer. "
                              "Turn off to clear cached voice features for this recording.")
        self.learn.clicked.connect(self._toggle_learning)
        self.set_button = button("Voice set…", self._choose_set)
        self.set_button.setToolTip("Optionally match named speakers across selected recordings on this computer.")
        self.undo = button("Undo", self._undo)
        self.redo = button("Redo", self._redo)
        for sequence, action in (("Ctrl+Z", self._undo), ("Ctrl+Shift+Z", self._redo), ("Ctrl+Y", self._redo)):
            QShortcut(QKeySequence(sequence), self, activated=action)
        self.index_pill = IndexPill(self)
        self.index_pill.resumed.connect(self._start_job)
        row(layout, self.summary, None, self.index_pill, self.undo, self.redo, self.learn, self.set_button)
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
        self.name.setPlaceholderText("Name this entire group, then Enter")
        self.name.installEventFilter(self)
        self.name.returnPressed.connect(self._name_next)
        self.save_name = button("Rename group && next", self._name_next)
        self.save_name.setToolTip("Name this voice and play the next example. Confirm individual passages below.")
        row(voice_layout, QLabel("Whole group"), self.group, self.name, self.save_name)
        self.remember = QCheckBox("Remember voice")
        self.remember.setToolTip("Use this named speaker’s confirmed examples for suggestions in other recordings on this computer")
        self.remember.clicked.connect(self._remember_voice)
        self.merge_target = voice_picker(232)
        self.merge_target.setAccessibleName("Merge into speaker")
        self.merge_button = button("Merge…", self._merge)
        row(voice_layout, button("Another example", self._another), self.remember, None,
            QLabel("Same voice as"), self.merge_target, self.merge_button)
        layout.addWidget(self.voices)
        self.mode = QComboBox()
        self.mode.addItems(["All passages", "Uncertain only", "All unconfirmed", "Confirmed only",
                            "Voice matches", "Different speaker suggested"])
        self.mode.activated.connect(self._filter)
        self.replay = button("Replay", self._play)
        self.replay.setToolTip("Replay the passage or marked section (R)")
        self.context = button("Hear context", self._context)
        self.context.setToolTip("Listen with 1.5 seconds on each side. This leaves your marks unchanged.")
        self.compare = button("Compare", self._compare)
        self.compare.setToolTip("Hear a different confirmed example of the chosen voice, then this passage. "
                                "Requires clear speech from that person in this recording.")
        self.loop = QCheckBox("Loop")
        self.speed = QComboBox()
        self.speed.setAccessibleName("Listening speed")
        for rate in (.6, .8, 1., 1.25, 1.5):
            self.speed.addItem(f"{rate:g}×", rate)
        self.speed.setCurrentIndex(2)
        self.speed.currentIndexChanged.connect(lambda: self.preview.setPlaybackRate(self.speed.currentData()))
        self.pause = button("Play", self._toggle_preview)
        self.preview.playingChanged.connect(lambda playing: self.pause.setText("Pause" if playing else "Play"))
        jump = button("Go to #…", self._jump)
        jump.setShortcut("Ctrl+G")
        jump.setToolTip("Go to a passage by number (Ctrl+G)")
        row(layout, QLabel("Check passages"), self.mode, jump, None, self.speed, self.loop, self.compare, self.context,
            self.replay, self.pause)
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
        self.listing.installEventFilter(self)
        self.listing.setContextMenuPolicy(Qt.CustomContextMenu)
        self.listing.customContextMenuRequested.connect(self._passage_menu)
        self.listing.setToolTip("Right-click to change just this passage. Use [ and ] to mark a shorter section.")
        layout.addWidget(self.listing, 1)
        self.scrub = QSlider(Qt.Horizontal)
        self.scrub.setAccessibleName("Position within this passage")
        self.scrub.sliderPressed.connect(self._begin_seek)
        self.scrub.sliderReleased.connect(self._end_seek)
        self.clock = QLabel()
        self.split = button("Split && assign…", self._split)
        self.split.setToolTip("Choose the change of speaker, listen to each part and split its words")
        self.edit = button("Edit words…", self._edit_words)
        self.edit.setShortcut("F2")
        self.edit.setToolTip("Correct the words in a timed line (F2)")
        self.scrub.valueChanged.connect(self._clock)
        row(layout, self.clock, self.scrub, self.edit, self.split)
        self.mark_in = button("Set start  [", lambda: self._mark(True))
        self.mark_out = button("Set end  ]", lambda: self._mark(False))
        self.clear_marks = button("Clear marks", self._clear_marks)
        self.range_label = QLabel()
        self.range_label.setObjectName("accentTitle")
        row(layout, self.mark_in, self.mark_out, self.clear_marks, self.range_label, None)
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.setWordWrap(True)
        self.detail.setMinimumHeight(45)
        layout.addWidget(self.detail)
        self.assignment = voice_picker(220)
        self.assignment.setAccessibleName("Who spoke here?")
        self.confirm = button("Confirm && next", self._confirm)
        self.confirm.setShortcut("Ctrl+Return")
        self.confirm.setToolTip("Confirm this passage and play the next one (Ctrl+Enter)")
        self.apply = button("Apply here", lambda: self._confirm(advance=False))
        self.apply.setToolTip("Confirm only this passage or marked section and stay here")
        self.assignment.currentIndexChanged.connect(self._enable_assignment)
        self.confirm.setObjectName("playSelected")
        self.reopen = button("Reopen", self._reopen)
        self.reopen.setToolTip("Mark the selected passage as unconfirmed and stop using it as an example.")
        self.files = button("Speaker files…", self._files)
        self.files.setToolTip("Open, locate or export the speaker-labelled transcript, subtitles and passage times")
        self.scope_label = QLabel("This passage")
        row(layout, self.scope_label, self.assignment, self.apply, self.confirm, self.reopen, None,
            self.files, button("Done", self.accept))
        footer = QLabel("Right-click a row to change its speaker.   ↑ ↓  Navigate     Space  Pause / play     R  Replay     Ctrl+Enter  Confirm & next     Ctrl+Z  Undo")
        footer.setWordWrap(True)
        footer.setObjectName("summary")
        layout.addWidget(footer)
        self.preview.errorOccurred.connect(lambda *_: self.detail.setText("Cannot play this example. " + self.preview.errorString()))
        self.preview.setSource(QUrl.fromLocalFile(str(path)))
        self._refresh()
        if any(t.confirmed for t in self.review.turns):
            self._go(next((i for i, t in enumerate(self.review.turns) if not t.confirmed), 0))
            self.listing.setFocus()
        else:
            self._select_example(self.review.groups[0] if self.review.groups else 0)
        QTimer.singleShot(0, self, self._show_current)
        self._start_job()

    def eventFilter(self, widget, event):
        if event.type() == QEvent.KeyPress:
            key, mods = event.key(), event.modifiers()
            if widget is self.name and not self.name.isModified():
                # A name just loaded from the catalog has no text-edit history.
                if mods == Qt.ControlModifier and key == Qt.Key_Z:
                    self._undo()
                    return True
                if (mods == Qt.ControlModifier and key == Qt.Key_Y or
                        mods == (Qt.ControlModifier | Qt.ShiftModifier) and key == Qt.Key_Z):
                    self._redo()
                    return True
            if widget is self.listing and mods == Qt.NoModifier:
                shortcuts = {Qt.Key_Space: self.pause, Qt.Key_R: self.replay,
                             Qt.Key_BracketLeft: self.mark_in, Qt.Key_BracketRight: self.mark_out}
                if key in shortcuts:
                    if not event.isAutoRepeat():
                        shortcuts[key].click()
                    return True
        return super().eventFilter(widget, event)

    def _references(self):
        if not self.review.learning:
            return {}
        return references(self.conn, self.key, self.review.voice_set, include_remembered=True)

    def _remember_voice(self, checked):
        self._stop()
        number = self.group.currentData()
        if checked:
            name = self.name.text().strip()
            if not name:
                name, ok = QInputDialog.getText(self, "Remember voice", "Unique name for this whole speaker group")
                name = name.strip()[:90] if ok else ""
            if not name:
                self.remember.setChecked(False)
                return
            if any(n != number and name_key(value) == name_key(name) for n, value in self.review.names.items()):
                self.remember.setChecked(False)
                QMessageBox.information(self, "Remember voice", "Choose a unique name to avoid mixing up two groups.")
                self.name.setFocus()
                return
            rename = name != self.review.names.get(number)
            box = QMessageBox(self)
            box.setTextFormat(Qt.PlainText)
            box.setWindowTitle("Remember voice on this computer?")
            prompt = f"Name the whole group {name} and use" if rename else "Use"
            box.setText(f"{prompt} confirmed, isolated speech from {name} in this recording to suggest that name "
                        "in other recordings with learning enabled, even outside a voice set? "
                        "Only this group is shared locally. Uncheck Remember voice to stop sharing it.")
            box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
            box.setDefaultButton(QMessageBox.No)
            if box.exec() != QMessageBox.Yes:
                self.remember.setChecked(False)
                return
            self.review.remembered.add(number)
            if rename:
                self.review.name(number, name)
                current = self._current()
                if self._save("name and remember voice"):
                    self._next_visible(max(0, current))
                return
        else:
            self.review.remembered.discard(number)
        self._settings_changed()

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
        options = ["No voice set", *voice_sets(self.conn)]
        current = options.index(self.review.voice_set) if self.review.voice_set in options else 0
        name, ok = QInputDialog.getItem(
            self, "Local voice set",
            "Use the same set and a unique name per speaker to share confirmed examples.\n"
            "Choose No voice set to leave. Remember voice works across sets.",
            options, current, True)
        if not ok:
            return
        name = " ".join(name.split())[:90]
        name = next((v for v in options if v.casefold() == name.casefold()), name)
        self.review.voice_set = "" if name == options[0] or name_key(name) == "this recording only" else name
        self._settings_changed()

    def _toggle_learning(self, enabled):
        if not enabled:
            if QMessageBox.question(
                    self, "Turn off voice matching?",
                    "Clear local voice features, stop sharing remembered voices from this recording and leave its voice set? "
                    "Names and confirmed passages will be kept.",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                self.learn.setChecked(True)
                return
            self._cancel_job()
            self.vectors.clear()
            self.review.voice_set = ""
            self.review.remembered.clear()
        self.review.learning = enabled
        self._settings_changed()

    def _settings_changed(self):
        i = self._current()
        self.shared = self._references()
        if self._save():
            self._next_visible(max(0, i))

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
        if paused():
            self.match_status.setText("Voice matching paused. You can still play and correct passages.")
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

        width = VECTOR_SIZE * 4
        pending = bytearray()
        offset = 0

        def read_vectors(final=False):
            nonlocal offset
            if self.job is not job:
                return False
            pending.extend(bytes(job.readAllStandardOutput()))
            count = len(pending) // width
            if not count or count < 8 and not final:
                return True
            try:
                if offset + count > len(missing):
                    raise ValueError("Unexpected voice feature count.")
                if source_key(self.path) != self.key:
                    raise ValueError("Recording changed during voice matching. Reopen it to continue.")
                vectors = {span: bytes(pending[k * width:(k + 1) * width])
                           for k, span in enumerate(missing[offset:offset + count])}
                if not cache_vectors(self.conn, self.key, self.review.revision, vectors):
                    raise ValueError("Review changed in another window. Reopen Confirm speakers.")
            except (OSError, sqlite3.Error, ValueError) as error:
                self._cancel_job()
                self.match_status.setText(f"Could not save local voice features. {error}")
                return False
            self.vectors.update(vectors)
            del pending[:count * width]
            offset += count
            return True

        def finished(*_):
            if not read_vectors(final=True):
                return
            self.job = None
            job.deleteLater()
            if job.exitStatus() != QProcess.NormalExit or job.exitCode() or offset != len(missing) or pending:
                self.match_status.setText("Voice matching unavailable. Check the speaker model and audio track. "
                                          "You can still confirm passages manually.")
                return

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
        job.readyReadStandardOutput.connect(read_vectors)
        job.finished.connect(finished)
        job.errorOccurred.connect(lambda error: finished() if error == QProcess.FailedToStart else None)
        job.start(sys.executable, [str(Path(__file__).with_name("speaker_diarization.py")),
                                   "--voice-samples", str(self.path)])
        job.write(json.dumps(missing).encode())
        job.closeWriteChannel()

    def _collect_snippets(self):
        self.text_rows = self.review.transcript_rows(self.source_rows)
        self.snippets = defaultdict(list)
        self.line_rows = defaultdict(list)
        cues = [(round(r["start"]*1000), round(r["end"]*1000), r["text"]) for r in self.text_rows]
        for cue, (_, _, text, hits) in zip(self.text_rows, overlaps(self.review.turns, cues)):
            for i in hits:
                self.snippets[i].append(text)
                self.line_rows[i].append(cue)

    def _edit_words(self):
        i = self._current()
        self._stop()
        if i >= 0 and edit_words(self, self.review, self.line_rows[i]):
            if self._save("transcript edit", before=i):
                self._focus_passage(i)

    def _refresh(self):
        self.labels = self.review.labels
        self.colours = {n: voice_colour(self.review.colours[n], self.parent().theme) for n in self.labels}
        self.icons = {n: voice_dot(colour) for n, colour in self.colours.items()}
        turns = self.review.turns
        self.summary.setText(f"Speakers  {len(self.labels)}     ·     Uncertain  {sum(t.uncertain for t in turns)}"
                             f"     ·     Confirmed  {sum(t.confirmed for t in turns)}/{len(turns)}")
        self.voices.setVisible(bool(self.labels))
        self.set_button.setEnabled(self.review.learning)
        self.remember.setEnabled(self.review.learning)
        for redo, widget in ((False, self.undo), (True, self.redo)):
            edit = self.history.action(redo)
            widget.setEnabled(bool(edit))
            key = "Ctrl+Shift+Z or Ctrl+Y" if redo else "Ctrl+Z"
            widget.setToolTip(f"{widget.text()} {edit['label']} ({key})" if edit else f"No action to {widget.text().lower()}")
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
        self.matches, examples = suggest(self.review, self.spans, self.vectors, self.shared, include_remembered=True)
        self.listing.setColumnHidden(4, not self.matches)
        if self.job is None:
            scope = f"Voice set · {self.review.voice_set}" if self.review.voice_set else "This recording"
            if self.shared and not self.review.voice_set:
                scope += " + remembered voices"
            if self.review.remembered:
                scope += f"    ·    Remembered here  {len(self.review.remembered)}"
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

    def _go(self, i, *, autoplay=True):
        self._highlight(i)
        self._select(i, autoplay=autoplay)

    def _select(self, i, *, autoplay=True):
        self._stop()
        self._clear_marks()
        self.edit.setEnabled(bool(self.line_rows.get(i)))
        self.reopen.setVisible(i >= 0 and self.review.turns[i].confirmed)
        for control in (self.assignment, self.apply, self.confirm, self.replay, self.scrub, self.pause,
                        self.context, self.mark_in, self.mark_out):
            control.setEnabled(i >= 0)
        if i < 0:
            self.compare.setEnabled(False)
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
        if autoplay:
            self._play()

    def _enable_assignment(self, index):
        for control in (self.apply, self.confirm):
            control.setEnabled(index >= 0 and self._current() >= 0)
        self.compare.setEnabled(self._reference() is not None)

    def _reference(self):
        i, n = self._current(), self.assignment.currentData()
        if i < 0 or not n:
            return None
        return max((span for j, span in self.spans.items() if j != i and self.review.turns[j].confirmed
                    and self.review.turns[j].speaker == n), key=lambda s: s[1]-s[0], default=None)

    def _compare(self):
        reference = self._reference()
        if reference:
            start, end = reference
            self._start_clip(start, min(end, start + 4000), start, True)

    def _clear_marks(self):
        self.selection = None
        self.range_label.setText("Whole passage   ·   Mark a start or end to change just part of it.")
        self.scope_label.setText("This passage")
        self.clear_marks.setEnabled(False)
        self.reopen.setEnabled(True)

    def _mark(self, start):
        if self._current() < 0:
            return
        self._stop()
        full = self.scrub.minimum(), self.scrub.maximum()
        a, b = self.selection or full
        if start:
            a = self.scrub.value()
        else:
            b = self.scrub.value()
        if (a, b) == full:
            self._clear_marks()
            return
        if b - a < 150 or any(0 < gap < 150 for gap in (a - full[0], full[1] - b)):
            self.range_label.setText("Keep at least 0.15 seconds in each part. Previous marks kept.")
            return
        self.selection = a, b
        self.range_label.setText(f"Only  {timestamp(a * 1000)} – {timestamp(b * 1000)}   ·   {(b-a)/1000:.2f} s")
        self.scope_label.setText("Marked part")
        self.clear_marks.setEnabled(True)
        self.reopen.setEnabled(False)

    def _offer(self, i, *, preselect=True):
        turn, match = self.review.turns[i], self.matches.get(i)
        target = match.target if match else turn.speaker
        if isinstance(target, str) and self.assignment.findData(target) < 0:
            self.assignment.insertItem(0, f"{target} · saved voice", target)
        # A background result may arrive while the reviewer is making a choice.
        if preselect:
            choice = self.assignment.findData(target) if target or turn.confirmed else -1
            self.assignment.setCurrentIndex(choice)
            self.assignment.setPlaceholderText("Choose a speaker…")
            self._enable_assignment(choice)
        stamp = f"#{i + 1}   ·   {timestamp(turn.start * 1000)} – {timestamp(turn.end * 1000)}"
        if match:
            label = self.labels.get(match.target, match.target)
            examples = "example" if match.examples == 1 else "examples"
            stamp += f"   ·   Possible match — {label} ({match.examples} confirmed {examples})"
        elif turn.confirmed:
            stamp += "   ·   ✓ Confirmed"
        else:
            stamp += "   ·   " + (turn.reason.capitalize() or "Suggested")
        if turn.confirmed and turn.speaker and self.review.learning:
            source = self.spans.get(i)
            if source is None:
                stamp += "   ·   Too short or overlapping for voice matching"
            elif source in self.vectors:
                stamp += ("   ·   Voice example saved" if unit(self.vectors[source]) is not None
                          else "   ·   No usable voice")
        self.detail.setToolTip(f"Original detection group {turn.suggested}" if turn.suggested else "Unmatched transcript")
        self.detail.setText(stamp + "\n" + " ".join(self.snippets[i])[:190])

    def _set_group(self, number):
        self.group.setCurrentIndex(self.group.findData(number))
        self.remember.setChecked(number in self.review.remembered)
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

    def _save(self, label=None, *, before=None, after=None, redo=None):
        try:
            if source_key(self.path) != self.key:
                raise ValueError("The recording changed. Reopen it before reviewing speakers.")
            if redo is None:
                i = self._current() if before is None else before
                self.history.commit(label, max(0, i), after)
            else:
                after = self.history.move(redo)
        except (sqlite3.Error, ValueError, OSError) as error:
            self._stop()
            QMessageBox.warning(self, "Could not save this change", str(error))
            self.reject()
            return False
        self.spans = clean_spans(self.review.turns)
        self._collect_snippets()
        self._refresh()
        if redo is not None:
            self._focus_passage(after)
        self._start_job()
        return True

    def _focus_passage(self, i, *, autoplay=False):
        if i not in self.model.indices:
            self.mode.setCurrentIndex(0)
            self._apply_filter()
        self._go(i, autoplay=autoplay)
        self.listing.setFocus()

    def _undo(self):
        if self.history.action():
            self._stop()
            self._save(redo=False)

    def _redo(self):
        if self.history.action(True):
            self._stop()
            self._save(redo=True)

    def _name_next(self):
        number = self.group.currentData()
        if not number:
            return
        self.review.name(number, self.name.text())
        if self._save("group name"):
            next_group = next((n for n in self.review.groups if n > number), None)
            if next_group:
                self._select_example(next_group)
            else:
                self.mode.setCurrentIndex(1 if any(t.uncertain for t in self.review.turns) else 2)
                self._filter()
                self.listing.setFocus()

    def _merge(self):
        source, target = self.group.currentData(), self.merge_target.currentData()
        if not source or not target or source == target:
            return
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
        if self._save("speaker merge"):
            self._select_example(target)

    def _reopen(self):
        i = self._current()
        if i >= 0 and self.review.turns[i].confirmed:
            self.review.turns[i].confirmed = False
            if self._save(f"reopen passage #{i + 1}"):
                self._next_visible(i)

    def _confirm(self, *, advance=True):
        i, number = self._current(), self.assignment.currentData()
        if i >= 0 and number is not None:
            self._assign(i, number, self.selection, advance)

    def _assign(self, i, number, selection, advance=False):
        self._stop()
        name = None
        if isinstance(number, str):
            name = number
        elif number == -1:
            name, ok = QInputDialog.getText(self, "New speaker", "Name for this passage only (optional)")
            if not ok:
                return
            name = name.strip()[:90]
        turn = self.review.turns[i]
        start, end = selection or (turn.start, turn.end)
        try:
            edited = self.review.assign_section(i, start, end, number, name)
        except ValueError as error:
            QMessageBox.warning(self, "Could not change speaker", str(error))
            return
        label = "marked section" if selection else f"passage #{i + 1}"
        if self._save(label, before=i, after=edited):
            assigned = self.review.turns[edited].speaker
            if assigned:
                self.recent = [assigned] + [n for n in self.recent if n != assigned][:3]
            if advance:
                self._next_visible(edited + 1)
                self.listing.setFocus()
            else:
                self._focus_passage(edited)

    def _passage_menu(self, pos):
        index = self.listing.indexAt(pos)
        if not index.isValid():
            return
        i = self.model.indices[index.row()]
        if i != self._current():
            self._go(i, autoplay=False)
        menu = self._speaker_choices(i)
        try:
            menu.exec(self.listing.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()

    def _speaker_choices(self, i):
        menu = QMenu(self)
        selection = self.selection
        if selection:
            a, b = selection
            heading = f"Change only {timestamp(a * 1000)} – {timestamp(b * 1000)}"
        else:
            heading = f"Change speaker for passage #{i + 1} only"
        menu.addAction(heading).setEnabled(False)
        turn = self.review.turns[i]

        def add(target, number, label):
            action = target.addAction(label.replace("&", "&&"))
            action.setData(number)
            if number in self.icons:
                action.setIcon(self.icons[number])
            action.triggered.connect(lambda checked=False: self._assign(i, number, selection))

        # Keep frequently used and named voices reachable with one click, even for large reviews.
        best = self.matches.get(i)
        order = ([best.target] if best else []) + [turn.speaker, *self.recent, *self.review.names, *self.labels]
        choices = list(dict.fromkeys(n for n in order if n in self.labels or isinstance(n, str)))
        for j, n in enumerate(choices):
            if j == 0:
                target = menu
            if j >= 10 and (j - 10) % 15 == 0:
                target = menu.addMenu(f"More speakers  {j+1}–{min(len(choices), j+15)}")
            label = self.labels.get(n, f"{n} · saved voice")
            if best and n == best.target:
                label += "   ·   Possible match"
            if n == turn.speaker:
                label += "   ·   Current"
            add(target, n, label)
        menu.addSeparator()
        add(menu, -1, "New speaker…")
        add(menu, 0, "Unclear / no speech")
        menu.addSeparator()
        menu.addAction("Replay", self._play)
        menu.addAction("Hear context", self._context)
        menu.addAction("Edit words…", self._edit_words).setEnabled(self.edit.isEnabled())
        menu.addAction("Split and assign…", self._split).setEnabled(self.split.isEnabled())
        if turn.confirmed and not selection:
            menu.addAction("Mark passage unconfirmed", self._reopen)
        return menu

    def _loaded(self, status):
        if status == QMediaPlayer.LoadedMedia:
            QTimer.singleShot(0, self, self._start_pending)
        elif status == QMediaPlayer.EndOfMedia and self.clip_end is not None:
            self._finish_clip()

    def _start_pending(self):
        self.preview.setActiveVideoTrack(-1)
        if self.pending_clip is not None:
            self._start_clip(*self.pending_clip)

    def _play(self):
        self._listen()

    def _context(self):
        self._listen(context=True)

    def _listen(self, *, context=False, resume=False):
        if self._current() < 0:
            return
        a, b = self.selection or (self.scrub.minimum(), self.scrub.maximum())
        pad = 1500 if context else 0 if self.selection else 150
        position = self.scrub.value()
        start = max(0, a - pad)
        self._start_clip(start, b + pad, position if resume and a <= position < b else start)

    def _start_clip(self, start, end, position, comparing=False):
        self._stop()
        if self.preview.mediaStatus() in (QMediaPlayer.NoMedia, QMediaPlayer.LoadingMedia):
            self.pending_clip = (start, end, position, comparing)
            return
        self.comparing = comparing
        if comparing:
            self.compare.setText("Reference…")
        else:
            self.scrub.setValue(position)
        self.preview.setPosition(position)
        self.clip_start, self.clip_end = start, end
        self.preview.play()

    def _toggle_preview(self):
        if self.preview.isPlaying() or self.pending_clip is not None:
            self._stop()
        else:
            self._listen(resume=True)

    def _begin_seek(self):
        self.resume_seek = self.preview.isPlaying()
        self._stop()

    def _end_seek(self):
        if self.resume_seek:
            self._listen(resume=True)
        else:
            self.preview.setPosition(self.scrub.value())

    def _clock(self, ms):
        self.clock.setText(timestamp(ms * 1000))
        self.split.setEnabled(self.scrub.maximum() - self.scrub.minimum() >= 300)

    def _split(self):
        self._stop()
        i = self._current()
        at = self.scrub.value()
        if i < 0 or not self.split.isEnabled():
            return
        dialog = SplitDialog(self, i, at)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            at = dialog.cut()
            if dialog.word_split:
                cue, left, right = dialog.word_split
                self.review.edit_words(cue, left, split_at=at, second=right)
            tail = self.review.split(i, at)
            for index, (number, name) in zip((i, tail), dialog.result_parts):
                if number is not None:
                    self.review.confirm(index, number, name)
        finally:
            dialog.deleteLater()
        if self._save("split passage", before=i, after=tail):
            self._focus_passage(tail, autoplay=True)

    def _position(self, ms):
        if self.clip_end is not None and not self.comparing and not self.scrub.isSliderDown():
            self.scrub.setValue(ms)
        if self.clip_end is not None and ms >= self.clip_end:
            self._finish_clip()

    def _finish_clip(self):
        start, end, comparing = self.clip_start, self.clip_end, self.comparing
        self._stop()
        if comparing:
            self._play()
        elif self.loop.isChecked() and start is not None:
            self._start_clip(start, end, start)

    def _stop(self):
        self.pending_clip = self.clip_start = self.clip_end = None
        if self.comparing:
            self.comparing = False
            self.compare.setText("Compare")
        if self.preview.isPlaying():
            self.preview.pause()

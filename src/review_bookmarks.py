"""User bookmarks for the local review player, independent of generated analysis."""
from __future__ import annotations

import html
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygon
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QToolTip,
)

GOLD = "#ffd05a"


def source_key(path: Path):
    """Keep a replacement file at the same path separate from the previous recording."""
    stat = path.stat()
    return str(path), stat.st_size, stat.st_mtime_ns


def timestamp(us):
    seconds, ms = divmod((us + 500) // 1000, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{ms:03}"


@dataclass(frozen=True)
class Bookmark:
    id: int
    position_us: int
    title: str
    note: str
    in_events: bool
    revision: int

    @property
    def summary(self):
        return f"{timestamp(self.position_us)}   {self.title}"

    @property
    def tooltip(self):
        return "<qt>" + html.escape(self.summary + ("\n" + self.note if self.note else "")).replace("\n", "<br>") + "</qt>"

    def as_event(self):
        seconds = self.position_us / 1_000_000
        return {"kind": "bookmark", "start": seconds, "end": seconds, "label": self.title, "bookmark": self}


def load_bookmarks(conn, key):
    return [Bookmark(*row) for row in conn.execute("""
        SELECT id, position_us, title, note, in_events, revision FROM review_bookmarks
        WHERE path=? AND size_bytes=? AND mtime_ns=? ORDER BY position_us
    """, key)]


def save_bookmark(conn, key, position_us, title, note="", in_events=True, *, previous=None):
    title = title.strip()
    if not title:
        raise ValueError("Enter a bookmark name.")
    values = (title, note.strip(), int(in_events))
    with conn:
        if previous is None:
            conn.execute("""
                INSERT INTO review_bookmarks
                (path, size_bytes, mtime_ns, position_us, title, note, in_events)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (*key, position_us, *values))
        else:
            result = conn.execute("""
                UPDATE review_bookmarks SET title=?, note=?, in_events=?,
                       revision=revision+1, updated_at=CURRENT_TIMESTAMP
                WHERE path=? AND size_bytes=? AND mtime_ns=? AND id=? AND revision=?
            """, (*values, *key, previous.id, previous.revision))
            if not result.rowcount:
                raise ValueError("This bookmark changed in another window. Open it again.")


def delete_bookmark(conn, key, bookmark):
    with conn:
        result = conn.execute("""
            DELETE FROM review_bookmarks
            WHERE path=? AND size_bytes=? AND mtime_ns=? AND id=? AND revision=?
        """, (*key, bookmark.id, bookmark.revision))
        if not result.rowcount:
            raise ValueError("This bookmark changed in another window. Open it again.")


class BookmarkDialog(QDialog):
    def __init__(self, parent, path, position_us, previous=None):
        super().__init__(parent)
        self.remove = False
        self.setWindowTitle("Edit bookmark" if previous else "Bookmark this frame")
        form = QFormLayout(self)
        target = QLabel()
        target.setTextFormat(Qt.PlainText)
        target.setWordWrap(True)
        target.setText(path.name)
        form.addRow("Recording", target)
        stamp = QLabel(timestamp(position_us))
        stamp.setObjectName("bookmarkStamp")
        form.addRow("Time", stamp)
        self.title = QComboBox()
        self.title.setEditable(True)
        self.title.setInsertPolicy(QComboBox.NoInsert)
        self.title.addItems(["Leave room", "Return to room"])
        self.title.setCurrentIndex(-1)
        self.title.setMinimumWidth(340)
        self.title.lineEdit().setPlaceholderText("Name this moment or choose a suggestion")
        self.title.lineEdit().setMaxLength(200)
        self.title.setEditText(previous.title if previous else "")
        form.addRow("Name", self.title)
        self.note = QPlainTextEdit()
        self.note.setPlaceholderText("Optional notes about this moment")
        self.note.setPlainText(previous.note if previous else "")
        self.note.setTabChangesFocus(True)
        self.note.setFixedHeight(90)
        form.addRow("Notes", self.note)
        self.in_events = QCheckBox("Show in Analysis events")
        self.in_events.setChecked(bool(previous.in_events) if previous else True)
        form.addRow("", self.in_events)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        save = buttons.button(QDialogButtonBox.Save)
        save.setEnabled(bool(self.title.currentText().strip()))
        self.title.currentTextChanged.connect(lambda s: save.setEnabled(bool(s.strip())))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        if previous:
            delete = buttons.addButton("Delete bookmark…", QDialogButtonBox.DestructiveRole)
            delete.clicked.connect(self._confirm_delete)
        form.addRow(buttons)
        self.title.setFocus()

    def _confirm_delete(self):
        if QMessageBox.question(self, "Delete bookmark?", "Remove this bookmark and its notes?",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self.remove = True
            self.accept()


class BookmarkTimeline(QSlider):
    """Keep the upper part of the slider for flags and the handle free for dragging."""
    jump = Signal(object)
    edit = Signal(object)
    durationChanged = Signal()

    def __init__(self, parent):
        super().__init__(Qt.Horizontal, parent)
        self.bookmarks = []
        self.duration_ms = 0
        self.setRange(0, 1)
        self.setMinimumHeight(32)
        self.setAccessibleName("Playback timeline")
        self.setMouseTracking(True)
        self.setToolTip("Drag to seek. Click a yellow marker to pause there or right-click to edit it.")

    def set_bookmarks(self, bookmarks):
        self.bookmarks = bookmarks
        self.update()

    def set_duration(self, ms):
        if self.duration_ms != ms:
            self.duration_ms = ms
            self.setMaximum(max(1, min(ms, 2_147_483_647)))
            self.setSingleStep(1000)
            self.setPageStep(5000)
            self.durationChanged.emit()
            self.update()

    def limits(self):
        """Use the active Qt style's actual seekable range for pins and analysis bands."""
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        def center(value):
            opt.sliderPosition = value
            rect = self.style().subControlRect(QStyle.CC_Slider, opt, QStyle.SC_SliderHandle, self)
            return rect.center().x()
        return center(self.minimum()), center(self.maximum())

    def _pins(self):
        if not self.duration_ms or not self.bookmarks:
            return
        start, end = self.limits()
        for mark in self.bookmarks:
            fraction = min(1, mark.position_us / (self.duration_ms * 1000))
            yield mark, round(start + fraction * (end - start))

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing)
            painter.setBrush(QColor(GOLD))
            for _, x in self._pins():
                painter.setPen(QPen(QColor(GOLD), 2))
                painter.drawLine(x, 7, x, self.height()//2 + 3)
                painter.setPen(QPen(QColor("#704500"), 1))
                painter.drawPolygon(QPolygon([QPoint(x-5, 2), QPoint(x+5, 2), QPoint(x, 11)]))
        finally:
            painter.end()

    def _near(self, pos):
        if pos.y() > self.height()//2 - 3:
            return None
        return min(((abs(x - pos.x()), mark) for mark, x in self._pins() if abs(x - pos.x()) <= 6),
                   key=lambda pair: pair[0], default=(0, None))[1]

    def mouseMoveEvent(self, event):
        if not self.isSliderDown():
            mark = self._near(event.position())
            if mark:
                self.setCursor(Qt.PointingHandCursor)
                QToolTip.showText(event.globalPosition().toPoint(), mark.tooltip, self)
            else:
                self.unsetCursor()
                QToolTip.hideText()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event):
        mark = self._near(event.position())
        if mark and event.button() in (Qt.LeftButton, Qt.RightButton):
            QToolTip.hideText()
            event.accept()
            (self.jump if event.button() == Qt.LeftButton else self.edit).emit(mark)
            return
        super().mousePressEvent(event)

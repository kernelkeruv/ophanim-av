"""Time-aligned detection bands for the review player's seek bar."""
from __future__ import annotations

import html
import json
import math
import sqlite3
from bisect import bisect_left, bisect_right
from contextlib import closing
from dataclasses import dataclass
from itertools import accumulate

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import QMenu, QToolTip, QWidget

from review_bookmarks import timestamp

# Keep event colours independent of the playback controls and personal theme.
LANES = {
    "motion": ("Motion", "#ffda32"),
    "person": ("Person", "#36df82"),
    "object": ("Object", "#54bbff"),
    "scene": ("Scene", "#ba95ff"),
    "cry": ("Possible cry", "#ff6bae"),
    "loud": ("Loud sound", "#ff903c"),
}
ROW = 10


def lane_for(kind, label):
    if kind == "object" and label.strip().casefold() == "person":
        return "person"
    return kind


@dataclass(frozen=True, slots=True)
class Detection:
    start: int
    end: int
    label: str
    score: float | None = None
    db: float | None = None

    @property
    def summary(self):
        text = timestamp(self.start * 1000)
        if self.end > self.start:
            text += " – " + timestamp(self.end * 1000)
        text += "   " + self.label
        if self.db is not None:
            text += f" · {self.db:.1f} dBFS"
        if self.score is not None:
            text += f" · score {self.score:.2f}"
        return text


class Lane:
    def __init__(self, points):
        self.points = points
        self.starts = [p.start for p in points]
        self.ends = list(accumulate((p.end for p in points), max))

    def near(self, ms, tolerance):
        # An earlier interval can remain active past many later point detections.
        a = bisect_left(self.ends, ms - tolerance)
        b = bisect_right(self.starts, ms + tolerance)
        candidates = [p for p in self.points[a:b] if p.end >= ms - tolerance]
        candidates.sort(key=lambda p: (max(p.start - ms, ms - p.end, 0), abs(ms - p.start)))
        return candidates


def load_lanes(conn, media_id, cancelled=lambda: False):
    """The event tab's display limit and search never truncate the timeline."""
    grouped = {key: [] for key in LANES}
    rows = conn.execute("""
        SELECT start, end, kind, label, confidence, CASE WHEN kind='loud' THEN metadata_json END
        FROM events WHERE media_id=? AND kind IN ('object','person','motion','scene','cry','loud')
        ORDER BY start
    """, (media_id,))
    for i, (start, end, kind, label, score, metadata) in enumerate(rows):
        if i % 1024 == 0 and cancelled():
            return {}
        if not math.isfinite(start) or not math.isfinite(end) or end < 0:
            continue
        lane = lane_for(kind, label)
        if lane != "object":
            label = "Possible crying" if lane == "cry" else LANES[lane][0]
        db = None
        if metadata:
            try:
                db = float(json.loads(metadata)["rms_dbfs"])
            except (TypeError, ValueError, KeyError):
                pass
        first = max(0, round(start * 1000))
        grouped[lane].append(Detection(first, max(first, round(end * 1000)), label, score, db))
    return {key: Lane(points) for key, points in grouped.items() if points}


class TimelineReader(QThread):
    def __init__(self, parent, db, media_id):
        super().__init__(parent)
        self.db, self.media_id = db, media_id
        self.result, self.error = {}, ""

    def run(self):
        try:
            uri = self.db.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=3)) as conn:
                conn.set_progress_handler(self.isInterruptionRequested, 5000)
                self.result = load_lanes(conn, self.media_id, self.isInterruptionRequested)
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            if not self.isInterruptionRequested():
                self.error = str(exc)


class DetectionBands(QWidget):
    """Static bands are cached between playback ticks. The cursor moves independently."""
    jump = Signal(object)
    failed = Signal(str)

    def __init__(self, slider):
        super().__init__()
        self.slider = slider
        self.readers, self.active = set(), None
        self.setMouseTracking(True)
        self.setAccessibleName("Timeline detections. Click a coloured band to seek to its timestamp.")
        self.set_lanes({})
        self.slider.valueChanged.connect(lambda _: self.update())
        self.slider.durationChanged.connect(self.update)

    def load(self, db, media_id):
        for reader in self.readers:
            reader.requestInterruption()
        self.active = None
        self.set_lanes({})
        if media_id is not None:
            reader = TimelineReader(self, db, media_id)
            self.active = reader
            self.readers.add(reader)
            reader.finished.connect(self._ready)
            reader.start()

    def _ready(self):
        reader = self.sender()
        self.readers.discard(reader)
        if reader is self.active:
            self.active = None
            if reader.error:
                self.failed.emit(reader.error)
            self.set_lanes(reader.result)
        reader.deleteLater()

    def shutdown(self):
        self.active = None
        for reader in self.readers:
            reader.requestInterruption()
            reader.wait()

    def set_lanes(self, lanes):
        self.lanes = lanes
        self.cache_key = None
        self.setFixedHeight(ROW * len(lanes) + self.fontMetrics().height() + 5)
        self.setVisible(bool(lanes))
        self.update()

    def _draw_bands(self, left, right, duration):
        pixmap = QPixmap(self.width(), ROW * len(self.lanes))
        pixmap.fill(Qt.transparent)
        scale = (right - left) / duration
        with QPainter(pixmap) as painter:
            for row, (key, lane) in enumerate(self.lanes.items()):
                y = row * ROW
                painter.fillRect(left - 1, y, right - left + 3, ROW - 1, QColor("#263646"))
                colour = QColor(LANES[key][1])
                last = left - 2
                for point in lane.points:
                    if point.start > duration:
                        break
                    x = left + round(point.start * scale)
                    stop = min(right + 1, max(x + 1, left + round(point.end * scale)))
                    start = max(x - 1, last + 1)
                    if stop >= start:
                        painter.fillRect(start, y + 1, stop - start + 1, ROW - 3, colour)
                        last = stop
        return pixmap

    def paintEvent(self, event):
        duration = self.slider.duration_ms
        if not duration or not self.lanes:
            return
        left, right = self.slider.limits()
        key = (left, right, duration, self.width())
        if self.cache_key != key:
            self.background = self._draw_bands(left, right, duration)
            self.cache_key = key
        with QPainter(self) as painter:
            painter.drawPixmap(0, 0, self.background)
            x = left + round(self.slider.value() / self.slider.maximum() * (right - left))
            height = len(self.lanes) * ROW
            painter.fillRect(x - 1, 0, 3, height, QColor("#151920"))
            painter.fillRect(x, 0, 1, height, QColor("#ffffff"))
            x = left
            metrics = self.fontMetrics()
            for name in self.lanes:
                label, colour = LANES[name]
                painter.fillRect(x, height + 4 + (metrics.height() - 9) // 2, 10, 9, QColor("#263646"))
                painter.fillRect(x + 1, height + 5 + (metrics.height() - 9) // 2, 8, 7, QColor(colour))
                painter.drawText(x + 14, height + 4 + metrics.ascent(), label)
                x += metrics.horizontalAdvance(label) + 27

    def hits(self, position):
        index = int(position.y() // ROW)
        duration = self.slider.duration_ms
        if not 0 <= index < len(self.lanes) or not duration:
            return []
        left, right = self.slider.limits()
        scale = duration / max(1, right - left)
        ms = (position.x() - left) * scale
        return list(self.lanes.values())[index].near(ms, max(1, scale * 2.5))

    def mouseMoveEvent(self, event):
        hits = self.hits(event.position())
        if hits:
            self.setCursor(Qt.PointingHandCursor)
            tip = html.escape(hits[0].summary) + "<br>Click to seek"
            if len(hits) > 1:
                tip += " · Right-click for nearby detections"
            QToolTip.showText(event.globalPosition().toPoint(), "<qt>" + tip + "</qt>", self)
        else:
            self.unsetCursor()
            QToolTip.hideText()

    def mousePressEvent(self, event):
        hits = self.hits(event.position())
        if not hits:
            return
        QToolTip.hideText()
        if event.button() == Qt.LeftButton:
            self.jump.emit(hits[0])
        elif event.button() == Qt.RightButton:
            menu = QMenu(self)
            for hit in hits[:20]:
                action = menu.addAction(hit.summary.replace("&", "&&"))
                action.triggered.connect(lambda checked=False, target=hit: self.jump.emit(target))
            menu.aboutToHide.connect(menu.deleteLater)
            menu.popup(event.globalPosition().toPoint())

"""Interactive review map, local suggestions and a source-linked review queue."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date
from itertools import islice
from math import atan2, degrees, hypot
import os
from pathlib import Path
import sqlite3

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

import index_control
from review_bookmarks import source_key, timestamp
from review_guide import (Decision, Guide, IMPACT, RATINGS, belongs, key, load_scope,
                          read_index, save_decision, save_focus)
from review_index import IndexPill
from review_library import add_label, saved_labels
from studio_inspectors import show_inspection

Qt = C.Qt
PALETTE = ("#42b9ba", "#558af5", "#aa82e6", "#edab51", "#ec7686", "#64bd89",
           "#7993ad", "#d984bd", "#48a3e5", "#bbc560", "#ed946d", "#7997a2")
DIMS = {
    "Media type": ("Type", "Year", "Analysis"),
    "Tags & cases": ("Tag", "Type", "Year"),
    "Folders": ("Folder", "Folder", "Folder"),
    "Date": ("Year", "Month", "Day"),
    "Analysis": ("Analysis", "Type", "Year"),
    "Usefulness": ("Rating", "Impact", "Type"),
    "Impact": ("Impact", "Rating", "Type"),
}
VIEWS = ("All files", "For you", "Unreviewed", "Reviewed", "Potential concerns",
         "Excellent or useful", "Needs context", "My focus", "With bookmarks", "Tagged", "Untagged")


@dataclass(slots=True)
class Slice:
    title: str
    paths: list
    start: float
    sweep: float
    depth: int
    colour: str
    next_group: str


def groups(paths, rows, ratings, axis, cap):
    buckets = defaultdict(list)
    common = ""
    if axis == "Folder" and paths:
        # For a sorted set of absolute paths the two extremes determine the shared parent.
        folders = [rows[p].folder for p in paths]
        try:
            common = os.path.commonpath((min(folders), max(folders)))
        except ValueError:
            pass
    for path in paths:
        r = rows[path]
        d = ratings.get(path)
        if axis == "Tag":
            for tag in r.labels or ("Untagged",):
                buckets[tag].append(path)
            continue
        if axis == "Folder":
            rest = r.folder[len(common):].strip(os.sep)
            title = (rest.partition(os.sep)[0] if rest else "Here · " + (os.path.basename(common) or common))
        elif axis == "Type":
            title = r.kind
        elif axis == "Analysis":
            title = r.status
        elif axis == "Year":
            title = r.day[:4] or "Undated"
        elif axis == "Month":
            title = r.day[:7] or "Undated"
        elif axis == "Day":
            title = r.day or "Undated"
        elif axis == "Rating":
            title = RATINGS[d.rating] if d else "Unreviewed"
        else:
            title = IMPACT[d.impact] if d else "Unreviewed"
        buckets[title].append(path)
    ordered = sorted(buckets.items(), key=lambda pair: (-len(pair[1]), pair[0].casefold()))
    if len(ordered) <= cap:
        return ordered
    overflow = ordered[cap-1:]
    other = list(dict.fromkeys(path for _, items in overflow for path in items))
    return ordered[:cap-1] + [(f"More · {len(overflow):,} groups", other)]


def rings(paths, rows, ratings, dimension):
    axes = DIMS[dimension]
    result = []

    def divide(batch, start, sweep, depth, parent="", colour=""):
        axis = axes[depth]
        items = groups(batch, rows, ratings, axis, 11 if not depth else 7)
        total = sum(len(subset) for _, subset in items)
        for i, (label, subset) in enumerate(items):
            angle = sweep * len(subset) / total
            name = f"{parent}  ›  {label}" if parent else label
            paint = PALETTE[i] if not depth else G.QColor(colour).lighter(115 + (i % 3) * 11).name()
            next_group = dimension
            if not label.startswith("More ·"):
                if dimension == "Tags & cases":
                    next_group = "Media type"
                elif dimension == "Folders" and label.startswith("Here ·"):
                    next_group = "Media type"
                elif dimension == "Media type" and not depth:
                    next_group = "Date"
            result.append(Slice(name, subset, start, angle, depth, paint, next_group))
            if depth < 2 and angle >= 1.25 and not label.startswith(("Here ·", "More ·")):
                divide(subset, start, angle, depth + 1, name, paint)
            start += angle

    divide(paths, 0., 360., 0)
    return result


class Sunburst(W.QWidget):
    selected = C.Signal(object)
    back = C.Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.setMinimumSize(185, 185)
        self.setMouseTracking(True)
        self.setAccessibleName("Recording map. Choose a group below to explore it.")
        self.slices = []
        self.count = 0
        self.hover = None

    def display(self, count, parts):
        self.slices = parts
        self.count = count
        self.hover = None
        self.update()

    def _geometry(self):
        radius = min(self.width(), self.height()) * .47
        return C.QPointF(self.width()/2, self.height()/2), radius, radius*.42, radius*.19

    def at(self, pos):
        centre, radius, inner, width = self._geometry()
        dx, dy = pos.x() - centre.x(), pos.y() - centre.y()
        distance = hypot(dx, dy)
        if distance < inner:
            return "back"
        layer = int((distance-inner) / width)
        angle = degrees(atan2(dx, -dy)) % 360
        return next((s for s in self.slices if s.depth == layer and s.start <= angle < s.start+s.sweep), None)

    def mouseMoveEvent(self, event):
        segment = self.at(event.position())
        self.setCursor(Qt.PointingHandCursor if segment else Qt.ArrowCursor)
        if segment is self.hover:
            return
        self.hover = segment
        if isinstance(segment, Slice):
            self.setToolTip(f"{segment.title}\n{len(segment.paths):,} files · Click to explore")
        else:
            self.setToolTip("Back one level" if segment else "")
        self.update()

    def leaveEvent(self, event):
        self.hover = None
        self.update()

    def mousePressEvent(self, event):
        item = self.at(event.position())
        if item == "back" or event.button() == Qt.RightButton:
            self.back.emit()
        elif item and event.button() == Qt.LeftButton:
            self.selected.emit(item)

    def paintEvent(self, event):
        centre, radius, inner, width = self._geometry()
        with G.QPainter(self) as painter:
            painter.setRenderHint(G.QPainter.Antialiasing)
            painter.translate(centre)
            for s in self.slices:
                r = inner + (s.depth+.5)*width
                gap = 0 if s.sweep >= 359.99 else min(1.1, s.sweep*.09)
                colour = G.QColor(s.colour)
                if self.hover is s:
                    colour = colour.lighter(132)
                elif isinstance(self.hover, Slice) and not self.hover.title.startswith(s.title):
                    colour.setAlpha(140)
                painter.setPen(G.QPen(colour, width-2, Qt.SolidLine, Qt.FlatCap))
                painter.drawArc(C.QRectF(-r,-r,2*r,2*r), round((90-s.start-gap/2)*16),
                                -round((s.sweep-gap)*16))
            font = G.QFont(self.font())
            font.setBold(True)
            font.setPixelSize(max(13, int(inner*.38)))
            painter.setFont(font)
            painter.setPen(self.palette().color(G.QPalette.WindowText))
            n = len(self.hover.paths) if isinstance(self.hover, Slice) else self.count
            painter.drawText(C.QRectF(-inner, -inner*.55, 2*inner, inner*.78), Qt.AlignCenter, f"{n:,}")
            font.setBold(False)
            font.setPixelSize(12)
            painter.setFont(font)
            name = "Back" if self.hover == "back" else "files"
            painter.drawText(C.QRectF(-inner, inner*.05, inner*2, inner*.6), Qt.AlignCenter, name)


class MatchReader(C.QThread):
    """Compute suggestions on an immutable selection of local examples."""

    def __init__(self, dialog, mentions):
        super().__init__(dialog)
        self.guide, self.scope, self.focus = dialog.guide, dialog.scope, dialog.focus
        self.rows = dialog.rows.copy()
        self.decisions = dialog.decisions.copy()
        self.mentions = mentions
        self.hints = {}
        self.error = ""

    def run(self):
        def check():
            if self.isInterruptionRequested():
                raise InterruptedError()

        try:
            if self.mentions is None:
                members = (r for r in self.rows.values() if belongs(r, self.scope))
                self.mentions = self.guide.mentions(members, self.focus, check)
            if self.focus.learning and len(self.decisions) >= 2:
                self.hints = self.guide.suggest(self.rows, self.decisions, self.scope, check)
        except InterruptedError:
            pass
        except Exception as exc:
            self.error = str(exc)


class IndexReader(C.QThread):
    progress = C.Signal(str)

    def __init__(self, path, rows, parent):
        super().__init__(parent)
        self.path, self.rows = path, rows
        self.result = None
        self.error = ""

    def run(self):
        def check():
            if self.isInterruptionRequested():
                raise InterruptedError()

        try:
            with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA temp_store=MEMORY")
                conn.execute("PRAGMA query_only=ON")
                conn.set_progress_handler(lambda: int(self.isInterruptionRequested()), 25000)
                conn.execute("BEGIN")
                self.result = read_index(conn, self.rows, check, self.progress.emit)
        except Exception as error:
            if not self.isInterruptionRequested():
                self.error = str(error)


def label(text="", style=""):
    item = W.QLabel(text)
    item.setTextFormat(Qt.PlainText)
    if style:
        item.setObjectName(style)
    return item


def button(text, action):
    b = W.QPushButton(text)
    b.setAutoDefault(False)
    b.clicked.connect(lambda checked=False: action())
    return b


def line(parent, *widgets):
    layout = W.QHBoxLayout()
    layout.setSpacing(7)
    for w in widgets:
        if w is None:
            layout.addStretch(1)
        elif isinstance(w, tuple):
            layout.addWidget(*w)
        else:
            layout.addWidget(w)
    parent.addLayout(layout)
    return layout


def combo(values):
    box = W.QComboBox()
    box.addItems(list(values))
    box.setSizeAdjustPolicy(W.QComboBox.AdjustToMinimumContentsLengthWithIcon)
    box.setMinimumContentsLength(9)
    return box


class Queue(C.QAbstractTableModel):
    columns = ("Recording", "Type", "Your rating", "Impact")

    def __init__(self, dialog):
        super().__init__(dialog)
        self.d = dialog
        self.paths = []

    def reset(self, paths):
        self.beginResetModel()
        self.paths = paths
        self.endResetModel()

    def rowCount(self, parent=C.QModelIndex()):
        return 0 if parent.isValid() else len(self.paths)

    def columnCount(self, parent=C.QModelIndex()):
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section, orientation, role):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.columns[section]

    def data(self, index, role):
        if not index.isValid():
            return None
        path = self.paths[index.row()]
        r = self.d.rows[path]
        decision = self.d.decisions.get(path)
        col = index.column()
        if role == Qt.ToolTipRole:
            return path + "\n" + r.day + " · " + r.basis + "\n" + " · ".join(r.labels)
        if role == Qt.ForegroundRole:
            if col == 3 and decision and decision.impact in ("concern", "mixed"):
                return G.QColor(self.d.owner.theme["warning"])
            if col == 2 and decision:
                return G.QColor(self.d.owner.theme["success"])
            if not col and not decision and (path in self.d.hints or path in self.d.mentions):
                return G.QColor(self.d.owner.theme["link"])
        if role == Qt.DisplayRole:
            if col == 0:
                return ("✦  " if not decision and (path in self.d.hints or path in self.d.mentions) else "") + r.name
            if col == 1:
                return r.kind
            if col == 2:
                return RATINGS[decision.rating] if decision else "—"
            return IMPACT[decision.impact] if decision else ""


class ReviewMap(W.QDialog):
    def __init__(self, owner):
        super().__init__(owner, Qt.Window)
        self.owner = owner
        self.setWindowTitle("Review map · OphanimAV")
        self.setWindowIcon(owner.windowIcon())
        available = owner.screen().availableGeometry()
        self.resize(min(1490, available.width()), min(890, available.height()-55))
        self.rows = {}
        self.scope = ""
        self.decisions = {}
        self.guide = Guide()
        self.mentions, self.hints = {}, {}
        self.reader = None
        self.matcher = None
        self.mention_key = None
        self.current = None
        self.scored = {}
        self.history = []
        self.drafts = {}
        self.trail = []
        self.round_paths = []
        self.loaded = False
        self._build()
        self.reload()
        self.check = C.QTimer(self, interval=800)
        self.check.timeout.connect(self._check_load)
        self.check.start()

    def _build(self):
        self.setObjectName("reviewMap")
        self.apply_theme()
        layout = W.QVBoxLayout(self)
        layout.setSpacing(12)
        layout.setContentsMargins(18,16,18,14)
        self.space = combo(["Personal library"])
        self.space.setMinimumWidth(155)
        self.space.setMaximumWidth(300)
        self.space.setAccessibleName("Review space")
        self.space.activated.connect(self._switch_space)
        self.pill = IndexPill(self)
        self.goal = W.QProgressBar()
        self.goal.setRange(0, 10)
        self.goal.setFixedWidth(152)
        self.goal.setFixedHeight(10)
        self.goal.setTextVisible(False)
        self.today = label("", "accentTitle")
        self.refresh = button("Refresh map", self._refresh_catalog)
        line(layout, label("Review map", "paneTitle"), self.space, button("My focus…", self._preferences),
             None, self.today, self.goal, None, self.pill, self.refresh)
        self.search = W.QLineEdit()
        self.search.setObjectName("librarySearch")
        self.search.setPlaceholderText("Search names, tags, transcript words, objects, speakers or notes…")
        self.search.setClearButtonEnabled(True)
        self.debounce = C.QTimer(self, singleShot=True, interval=280)
        self.debounce.timeout.connect(self._changed)
        self.search.textChanged.connect(lambda: self.debounce.start())
        self.search.returnPressed.connect(self._changed)
        self.view = combo(VIEWS)
        self.view.setMinimumWidth(170)
        self.view.setAccessibleName("Review queue")
        self.view.activated.connect(self._changed)
        self.sort = combo(["Suggested first", "Newest first", "Oldest first", "Filename", "Rating"])
        self.sort.setMinimumWidth(148)
        self.sort.setAccessibleName("Sort recordings")
        self.sort.activated.connect(lambda: self.render())
        self.reset = button("Reset filters", self._reset)
        line(layout, (self.search, 1), label("Show"), self.view, label("Sort"), self.sort, self.reset)

        body = W.QSplitter(Qt.Horizontal)
        body.setChildrenCollapsible(False)
        body.setHandleWidth(10)
        layout.addWidget(body, 1)
        def card():
            panel = W.QFrame()
            panel.setObjectName("reviewCard")
            body.addWidget(panel)
            box = W.QVBoxLayout(panel)
            box.setContentsMargins(14, 14, 14, 14)
            box.setSpacing(9)
            return box

        left = card()
        self.dim = combo(DIMS)
        self.dim.setAccessibleName("Group by")
        self.dim.activated.connect(lambda: self.render())
        line(left, label("Group by", "accentTitle"), (self.dim, 1))
        self.back = button("← Back", self._back)
        self.breadcrumb = label("", "summary")
        self.breadcrumb.setMinimumWidth(1)
        self.breadcrumb.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        line(left, self.back, (self.breadcrumb, 1))
        self.chart = Sunburst(self)
        self.chart.selected.connect(self._drill)
        self.chart.back.connect(self._back)
        left.addWidget(self.chart, 5)
        self.axes = label("", "summary")
        self.axes.setAlignment(Qt.AlignCenter)
        self.axes.setWordWrap(True)
        left.addWidget(self.axes)
        self.legend = W.QListWidget()
        self.legend.setAccessibleName("Inner ring groups")
        self.legend.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.legend.setTextElideMode(Qt.ElideMiddle)
        self.legend.itemClicked.connect(self._legend_click)
        G.QShortcut(G.QKeySequence(Qt.Key_Return), self.legend,
                    activated=lambda: self._legend_click(self.legend.currentItem()) if self.legend.currentItem() else None,
                    context=Qt.WidgetShortcut)
        self.legend.setMinimumHeight(80)
        left.addWidget(self.legend, 3)
        self.map_tip = label("Choose a ring to explore. Click the centre to go back.", "summary")
        self.map_tip.setWordWrap(True)
        left.addWidget(self.map_tip)

        middle = card()
        self.total = label("", "speakerTitle")
        self.position = label("", "summary")
        self.round_button = button("Quick round", self._round)
        self.round_button.setToolTip("Review up to five unrated files from these results. Each decision counts equally.")
        line(middle, self.total, None, self.position, self.round_button, button("Next unrated", self._next))
        self.table = W.QTableView()
        self.table.setAccessibleName("Review queue")
        self.model = Queue(self)
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(W.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(W.QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideMiddle)
        self.table.horizontalHeader().setSectionResizeMode(0, W.QHeaderView.Stretch)
        self.table.horizontalHeader().setMinimumSectionSize(63)
        for i, width in enumerate((65,116,123),1):
            self.table.setColumnWidth(i, width)
        self.table.selectionModel().currentRowChanged.connect(self._choose)
        self.table.doubleClicked.connect(lambda *_: self._open())
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._tools_at)
        middle.addWidget(self.table, 4)
        self.guide_title = label("Review guide", "accentTitle")
        self.guide_title.setToolTip("Save drafts before quitting the player. Only saved reviews are used for suggestions.")
        self.related = button("Similar files", self._similar)
        self.related.setToolTip("Find related files in this space by shared words, objects and bookmarks")
        line(middle, self.guide_title, None, self.related)
        self.why = label()
        self.why.setWordWrap(True)
        self.why.setTextInteractionFlags(Qt.TextSelectableByMouse)
        middle.addWidget(self.why)
        self.examples = W.QPushButton("Show examples")
        self.examples.setAutoDefault(False)
        self.examples.setMenu(W.QMenu(self.examples))
        middle.addWidget(self.examples)
        self.hits = W.QListWidget()
        self.hits.setAccessibleName("Indexed passages and detections")
        self.hits.setTextElideMode(Qt.ElideRight)
        self.hits.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.hits.itemDoubleClicked.connect(lambda *_: self._open(self._hit_time()))
        self.hits.currentRowChanged.connect(self._update_hits)
        self.hits.setMinimumHeight(74)
        middle.addWidget(self.hits, 2)
        self.play_hit = button("Play passage", lambda: self._open(self._hit_time()))
        self.hit_info = label("", "summary")
        self.hit_info.setWordWrap(True)
        line(middle, (self.hit_info, 1), self.play_hit)

        right = card()
        self.tools = W.QPushButton("Tools")
        self.tools.setAutoDefault(False)
        self.tools.setMenu(W.QMenu(self.tools))
        self.tools.menu().aboutToShow.connect(lambda: self._tools(self.tools.menu()))
        self.open_button = button("Open in player", self._open)
        line(right, label("Your review", "speakerTitle"), None, self.tools)
        self.name = label()
        self.name.setWordWrap(True)
        self.name.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.name.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        self.info = label("", "summary")
        self.info.setWordWrap(True)
        self.info.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        self.tags = label("", "summary")
        self.tags.setSizePolicy(W.QSizePolicy.Ignored, W.QSizePolicy.Preferred)
        self.tags.setWordWrap(True)
        right.addWidget(self.name)
        right.addWidget(self.info)
        right.addWidget(self.tags)
        self.add_tag = button("Add tag…", self._add_tag)
        line(right, (self.open_button,1), self.add_tag)
        right.addSpacing(5)
        right.addWidget(label("How useful is it?", "accentTitle"))
        grid = W.QGridLayout()
        self.buttons = {}
        self.rate = W.QButtonGroup(self)
        for i,(code, text) in enumerate(RATINGS.items()):
            btn = W.QPushButton(text)
            btn.setAutoDefault(False)
            btn.setCheckable(True)
            btn.setObjectName("rate")
            self.buttons[code] = btn
            self.rate.addButton(btn)
            grid.addWidget(btn, i//2, i%2)
        right.addLayout(grid)
        self.impact = combo(IMPACT.values())
        self.impact.setAccessibleName("Potential impact")
        line(right, label("Impact"), (self.impact,1))
        self.note = W.QPlainTextEdit()
        self.note.setPlaceholderText("What matters here? Record context, uncertainty or a different interpretation.")
        self.note.setAccessibleName("My review note")
        self.note.setMinimumHeight(68)
        self.note.setMaximumHeight(160)
        right.addWidget(self.note, 1)
        self.time = None
        self.rate.buttonClicked.connect(self._draft_status)
        self.note.textChanged.connect(self._draft_status)
        self.impact.activated.connect(self._draft_status)
        self.time_label = label("Whole file", "summary")
        self.pin = button("Use passage", lambda: self._time(self._hit_time()))
        self.unpin = button("Clear", lambda: self._time(None))
        self.player_time = button("Player time", self._player_time)
        line(right, self.time_label, None, self.unpin)
        line(right, (self.pin, 1), (self.player_time,1))
        self.save = button("Save && next", lambda: self._save(True))
        self.save.setObjectName("playSelected")
        self.save.setShortcut("Ctrl+Return")
        self.save.setToolTip("Save the current review and go to the next unreviewed item (Ctrl+Enter)")
        self.stay = button("Save", lambda: self._save(False))
        line(right, self.stay, (self.save,1))
        self.undo = button("Undo", self._undo)
        self.remove = button("Remove rating", self._remove)
        line(right, self.undo, None, self.remove)
        disclaimer = label("Suggestions reflect your reviews. Check the source and surrounding context before relying on a label.", "summary")
        disclaimer.setWordWrap(True)
        right.addWidget(disclaimer)
        body.setSizes([333, 652, 341])
        body.setStretchFactor(1,1)
        self.load_info = label("Preparing map…", "summary")
        self.feedback = label("", "accentTitle")
        self.feedback.setWordWrap(True)
        line(layout, self.load_info, (self.feedback,1), button("Return to player", self.hide))

    def apply_theme(self):
        t = self.owner.theme
        self.setStyleSheet(f"""
            QDialog#reviewMap {{ background: {t['window']}; }}
            QFrame#reviewCard {{ background: {t['panel']}; border-radius: 10px; border: 1px solid {t['line']}; }}
            QPushButton#rate {{ padding: 8px 3px; }}
            QPushButton#rate:checked {{ background: {t['selection']}; color: {t['link']};
                                        border: 2px solid {t['link']}; font-weight: bold; padding: 7px 2px; }}
            QProgressBar {{ border: none; background: {t['button']}; border-radius: 5px; }}
            QProgressBar::chunk {{ background: {t['accent']}; border-radius: 5px; }}
            QListWidget::item {{ padding: 4px 3px; }}
            QListWidget::item:selected {{ background: {t['selection']}; color: {t['text']}; }}
        """)

    def _check_load(self):
        if (self.reader or self.matcher) and index_control.paused():
            for job in (self.reader, self.matcher):
                if job:
                    job.requestInterruption()

    def _cancel_matches(self):
        if self.matcher:
            self.matcher.requestInterruption()
            self.matcher.wait()
            self.matcher.deleteLater()
            self.matcher = None

    def _stop_load(self):
        self._cancel_matches()
        if self.reader:
            self.reader.requestInterruption()
            self.reader.wait()
            self.reader.deleteLater()
            self.reader = None

    def shutdown(self):
        self.check.stop()
        self.debounce.stop()
        self.pill.timer.stop()
        self._stop_load()

    def _refresh_catalog(self):
        self.refresh.setEnabled(False)
        self.load_info.setText("Refreshing the recording library…")
        self.owner.refresh_map = True
        self.owner._refresh_catalog(force=True)

    def reload(self):
        self._stop_load()
        self.refresh.setEnabled(True)
        self._stash()
        selected = self.current
        self.current = None
        self.rows = {r.path: r for r in self.owner.records}
        self.guide = Guide()
        self.mention_key = None
        self.round_paths = []
        self.loaded = False
        self.scored = {}
        self.trail = []
        self._spaces()
        self._read_reviews()
        self.render(selected)
        if index_control.paused():
            self.load_info.setText("Index paused · Resume, then refresh for transcript matches.")
            return
        self.refresh.setEnabled(False)
        self.load_info.setText("Reading the local index…")
        self.reader = IndexReader(self.owner.db_path, list(self.rows.values()), self)
        self.reader.progress.connect(self._progress)
        self.reader.finished.connect(self._loaded)
        self.reader.start(C.QThread.LowPriority)

    def _progress(self, message):
        if self.sender() is self.reader:
            self.load_info.setText(message)

    def _loaded(self):
        reader = self.reader
        if not reader or self.sender() is not reader:
            return
        self.reader = None
        reader.deleteLater()
        self.refresh.setEnabled(True)
        if reader.result is None:
            self.load_info.setText("Index unavailable · Refresh to try again" if reader.error else
                                   "Index paused · Resume, then refresh for transcript matches.")
            self.load_info.setToolTip(reader.error)
            return
        self.guide = reader.result
        self.loaded = True
        self._learn()
        self.render()

    def _spaces(self):
        names = saved_labels(self.owner.conn)
        self.space.clear()
        self.space.addItem("Personal library", "")
        for k, name in sorted(names.items()):
            self.space.addItem(name, k)
        self.space.setCurrentIndex(max(0, self.space.findData(self.scope)))
        self.scope = self.space.currentData()
        self.space.setToolTip("Each tag or case has separate ratings and preferences. Personal library is a separate overview.")

    def _read_reviews(self):
        self.focus, self.decisions = load_scope(self.owner.conn, self.scope, self.rows)
        self._learn()

    def _learn(self):
        self._cancel_matches()
        self.hints = {}
        if self.mention_key != (self.scope, self.focus.phrases):
            self.mentions = {}
            self.mention_key = None
        if not self.loaded:
            return
        compute_mentions = self.mention_key is None and bool(self.focus.phrases)
        if not compute_mentions and (not self.focus.learning or len(self.decisions) < 2):
            self._ready()
            return
        if index_control.paused():
            self.load_info.setText("Paused · Resume and refresh to update suggestions.")
            return
        self.load_info.setText("Matching your examples and focus…")
        self.matcher = MatchReader(self, None if compute_mentions else self.mentions)
        self.matcher.finished.connect(self._matched)
        self.matcher.start(C.QThread.LowPriority)

    def _ready(self):
        self.load_info.setText(f"Local index · {len(self.guide.media):,} sources with text or detections")

    def _matched(self):
        job = self.matcher
        if not job or self.sender() is not job:
            return
        self.matcher = None
        job.deleteLater()
        if job.error or job.mentions is None or index_control.paused():
            self.load_info.setText("Suggestions unavailable · Refresh to retry.")
            self.load_info.setToolTip(job.error)
            return
        self.mention_key = (self.scope, self.focus.phrases)
        self.mentions, self.hints = job.mentions, job.hints
        self._ready()
        self.render()

    def _switch_space(self):
        self._stash()
        self.current = None
        self.scope = self.space.currentData()
        self._read_reviews()
        self.feedback.clear()
        self._reset()

    def _reset(self):
        self.round_paths = []
        self.trail.clear()
        self.scored = {}
        self.search.clear()
        self.debounce.stop()
        self.view.setCurrentIndex(0)
        self.render()

    def _changed(self):
        self.debounce.stop()
        self.scored = {}
        self.render()

    def _round(self):
        if self.round_paths:
            self.round_paths = []
            self.feedback.clear()
            self.render()
            return
        if self.debounce.isActive():
            self._changed()
        choices = (p for p in self.model.paths if p not in self.decisions)
        self.round_paths = list(islice(choices, 5))
        if not self.round_paths:
            self.feedback.setText("No unrated files here. Try a different group or filter.")
            return
        self.feedback.setText("Every review counts equally. Play the source or mark Needs context if unsure.")
        self.render(self.round_paths[0])

    def _visible(self, path, row, view):
        decision = self.decisions.get(path)
        if view == "All files":
            return True
        if view == "Tagged":
            return bool(row.labels)
        if view == "Untagged":
            return not row.labels
        if view == "Unreviewed":
            return decision is None
        if view == "Reviewed":
            return decision is not None
        if view == "My focus":
            return path in self.mentions
        if view == "With bookmarks":
            return any(c.kind == "Bookmark" for c in self.guide.extra.get(path, ()))
        if view == "For you":
            return decision is None and (path in self.hints or path in self.mentions)
        if view == "Needs context":
            return bool(decision and decision.rating == "unsure")
        if view == "Potential concerns":
            value = decision or self.hints.get(path)
            return bool(value and value.impact in ("mixed", "concern"))
        if view == "Excellent or useful":
            value = decision or self.hints.get(path)
            return bool(value and value.rating in ("excellent", "useful"))
        return False

    def _results(self):
        if self.round_paths:
            return self.round_paths.copy()
        view = self.view.currentText()
        candidates = self.trail[-1][1] if self.trail else self.rows
        order = self.sort.currentText()
        paths = [p for p in candidates if p in self.rows and (not self.scope or belongs(self.rows[p], self.scope))
                 and (not self.scored or p in self.scored)
                 and (view == "All files" or self._visible(p, self.rows[p], view))
                 and (not self.words or self.guide.search(self.rows[p], self.words, self.decisions.get(p)))]
        if self.scored:
            paths.sort(key=self.scored.get, reverse=True)
        elif order == "Suggested first":
            paths.sort(key=lambda p: (p in self.decisions, p not in self.mentions, p not in self.hints,
                                      p not in self.guide.extra, self.rows[p].media_id is None))
        elif order in ("Newest first", "Oldest first"):
            paths.sort(key=lambda p: self.rows[p].day, reverse=order == "Newest first")
        elif order == "Rating":
            priority = {name: i for i,name in enumerate(RATINGS)}
            paths.sort(key=lambda p: priority[self.decisions[p].rating] if p in self.decisions else 10)
        else:
            paths.sort(key=lambda p: self.rows[p].name.casefold())
        return paths

    def render(self, target=None, *, advance=False):
        self._stash()
        previous = self.current
        old_index = self.table.currentIndex().row()
        self.current = None
        self.words = self.search.text().casefold().split()
        paths = self._results()
        n = len(paths)
        count = sum(p in self.decisions for p in paths)
        self.total.setText(f"{n:,} files")
        self.position.setText(f"{count:,} reviewed")
        self.round_button.setText("Quick round")
        if self.round_paths:
            self.total.setText("Round")
            self.position.setText(" ".join("★" if p in self.decisions else "☆" for p in paths))
            self.round_button.setText("Finish round" if n == count else "End round")
        self.position.setAccessibleName(f"{count} of {n} files reviewed")
        for widget in (self.view, self.search, self.sort):
            widget.setEnabled(not self.round_paths)
        self.back.setEnabled(bool(self.trail or self.round_paths))
        trail = "  ›  ".join(t[0] for t in self.trail) or self.space.currentText()
        self.breadcrumb.setText(self.breadcrumb.fontMetrics().elidedText(trail, Qt.ElideLeft, 196))
        self.breadcrumb.setToolTip(trail)
        self._draw(paths)
        today = date.today().isoformat()
        completed = sum(d.day == today for d in self.decisions.values())
        self.today.setText(f"{'✓ ' if completed >= self.focus.goal else ''}Today   {completed} / {self.focus.goal}")
        self.goal.setMaximum(self.focus.goal)
        self.goal.setValue(min(completed, self.focus.goal))
        self.goal.setToolTip(f"{len(self.decisions):,} reviewed in this space · Each file counts once per day.")
        self.undo.setEnabled(any(x[0] == self.scope for x in self.history))
        with C.QSignalBlocker(self.table.selectionModel()):
            self.model.reset(paths)
        if not paths:
            self._choose()
            return
        which = target or previous
        index = paths.index(which) if which in paths else max(0, min(old_index, n-1))
        if advance:
            start = index + 1 if which in paths else index
            index = self._unrated(start, index)
        self.table.selectRow(index)
        self.table.scrollTo(self.model.index(index,0))

    def _unrated(self, start, fallback):
        paths = self.model.paths
        for i in range(len(paths)):
            j = (i + start) % len(paths)
            if paths[j] not in self.decisions:
                return j
        self.feedback.setText("✓ Queue complete · Try a different group or filter.")
        return fallback

    def _next(self):
        if self.model.paths:
            i = self.table.currentIndex().row()
            self.table.selectRow(self._unrated(i+1, i))

    def _draw(self, paths):
        dimension = self.dim.currentText()
        parts = rings(paths, self.rows, self.decisions, dimension)
        self.chart.display(len(paths), parts)
        self.axes.setText("  ›  ".join(DIMS[dimension]))
        self.legend.clear()
        for segment in parts:
            if segment.depth:
                continue
            item = W.QListWidgetItem(f"{len(segment.paths):,}    {segment.title}")
            item.setToolTip(segment.title)
            item.setData(Qt.UserRole, segment)
            icon = G.QPixmap(14,14)
            icon.fill(Qt.transparent)
            with G.QPainter(icon) as painter:
                painter.setRenderHint(G.QPainter.Antialiasing)
                painter.setPen(Qt.NoPen)
                painter.setBrush(G.QColor(segment.colour))
                painter.drawEllipse(1,1,12,12)
            item.setIcon(G.QIcon(icon))
            self.legend.addItem(item)
        self.map_tip.setText("Tags can overlap. Choose a case above to rate it separately." if dimension=="Tags & cases"
                             else "Ring size shows file count. Click a group to explore, or the centre to go back.")

    def _legend_click(self, item):
        self._drill(item.data(Qt.UserRole))

    def _drill(self, segment):
        if not isinstance(segment, Slice):
            return
        if self.round_paths:
            self.feedback.setText("End this round to explore other groups. Saved reviews will stay in this space.")
            return
        if len(segment.paths) == len(self.model.paths) and self.dim.currentText() == segment.next_group:
            self.feedback.setText("All visible files are in this group. Choose another grouping to divide them.")
            return
        self.trail.append((segment.title, segment.paths, self.dim.currentText()))
        self.dim.setCurrentText(segment.next_group)
        self.render()

    def _back(self):
        if self.round_paths:
            self._round()
        elif self.trail:
            _, _, dimension = self.trail.pop()
            self.dim.setCurrentText(dimension)
            self.render()

    def focus_record(self, row, scope=""):
        if row.path not in self.rows or self.rows[row.path] != row:
            self.reload()
        if scope != self.scope:
            self.space.setCurrentIndex(max(0, self.space.findData(scope)))
            self._switch_space()
        if row.path not in self.model.paths:
            self._reset()
        if row.path in self.model.paths:
            self.table.selectRow(self.model.paths.index(row.path))
            self.table.setFocus()

    def _form(self):
        code = next((k for k, b in self.buttons.items() if b.isChecked()), "")
        return code, list(IMPACT)[self.impact.currentIndex()], self.note.toPlainText(), self.time

    def _draft_status(self, *_):
        if self.current:
            draft = self._form() != self._values(self.decisions.get(self.current))
            self.guide_title.setText("Review guide · Unsaved draft" if draft else "Review guide")

    @staticmethod
    def _values(d):
        return (d.rating, d.impact, d.note, d.position) if d else ("", "unknown", "", None)

    def _stash(self):
        if not self.current:
            return
        identity = (self.scope, key(self.rows[self.current]))
        form = self._form()
        if form == self._values(self.decisions.get(self.current)):
            self.drafts.pop(identity, None)
        else:
            self.drafts[identity] = form

    def _choose(self, *_):
        self._stash()
        index = self.table.currentIndex().row()
        self.current = path = self.model.paths[index] if 0 <= index < len(self.model.paths) else None
        row = self.rows.get(path)
        d = self.decisions.get(path)
        form = self.drafts.get((self.scope, key(row))) if row else None
        rating, impact, note, position = form or self._values(d)
        self.rate.setExclusive(False)
        for code, btn in self.buttons.items():
            btn.setEnabled(bool(row))
            btn.setChecked(code == rating)
        self.rate.setExclusive(True)
        self.impact.setCurrentIndex(list(IMPACT).index(impact))
        if self.note.toPlainText() != note:
            with C.QSignalBlocker(self.note):
                self.note.setPlainText(note)
        self._time(position)
        self.remove.setEnabled(bool(d))
        for control in (self.tools, self.open_button, self.add_tag, self.note, self.impact, self.save, self.stay):
            control.setEnabled(bool(row))
        self.related.setEnabled(path in self.guide.vectors)
        self.player_time.setEnabled(bool(row and row.kind in ("Audio", "Video")))
        self.hits.clear()
        self.examples.menu().clear()
        self.examples.hide()
        self.guide_title.setText("Review guide")
        self.info.clear()
        self.tags.clear()
        self.hit_info.clear()
        self.name.setToolTip(path or "")
        self._update_hits()
        if not row:
            self.name.setText("No file selected")
            self.why.setText("No matches in this group. Reset filters or choose another space.")
            return
        self.name.setText(self.name.fontMetrics().elidedText(row.name, Qt.ElideMiddle, 315))
        self.info.setText(f"{row.day or 'Undated'} · {row.kind} · {row.status}")
        self.info.setToolTip(f"Date source · {row.basis}\n{row.folder}")
        tags = "  ·  ".join(row.labels) or "Untagged"
        self.tags.setText(self.tags.fontMetrics().elidedText(tags, Qt.ElideRight, 312))
        self.tags.setToolTip(tags)
        self._explain(path, d, form)
        if d and d.position is not None:
            self._add_hit(d.position, "Your review", d.note or RATINGS[d.rating])
        cues = self.guide.passages(row, self.words, self.mentions.get(path, ""))
        for cue in cues:
            self._add_hit(cue.ms, cue.kind, cue.text)
        if self.hits.count():
            self.hits.setCurrentRow(0)
            self.hit_info.setText("Up to 60 passages · First hit per detection label")
        elif self.words:
            self.hit_info.setText("Matched metadata or a note. No timed match.")
        else:
            self.hit_info.setText("No passages loaded. Use Tools to analyze a file.")

    def _explain(self, path, decision, draft):
        if draft:
            self.guide_title.setText("Review guide · Unsaved draft")
        reasons = []
        if path in self.mentions:
            reasons.append(f"Focus match · “{self.mentions[path]}”.")
        hint = self.hints.get(path)
        if hint:
            values = [RATINGS.get(hint.rating), IMPACT.get(hint.impact)]
            reasons.append("Suggested · " + " / ".join(v for v in values if v) + ".")
            reasons.append("Shared terms · " + ", ".join(hint.terms) + ".")
            self.examples.setText(f"Compare {len(hint.examples)} reviewed examples")
            for example in hint.examples:
                d = self.decisions[example]
                title = f"{RATINGS[d.rating]} · {IMPACT[d.impact]}   —   {self.rows[example].name}"
                action = self.examples.menu().addAction(title.replace("&", "&&"))
                action.setToolTip(example)
                action.triggered.connect(lambda checked=False, p=example: self._jump(p))
            self.examples.show()
        elif decision:
            reasons.append(f"Reviewed {decision.day}. Use Similar files to follow related material.")
        elif not self.focus.learning:
            reasons.append("Learning is off in this space. You can still search and review files.")
        elif not reasons:
            reasons.append("Set names or topics in My focus. Suggestions need at least two similar files you rated alike.")
        self.why.setText("  ".join(reasons))

    def _add_hit(self, ms, kind, text):
        title = f"{timestamp(ms*1000)}   {kind}   ·   {' '.join(text.split())}"
        item = W.QListWidgetItem(title)
        item.setData(Qt.UserRole, ms)
        item.setToolTip(title)
        self.hits.addItem(item)

    def _hit_time(self):
        item = self.hits.currentItem()
        return item.data(Qt.UserRole) if item else None

    def _update_hits(self, *_):
        row = self.rows.get(self.current)
        av = bool(row and row.kind in ("Audio", "Video"))
        self.play_hit.setText("Play passage" if av else "Open file")
        self.play_hit.setEnabled(self._hit_time() is not None)
        self.pin.setEnabled(av and self._hit_time() is not None)

    def _time(self, ms):
        self.time = ms
        self.unpin.setEnabled(ms is not None)
        self.time_label.setText(timestamp(ms*1000) if ms is not None else "Whole file")
        self._draft_status()

    def _player_time(self):
        if self.current and self.owner.current_path == Path(self.current):
            ms = self.owner.player.get_time()
            if ms >= 0:
                self._time(ms)
                return
        self.feedback.setText("Open this recording in the player first, then return here at the moment you want.")

    def _jump(self, path):
        self.round_paths = []
        self.trail.clear()
        self.scored = {}
        self.view.setCurrentIndex(0)
        self.search.clear()
        self.debounce.stop()
        self.render(path)

    def _similar(self):
        row = self.rows.get(self.current)
        if not row:
            return
        scores = {p: v for p,v in self.guide.related(row.path).items()
                  if p in self.rows and belongs(self.rows[p], self.scope)
                  and (self.scope or set(self.rows[p].labels) == set(row.labels)) and v >= .12}
        if not scores:
            self.feedback.setText("No close matches in this space. Try a word or tag search.")
            return
        self.scored = scores
        self.round_paths = []
        self.trail.clear()
        self.view.setCurrentIndex(0)
        self.search.clear()
        self.debounce.stop()
        self.render(max(scores, key=scores.get))
        self.feedback.setText(f"Similar to {row.name[:48]} · Best match first. Reset filters to leave.")

    def _tools_at(self, pos):
        cell = self.table.indexAt(pos)
        if not cell.isValid():
            return
        self.table.selectRow(cell.row())
        self.tools.menu().exec(self.table.viewport().mapToGlobal(pos))

    def _tools(self, menu):
        for child in menu.findChildren(W.QMenu, options=Qt.FindDirectChildrenOnly):
            child.deleteLater()
        menu.clear()
        row = self.rows.get(self.current)
        if not row:
            return
        menu.addAction("Open in player", lambda: self._open())
        menu.addAction("Add tag / case / collection…", self._add_tag)
        menu.addAction("File details…", lambda: self.owner._record_details(row))
        if row.kind == "Image":
            menu.addAction("Image fingerprint…", lambda: show_inspection(self, "image", row.path))
        menu.addSeparator()
        menu.addAction("Detect objects…" if row.kind == "Image" else "Analyze timeline…",
                       lambda: self._run_tool("analyze"))
        if row.kind in ("Audio", "Video"):
            menu.addAction("Transcribe / translate…", lambda: self._run_tool("transcribe"))
            menu.addAction("Confirm speakers…", lambda: self._run_tool("speakers"))
            files = menu.addMenu("Subtitle and transcript files")
            files.aboutToShow.connect(lambda: self.owner._subtitle_menu(files, row=row, parent=self))

    def _checked_path(self):
        if self.current:
            path = Path(self.current)
            try:
                if source_key(path) == key(self.rows[self.current]):
                    return path
                raise ValueError("This file changed. Refresh or re-index it before continuing.")
            except (OSError, ValueError) as exc:
                W.QMessageBox.warning(self, "Check source", str(exc))
        return None

    def _run_tool(self, which):
        path = self._checked_path()
        if not path:
            return
        if which == "speakers":
            self._open()
            if self.owner.current_path == path:
                self.owner._confirm_speakers()
        else:
            self.hide()
            if which == "analyze":
                self.owner._drop_options([path], timeline=True)
            else:
                self.owner._language_dialog(path)

    def _open(self, position=None):
        path = self._checked_path()
        if not path:
            return
        row = self.rows[str(path)]
        self.hide()
        self.owner.raise_()
        self.owner.activateWindow()
        if row.media_id is not None:
            self.owner._open_media_id(row.media_id, preserve_ms=position, source_path=path)
        else:
            self.owner._open_record(row)
            if position is not None and row.kind in ("Audio", "Video"):
                C.QTimer.singleShot(500, self.owner, lambda: self.owner.player.set_time(position)
                                    if self.owner.current_path == path else None)

    def _add_tag(self):
        path = self._checked_path()
        if not path:
            return
        conn = self.owner.conn
        try:
            name, ok = W.QInputDialog.getItem(self, "Organize recording", "Choose a tag, case or collection, or type a new one",
                                              list(saved_labels(conn).values()), 0, True)
            if not ok:
                return
            with conn:
                name, count = add_label(conn, [str(path)], name)
            row = self.rows[str(path)]
            if name not in row.labels:
                self.rows[str(path)] = replace(row, labels=(*row.labels, name), search=row.search+" "+name.casefold())
            self.owner._refresh_catalog(force=True)
            self._spaces()
            self.mention_key = None
            self._learn()
            self.render(str(path))
            self.feedback.setText(f"Added to {name}." if count else f"Already in {name}.")
        except (sqlite3.Error, ValueError) as exc:
            W.QMessageBox.warning(self, "Could not add tag", str(exc))

    def _preferences(self):
        dialog = W.QDialog(self)
        dialog.setWindowTitle("My focus · " + self.space.currentText())
        dialog.resize(495, 290)
        box = W.QVBoxLayout(dialog)
        intro = label("Names and topics to look for in this space", "speakerTitle")
        box.addWidget(intro)
        detail = label("Separate phrases with commas. A mention helps you find a passage. It cannot establish who spoke or who appears in a photo.")
        detail.setWordWrap(True)
        box.addWidget(detail)
        fields = W.QFormLayout()
        aliases = W.QLineEdit(self.focus.aliases)
        aliases.setPlaceholderText("My name, nicknames or other names")
        topics = W.QLineEdit(self.focus.topics)
        topics.setPlaceholderText("inspection, repair request, invoice")
        goal = W.QSpinBox()
        goal.setRange(1, 500)
        goal.setValue(self.focus.goal)
        fields.addRow("Names", aliases)
        fields.addRow("Topics", topics)
        fields.addRow("Daily goal", goal)
        box.addLayout(fields)
        learning = W.QCheckBox("Suggest ratings and impact from my saved reviews")
        learning.setChecked(bool(self.focus.learning))
        box.addWidget(learning)
        detail = label("Stored in the local catalog. Turn off suggestions at any time. Your reviews and focus matches stay available.", "summary")
        detail.setWordWrap(True)
        box.addWidget(detail)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.Save | W.QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        box.addWidget(buttons)
        if dialog.exec() == W.QDialog.Accepted:
            try:
                focus = replace(self.focus, aliases=aliases.text().strip(), topics=topics.text().strip(),
                                goal=goal.value(), learning=learning.isChecked())
                self.focus = save_focus(self.owner.conn, self.scope, focus)
                self._learn()
                self.render()
                self.feedback.setText("Focus saved · Choose My focus or For you in the Show menu.")
            except (sqlite3.Error, ValueError) as exc:
                W.QMessageBox.warning(self, "Could not save preferences", str(exc))
        dialog.deleteLater()

    def _save(self, advance):
        if not self.current:
            return
        rating, impact, note, ms = self._form()
        if not rating:
            self.feedback.setText("Pick a usefulness rating. Choose Needs context if you’re unsure.")
            self.buttons["unsure"].setFocus()
            return
        self._record(Decision(rating, impact, note, ms), advance)

    def _remove(self):
        if self.current in self.decisions and W.QMessageBox.question(
                self, "Remove review", "Remove this file’s rating, impact and note in this space?",
                W.QMessageBox.Yes | W.QMessageBox.No, W.QMessageBox.No) == W.QMessageBox.Yes:
            self._record(None, False)

    def _record(self, new, advance):
        row = self.rows[self.current]
        before = self.decisions.get(row.path)
        try:
            after = save_decision(self.owner.conn, self.scope, row, before, new)
        except (OSError, sqlite3.Error, ValueError) as exc:
            W.QMessageBox.warning(self, "Could not save review", str(exc))
            return
        self.history.append((self.scope, row, before, after))
        self.history = self.history[-100:]
        self._apply(row, after)
        self.feedback.setText(("Saved · " if after else "Removed · ") + row.name[:48])
        self.render(row.path, advance=advance)
        if after and self.round_paths and all(p in self.decisions for p in self.round_paths):
            self.feedback.setText(f"★ Round complete · {len(self.round_paths)} reviewed. Finish round to return to the map.")
        elif after and self.goal.value() >= self.focus.goal:
            self.feedback.setText("✓ Daily goal reached · Review saved.")

    def _apply(self, row, decision):
        if decision:
            self.decisions[row.path] = decision
        else:
            self.decisions.pop(row.path, None)
        self.drafts.pop((self.scope, key(row)), None)
        if self.current == row.path:
            self.current = None
        self._learn()

    def _undo(self):
        index = next((i for i in reversed(range(len(self.history))) if self.history[i][0] == self.scope), None)
        if index is None:
            return
        scope, row, before, after = self.history[index]
        try:
            if row.path not in self.rows or key(row) != key(self.rows[row.path]):
                raise ValueError("The recording is no longer available in this map.")
            restored = save_decision(self.owner.conn, scope, row, after, before)
        except (OSError, sqlite3.Error, ValueError) as exc:
            W.QMessageBox.warning(self, "Could not undo", str(exc))
            return
        del self.history[index]
        for i in reversed(range(index)):
            space, old, previous, last = self.history[i]
            if scope == space and key(old) == key(row):
                if last == before:
                    self.history[i] = space, old, previous, restored
                break
        self._apply(row, restored)
        self.render(row.path)
        self.feedback.setText(f"Undid review · {row.name[:64]}")

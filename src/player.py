#!/usr/bin/env python3
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shlex
import signal
import sqlite3
import subprocess
import tempfile
import sys
import time
from bisect import bisect_right
from pathlib import Path
from shutil import which
from string import Template

import vlc
from PySide6.QtCore import QAbstractListModel, QEvent, QModelIndex, QDate, QItemSelection, QSettings, QSignalBlocker, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QActionGroup, QDesktopServices, QPainter, QPixmap, QIcon, QFont, QColor, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QAbstractItemView, QCheckBox, QCompleter, QDateEdit, QDialog, QDialogButtonBox, QFormLayout,
    QGridLayout, QHeaderView, QTableView, QTabWidget, QStackedWidget, QStyle,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget, QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSlider, QSplitter,
    QSplitterHandle,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


from catalog_schema import IMAGE_EXTENSIONS, LIBRARY_EXTENSIONS, MEDIA_EXTENSIONS, VIDEO_EXTENSIONS, init_db, init_review
from cloud_import import CloudImportDialog
from file_actions import copy_paths, file_menu
import index_control
from review_index import IndexPill, ready
from review_map import ReviewMap
from review_bookmarks import (BookmarkDialog, BookmarkTimeline, delete_bookmark,
                              load_bookmarks, save_bookmark, source_key)
from review_theme import ThemeMenu, voice_colour
from review_timeline import DetectionBands, LANES, lane_for
from review_video import ReviewVideo
from review_captions import CaptionControls
from subtitle_files import Output, SubtitleFiles, file_actions as output_actions, open_local
from review_lab import upload_selection
from review_languages import LanguageDialog, LanguageOptions, index_command
from speech_languages import language_metadata
from review_speakers import confirm_speakers, edit_words
from speaker_review import ReviewHistory, SpeakerReview, load_review
from video_editor import VideoCanvas, VideoEditor
from review_library import (GROUPS, HEADERS, STATUS_NAMES, CatalogReader, LibraryModel, Recording, add_label,
                            in_folder, saved_labels, sort_recordings)
from studio_inspectors import INSPECTIONS, add_inspection_arguments, add_inspection_menu, run_requested_inspection, show_inspection


class PanelHandle(QSplitterHandle):
    def __init__(self, parent):
        super().__init__(Qt.Vertical, parent)
        self.setToolTip("Drag to resize Transcript and Analysis events. Double-click for the default height.")
        self.setCursor(Qt.SplitVCursor)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            y = self.height() // 2
            colours = self.window().theme
            painter.fillRect(0, y, self.width(), 1, QColor(colours["line"]))
            painter.fillRect(self.width() // 2 - 32, y - 2, 64, 5,
                             QColor(colours["link" if self.underMouse() else "muted"]))

    def mouseDoubleClickEvent(self, event):
        self.splitter().setSizes([520, 285])
        event.accept()


class ReviewSplitter(QSplitter):
    def createHandle(self):
        return PanelHandle(self)


class ImportDialog(QFileDialog):
    """Keep the standard Qt browser, with a writable location bar in both import modes."""

    def __init__(self, parent, *, folder=False):
        super().__init__(parent)
        self.setOption(QFileDialog.DontUseNativeDialog)
        self.setWindowTitle("Add every supported media file in a folder" if folder else "Add media files")
        self.setFileMode(QFileDialog.Directory if folder else QFileDialog.ExistingFiles)
        self.setOption(QFileDialog.ShowDirsOnly, folder)
        if not folder:
            extensions = " ".join("*" + ext for ext in sorted(LIBRARY_EXTENSIONS))
            self.setNameFilter(f"Media files ({extensions});;All files (*)")
        self.setDirectory(str(Path.home()))
        self.setLabelText(QFileDialog.LookIn, "&Path")
        self.address = self.findChild(QComboBox, "lookInCombo")
        self.address.setEditable(True)
        self.address.setInsertPolicy(QComboBox.NoInsert)
        self.address.setCompleter(None)
        self.address.setToolTip("Type or paste a local path and press Enter. Ctrl+L selects the current path.")
        self.path_edit = self.address.lineEdit()
        self.path_edit.setClearButtonEnabled(True)
        self.path_edit.setPlaceholderText("Type or paste a folder path" if folder else "Type or paste a file or folder path")
        self.filename = self.findChild(QLineEdit, "fileNameEdit")
        self.go = QPushButton("Go")
        self.go.setAutoDefault(False)
        self.go.clicked.connect(self._navigate)
        self.layout().itemAtPosition(0, 1).layout().insertWidget(1, self.go)
        self.error = QLabel()
        self.error.setProperty("warning", True)
        self.error.setTextFormat(Qt.PlainText)
        self.error.setWordWrap(True)
        self.error.hide()
        self.layout().addWidget(self.error, self.layout().rowCount(), 0, 1, -1)
        self.path_edit.textChanged.connect(self.error.hide)
        self.confirm = self.findChild(QDialogButtonBox).button(QDialogButtonBox.Open)
        self.path_edit.textEdited.connect(lambda text: self.confirm.setEnabled(bool(text.strip())))
        self.address.installEventFilter(self)
        self.path_edit.installEventFilter(self)
        QShortcut(QKeySequence("Ctrl+L"), self, activated=self._edit_path)
        self.resize(max(self.width(), 860), max(self.height(), 510))

    def showEvent(self, event):
        super().showEvent(event)
        self.address.setFocus()

    def _edit_path(self):
        self.address.setFocus()
        self.path_edit.selectAll()

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.FocusIn and watched is self.address
                and event.reason() != Qt.MouseFocusReason and not self.path_edit.isModified()):
            # The combo box resets the selection while processing focus-in.
            QTimer.singleShot(0, self.path_edit, self.path_edit.selectAll)
        if (event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter)
                and watched in (self.address, self.path_edit) and not self.address.view().isVisible()):
            self._navigate()
            return True
        return super().eventFilter(watched, event)

    def _navigate(self):
        text = self.path_edit.text().strip()
        try:
            if len(text) >= 2 and text[0] in "\"'" and text[-1] == text[0]:
                quoted = shlex.split(text)
                if len(quoted) != 1:
                    raise ValueError("Enter a single file or folder path.")
                text = quoted[0]
            if text.lower().startswith("file:"):
                url = QUrl(text)
                if not url.isValid() or url.host() not in ("", "localhost"):
                    raise ValueError("Enter a local file or folder path.")
                url.setHost("")
                text = url.toLocalFile()
            if not text:
                raise ValueError("Enter a path.")
            path = Path(self.directory().absolutePath()) / Path(text).expanduser()
            folder = path.is_dir()
            if not folder:
                if self.fileMode() == QFileDialog.Directory:
                    raise ValueError("Choose an existing folder.")
                if not path.is_file():
                    raise ValueError("File or folder not found. Check the path and try again.")
                if path.suffix.lower() not in LIBRARY_EXTENSIONS:
                    raise ValueError("Choose a supported audio, video or image file.")
        except (OSError, RuntimeError, ValueError) as exc:
            self.error.setText(str(exc))
            self.error.show()
            self._edit_path()
            return False

        # The list and detail views share their selection even when setDirectory()
        # resolves to the current folder. Drop any old choices before navigating.
        self.findChild(QListView, "listView").selectionModel().clear()
        self.filename.clear()
        self.setDirectory(str(path if folder else path.parent))
        self.address.setEditText(self.directory().absolutePath())
        if not folder:
            self.selectFile(str(path))
        self.confirm.setEnabled(bool(self.selectedFiles()))
        self.filename.setFocus()
        return not folder or self.fileMode() == QFileDialog.Directory

    def accept(self):
        # Clicking Open or Choose after pasting must never import the previous location.
        if self.path_edit.isModified() and not self._navigate():
            return
        super().accept()


class PhotoView(QWidget):
    def __init__(self):
        super().__init__()
        self.picture = QPixmap()
        self.setMinimumSize(160, 120)

    def load(self, path):
        from PIL import ImageOps
        from PIL.ImageQt import ImageQt
        from image_fingerprint import open_photo
        with open_photo(path) as image:
            image.thumbnail((2048, 2048))
            oriented = ImageOps.exif_transpose(image).convert("RGBA")
            self.picture = QPixmap.fromImage(ImageQt(oriented))
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.fillRect(self.rect(), QColor("#090f16"))
            if self.picture.isNull():
                return
            size = self.picture.size().scaled(self.size(), Qt.KeepAspectRatio)
            target = self.rect()
            target.setSize(size)
            target.moveCenter(self.rect().center())
            painter.setRenderHint(QPainter.SmoothPixmapTransform)
            painter.drawPixmap(target, self.picture, self.picture.rect())


class ImportWorker(QThread):
    progress = Signal(int, str)
    completed = Signal(object)
    failed = Signal(str)

    def __init__(self, selections, db_path, known_paths):
        super().__init__()
        self.selections = selections
        self.db_path = db_path
        self.known_paths = known_paths

    def run(self):
        conn = None
        activity = index_control.Activity("worker")
        try:
            paths = {}
            errors = []
            seen = 0
            next_check = 0

            def scan_error(error):
                errors.append(str(error))

            for selected in map(Path, self.selections):
                candidates = (selected,)
                if selected.is_dir():
                    candidates = (root / name for root, _, files in selected.walk(on_error=scan_error)
                                  for name in files)
                for candidate in candidates:
                    if self.isInterruptionRequested():
                        return
                    if time.monotonic() >= next_check:
                        if index_control.paused():
                            activity.update("paused")
                            while index_control.paused():
                                if self.isInterruptionRequested():
                                    return
                                self.msleep(250)
                            activity.update("active")
                        next_check = time.monotonic() + .25
                    if candidate.suffix.lower() not in LIBRARY_EXTENSIONS:
                        continue
                    try:
                        path = candidate.resolve(strict=True)
                        if not path.is_file():
                            continue
                        seen += 1
                        if str(path) not in self.known_paths:
                            paths[str(path)] = path.stat().st_mtime_ns
                        if seen % 100 == 0:
                            self.progress.emit(seen, path.name)
                    except (OSError, RuntimeError) as error:
                        errors.append(str(error))
            conn = sqlite3.connect(self.db_path, timeout=5)
            with conn:
                conn.executemany("INSERT OR IGNORE INTO review_sources VALUES (?, ?)", paths.items())
            self.completed.emit((conn.total_changes, seen, errors))
        except Exception as error:
            self.failed.emit(str(error))
        finally:
            activity.close()
            if conn is not None:
                conn.close()


START_ROLE = Qt.ItemDataRole.UserRole
BOOKMARK_ROLE = START_ROLE + 1
SEGMENTS_PER_PAGE = 35
ARROW_STEPS = {0: "One frame (pause)", 1: "1 second", 5: "5 seconds", 10: "10 seconds", 30: "30 seconds"}
MAX_EVENTS_PER_VIEW = max(100, int(os.environ.get("OPHANIM_AV_UI_EVENT_LIMIT", "1500")))
OUTPUT_ROLE = START_ROLE + 4
OUTPUT_FILES = (
    ("Object and motion preview", "annotated-preview.mp4"),
    ("Object events", "object-events.json"),
    ("Motion intervals", "motion-intervals.json"),
    ("Sound detections", "sound-index.json"),
    ("Image and video detection summary", "object-index.json"),
    ("Motion and scene summary", "av-context-index.json"),
    ("Scene analysis", "scenes.json"),
    ("Review intervals", "review-intervals.json"),
    ("Performance metrics", "performance-metrics.json"),
    ("Processing manifest", "manifest.json"),
)


def format_time(seconds: float, milliseconds: bool = False) -> str:
    value = max(0.0, float(seconds))
    whole = int(value)
    hours, remainder = divmod(whole, 3600)
    minutes, secs = divmod(remainder, 60)
    if milliseconds:
        ms = int(round((value - whole) * 1000.0))
        return f"{hours:02}:{minutes:02}:{secs:02}.{ms:03}"
    return f"{hours:02}:{minutes:02}:{secs:02}"


class EventModel(QAbstractListModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.visible = []
        self.error = ""
        self.kind = "all"
        self.swatches = {}
        for name, (_, colour) in LANES.items():
            swatch = QPixmap(12, 12)
            swatch.fill(QColor(colour))
            self.swatches[name] = QIcon(swatch)

    def set_events(self, rows, error=""):
        self.rows = rows
        self.error = error if not rows else ""
        self.filter_kind(self.kind)

    def filter_kind(self, kind):
        self.beginResetModel()
        self.kind = kind
        self.visible = self.rows if kind == "all" else [r for r in self.rows if r["kind"] == kind]
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        if parent.isValid():
            return 0
        return len(self.visible) or int(bool(self.error) and self.kind == "all")

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        if not self.visible:
            return f"Indexer error: {self.error}" if role == Qt.DisplayRole else None
        row = self.visible[index.row()]
        if role == START_ROLE:
            return row["start"]
        if row["kind"] == "bookmark":
            mark = row["bookmark"]
            if role == BOOKMARK_ROLE:
                return mark
            if role == Qt.DisplayRole:
                return f"⚑  {mark.summary}"
            if role == Qt.ForegroundRole:
                return QColor(self.parent().theme["warning"])
            if role == Qt.ToolTipRole:
                return mark.tooltip
            return None
        if role == Qt.DecorationRole:
            return self.swatches.get(lane_for(row["kind"], row["label"]))
        if role == Qt.ToolTipRole:
            return row["metadata_json"]
        if role != Qt.DisplayRole:
            return None
        extra = ""
        if row["kind"] == "object":
            try:
                meta = json.loads(row["metadata_json"] or "{}")
                if isinstance(meta, dict) and "track_id" in meta:
                    extra = f"  track={meta['track_id']}"
            except ValueError:
                pass
        if row["confidence"] is not None:
            extra += f"  conf={row['confidence']:.2f}"
        return (f"{format_time(row['start'], True)} – {format_time(row['end'], True)}   "
                f"{row['kind']} · {row['label']}{extra}")


def sql_table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


class OphanimAVPlayer(QMainWindow):
    def __init__(self, db_path: Path, select_file=None) -> None:
        super().__init__()
        self.db_path = db_path
        self.pending_selection = select_file
        self.refresh_open_after_job = False
        self.speech_job = None
        self.speech_log = None
        self.transcribing_path = None
        self.pending_subtitles = None
        self.settings = QSettings("OphanimAV", "ReviewPlayer")
        self.fullscreen_state = None
        self.suite_layout = None
        self.controls_timer = QTimer(self, singleShot=True, interval=2800)
        self.controls_timer.timeout.connect(self._hide_fullscreen_controls)
        self.derived_dir = db_path.parent
        self.registry_path = self.derived_dir / "intake-sources.json"
        self.import_worker: ImportWorker | None = None
        self.conn = init_db(db_path) if not db_path.exists() else sqlite3.connect(db_path, timeout=5)
        init_review(self.conn)
        self.records = []
        self.catalog_paths = set()
        self.review_map = None
        self.pending_map = False
        self.refresh_map = False
        self.catalog_reader = None
        self.closing = False
        self.reload_pending = False
        self.catalog_ready = False
        self.sort_column = 0
        self.sort_descending = True
        self.conn.row_factory = sqlite3.Row
        self.current_media_id: int | None = None
        self.current_path: Path | None = None
        self.play_queue: list[Path] = []
        self.queue_index = -1
        self.current_work_dir: Path | None = None
        self.current_status = ""
        self.current_indexed_at = None
        self.current_error = ""
        self.bookmark_key = None
        self.bookmarks = []
        self.speaker_labels = {}
        self.speaker_key = None
        self.review_intervals: list[dict] = []
        self.word_starts: list[float] = []
        self.word_records: list[sqlite3.Row | dict] = []
        self.active_word_index = None
        self.transcript_segments = []
        self.transcript_revision = 0
        self.transcript_page = 0
        self.json_words = {}
        self.has_sql_words = False
        self.loaded_tabs = set()
        self.last_catalog_signature: tuple | None = None
        self.seeking = False
        self.opened_playback_path: Path | None = None
        self.selected_recording_path: Path | None = None

        self.vlc_instance = vlc.Instance(
            "--no-video-title-show",
            "--quiet",
            "--avcodec-hw=any",
        )
        self.audio_player = self.vlc_instance.media_player_new()
        self.player = self.audio_player

        asset = Path(__file__).resolve().parent / "assets" / "ophanimav.png"
        if not asset.is_file():
            asset = asset.parent.parent.parent / "assets" / "ophanimav.png"
        self.brand_icon = QIcon.fromTheme("ophanimav", QIcon(str(asset)))
        self.setWindowIcon(self.brand_icon)
        self.setWindowTitle("OphanimAV Review Player")
        available = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1460, available.width()), min(870, available.height() - 35))
        self.index_presence = index_control.Activity("player")
        self._build_ui()
        font = QFont("Inter")
        font.setPointSizeF(10)
        self.setFont(font)
        self.appearance = ThemeMenu(self, self.settings, self._theme_changed)
        self._arrow_preferences()
        self._bind_shortcuts()
        self.search_timer = QTimer(self, singleShot=True, interval=85)
        self.search_timer.timeout.connect(self._filter_media)
        self.media_search.textChanged.connect(lambda _: self.search_timer.start())
        self._update_actions()
        self._set_import_controls(False)
        self._refresh_catalog(force=True)

        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.last_tick = None
        self.timer.timeout.connect(self._tick)

        self.refresh_timer = QTimer(self)
        self.refresh_timer.setInterval(10000)
        self.refresh_timer.timeout.connect(self._refresh_catalog)
        self.refresh_timer.start()
        self.speech_timer = QTimer(self, interval=500)
        self.speech_timer.timeout.connect(self._check_index_job)
        self.setAcceptDrops(True)
        QApplication.instance().installEventFilter(self)

    def _build_ui(self) -> None:
        menu = self.menuBar().addMenu("File")
        self.open_action = menu.addAction("Open media…")
        self.open_action.setShortcut(QKeySequence.StandardKey.Open)
        self.open_action.triggered.connect(lambda: self._pick_media(folder=False, playback=True))
        self.addAction(self.open_action)
        self.add_current = menu.addAction("Add playing file to library")
        self.add_current.triggered.connect(lambda: self._start_import([str(self.current_path)]))
        menu.addSeparator()
        self.map_action = menu.addAction("Review map…")
        self.map_action.setShortcut("Ctrl+Shift+M")
        self.map_action.triggered.connect(lambda: self._show_review_map())
        self.cloud_action = menu.addAction("Import cloud media…")
        self.cloud_action.triggered.connect(self._cloud_import)
        self.lab_action = menu.addAction("Upload selection to lab…")
        self.lab_action.triggered.connect(lambda: upload_selection(self, self._selected()))
        menu.addSeparator()
        self.index_action = menu.addAction("Index one recording…")
        self.index_action.triggered.connect(self._choose_index_file)
        self.index_selected = menu.addAction("Index selected recording")
        self.index_selected.triggered.connect(lambda: self._index_file(self.selected_recording_path))
        self.language_action = menu.addAction("Transcribe / translate selected…")
        self.language_action.triggered.connect(lambda: self._language_dialog(self.selected_recording_path))
        menu.addSeparator()
        open_dir = QAction("Open source directory", self)
        open_dir.triggered.connect(self._open_source_directory)
        menu.addAction(open_dir)
        open_results = QAction("Open analysis directory", self)
        open_results.triggered.connect(self._open_analysis_directory)
        menu.addAction(open_results)
        add_inspection_menu(self)

        root = QWidget(self)
        root_layout = QHBoxLayout(root)
        root_layout.setContentsMargins(12, 8, 12, 6)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.library_splitter = splitter
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(9)
        root_layout.addWidget(splitter)
        self.setCentralWidget(root)

        left = QWidget()
        left.setObjectName("libraryPane")
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(14, 12, 14, 12)
        left_layout.setSpacing(8)
        header = QHBoxLayout()
        library_title = QLabel("Recording library")
        library_title.setObjectName("paneTitle")
        header.addWidget(library_title)
        header.addStretch(1)
        self.index_pill = IndexPill(self)
        header.addWidget(self.index_pill)
        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setIcon(self.style().standardIcon(QStyle.SP_BrowserReload))
        self.refresh_button.clicked.connect(lambda: self._refresh_catalog(force=True))
        header.addWidget(self.refresh_button)
        left_layout.addLayout(header)

        intake_row = QHBoxLayout()
        self.add_files_button = QPushButton("Add files…")
        self.add_files_button.clicked.connect(self._add_files)
        intake_row.addWidget(self.add_files_button)
        self.add_folder_button = QPushButton("Add folder…")
        self.add_folder_button.clicked.connect(self._add_folder)
        intake_row.addWidget(self.add_folder_button)
        self.cloud_button = QPushButton("Cloud import…")
        self.cloud_button.setToolTip("Import from Google Drive, Google Photos, iCloud or another provider")
        self.cloud_button.clicked.connect(self.cloud_action.trigger)
        intake_row.addWidget(self.cloud_button)
        self.organize_button = QPushButton("Organize selection…")
        self.organize_button.clicked.connect(self._organize)
        intake_row.addWidget(self.organize_button)
        left_layout.addLayout(intake_row)
        self.drop_hint = QLabel("Drop media, folders or ZIP exports here")
        self.drop_hint.setObjectName("dropHint")
        self.drop_hint.setAlignment(Qt.AlignCenter)
        left_layout.addWidget(self.drop_hint)
        self.intake_status = QLabel()
        self.intake_status.setMaximumWidth(670)
        self.intake_status.setTextFormat(Qt.PlainText)
        self.statusBar().addPermanentWidget(self.intake_status)
        self.media_search = QLineEdit()
        self.media_search.setPlaceholderText("Search filenames, paths, cases…")
        self.media_search.addAction(QIcon.fromTheme("edit-find"), QLineEdit.LeadingPosition)
        self.media_search.setObjectName("librarySearch")
        self.media_search.setClearButtonEnabled(True)
        filter_row = QHBoxLayout()
        filter_row.addWidget(self.media_search, 1)
        self.status_filter = QComboBox()
        self.status_filter.addItems(["All statuses", *STATUS_NAMES.values(), "Library only"])
        self.status_filter.currentIndexChanged.connect(self._filter_media)
        filter_row.addWidget(self.status_filter)
        left_layout.addLayout(filter_row)

        filters = QGridLayout()
        filters.setColumnStretch(1, 1)
        filters.setColumnStretch(3, 1)
        self.case_filter = QComboBox()
        self.folder_filter = QComboBox()
        for i, (name, box) in enumerate((("Case", self.case_filter), ("Folder", self.folder_filter))):
            box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            box.setMinimumContentsLength(10)
            filters.addWidget(QLabel(name), i, 0)
            filters.addWidget(box, i, 1, 1, 3)
            box.currentIndexChanged.connect(self._filter_media)
        self.folder_filter.setEditable(True)
        self.folder_filter.setInsertPolicy(QComboBox.NoInsert)
        self.folder_filter.completer().setCompletionMode(QCompleter.PopupCompletion)
        self.folder_filter.completer().setFilterMode(Qt.MatchContains)
        self.folder_filter.setToolTip("Choose a folder or type part of its path to find it.")
        self.from_date = self._date_control()
        self.to_date = self._date_control()
        for col, (name, box) in enumerate((("From", self.from_date), ("To", self.to_date))):
            filters.addWidget(QLabel(name), 2, col * 2)
            filters.addWidget(box, 2, col * 2 + 1)
            box.dateChanged.connect(self._filter_media)
        left_layout.addLayout(filters)

        order = QHBoxLayout()
        self.group_by = QComboBox()
        self.group_by.addItems(GROUPS)
        self.group_by.setAccessibleName("Group recordings by")
        self.sort_by = QComboBox()
        self.sort_by.addItems(HEADERS)
        self.sort_by.setAccessibleName("Sort recordings by")
        self.order_button = QPushButton("↓")
        self.order_button.setFixedWidth(34)
        self.order_button.setAccessibleName("Reverse sort order")
        self.order_button.setToolTip("Descending · click to reverse")
        for label, control in (("Group by", self.group_by), ("Sort by", self.sort_by)):
            order.addWidget(QLabel(label))
            order.addWidget(control, 1)
        order.addWidget(self.order_button)
        left_layout.addLayout(order)
        summary = QHBoxLayout()
        self.catalog_label = QLabel("Loading recordings…")
        self.catalog_label.setObjectName("summary")
        summary.addWidget(self.catalog_label, 1)
        self.map_button = QPushButton("Review map…")
        self.map_button.setToolTip("Explore the library, rate files and see suggestions (Ctrl+Shift+M)")
        self.map_button.clicked.connect(lambda: self._show_review_map())
        summary.addWidget(self.map_button)
        clear = QPushButton("Clear filters")
        clear.clicked.connect(self._clear_filters)
        summary.addWidget(clear)
        left_layout.addLayout(summary)
        self.model = LibraryModel(self)
        self.media_list = QTableView()
        self.media_list.setModel(self.model)
        self.media_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.media_list.customContextMenuRequested.connect(self._record_context_menu)
        copy_shortcut = QShortcut(QKeySequence.StandardKey.Copy, self.media_list)
        copy_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        copy_shortcut.activated.connect(self._copy_selection)
        menu_shortcut = QShortcut(QKeySequence("Shift+F10"), self.media_list)
        menu_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        menu_shortcut.activated.connect(self._keyboard_file_menu)
        self.media_list.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.media_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.media_list.setAlternatingRowColors(True)
        self.media_list.setWordWrap(False)
        self.media_list.setShowGrid(False)
        self.media_list.verticalHeader().hide()
        self.media_list.verticalHeader().setDefaultSectionSize(29)
        header_view = self.media_list.horizontalHeader()
        header_view.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        header_view.setSectionResizeMode(QHeaderView.Interactive)
        header_view.setSectionsClickable(True)
        header_view.setSortIndicatorShown(True)
        header_view.setSortIndicator(0, Qt.DescendingOrder)
        header_view.sortIndicatorChanged.connect(self._sort_changed)
        self.media_list.setSortingEnabled(True)
        self.group_by.currentIndexChanged.connect(self._filter_media)
        self.sort_by.currentIndexChanged.connect(lambda col: header_view.setSortIndicator(col, header_view.sortIndicatorOrder()))
        self.order_button.clicked.connect(lambda: header_view.setSortIndicator(self.sort_column,
            Qt.AscendingOrder if self.sort_descending else Qt.DescendingOrder))
        for col, width in enumerate((102, 225, 75, 91, 72, 95, 150, 220, 100)):
            self.media_list.setColumnWidth(col, width)
        self.media_list.doubleClicked.connect(lambda index: self._open_record(self.model.record_at(index.row())))
        self.media_list.selectionModel().selectionChanged.connect(self._update_actions)
        left_layout.addWidget(self.media_list, 1)
        self.play_selected = QPushButton("Play selected recording")
        self.play_selected.setIcon(self.style().standardIcon(QStyle.SP_MediaPlay))
        self.play_selected.setObjectName("playSelected")
        self.play_selected.clicked.connect(self._play_selected)
        left_layout.addWidget(self.play_selected)
        splitter.addWidget(left)
        self.library_pane = left

        center = QWidget()
        center.setObjectName("playerPane")
        center_layout = QVBoxLayout(center)
        self.player_layout = center_layout
        center_layout.setContentsMargins(14, 12, 14, 12)
        center_layout.setSpacing(8)
        player_header = QHBoxLayout()
        player_title = QLabel("Playback")
        player_title.setObjectName("paneTitle")
        player_header.addWidget(player_title)
        self.player_view = QPushButton("Player view")
        self.player_view.setToolTip("Toggle the library and review panels (F9)")
        self.player_view.setCheckable(True)
        self.player_view.toggled.connect(self._set_player_view)
        player_header.addWidget(self.player_view)
        self.open_more = QPushButton("Open media…")
        self.open_more.clicked.connect(self.open_action.trigger)
        self.open_more.hide()
        player_header.addWidget(self.open_more)
        player_header.addStretch()
        self.header_widget = QWidget()
        self.header_widget.setLayout(player_header)
        player_header.setContentsMargins(0, 0, 0, 0)
        center_layout.addWidget(self.header_widget)
        self.playback_label = QLabel()
        self.playback_label.setTextFormat(Qt.PlainText)
        self.playback_label.setContextMenuPolicy(Qt.CustomContextMenu)
        self.playback_label.customContextMenuRequested.connect(self._playback_context_menu)
        self.playback_label.setToolTip("Right-click the filename to add a tag, case or collection.")
        self.playback_label.setWordWrap(True)
        self.playback_label.hide()
        center_layout.addWidget(self.playback_label)
        action_row = player_header
        self.analyze_button = QPushButton("Analyze timeline…")
        self.analyze_button.setToolTip("Mark motion, people, other objects, scene changes, possible crying and loud sounds")
        self.analyze_button.clicked.connect(lambda: self._drop_options([self.current_path], timeline=True))
        action_row.addWidget(self.analyze_button)
        self.open_source_button = QPushButton("Source folder")
        self.open_source_button.clicked.connect(self._open_source_directory)
        action_row.addWidget(self.open_source_button)
        self.open_analysis_button = QPushButton("Analysis folder")
        self.open_analysis_button.clicked.connect(self._open_analysis_directory)
        action_row.addWidget(self.open_analysis_button)
        self.external_vlc_button = QPushButton("Open in VLC")
        self.external_vlc_button.clicked.connect(self._open_external_vlc)
        action_row.addWidget(self.external_vlc_button)

        self.video_frame = VideoCanvas()
        self.video_frame.setFocusPolicy(Qt.StrongFocus)
        self.video_frame.setMouseTracking(True)
        self.captions = CaptionControls(self)
        self.video_transport = ReviewVideo(self.video_frame, self, self.captions)
        self.video_transport.stepped.connect(self._tick)
        self.video_transport.step_error.connect(lambda message: self.statusBar().showMessage(message, 6000))
        self.video_transport.media.tracksChanged.connect(self._embedded_tracks)
        self.captions.changed.connect(self._show_captions)
        self.captions.transcribe.connect(lambda: self._language_dialog(self.current_path))
        self.captions.filesRequested.connect(self._subtitle_menu)
        self.captions.tracksChanged.connect(self._refresh_files)
        for control in (self.captions.button, self.captions.selector):
            control.setContextMenuPolicy(Qt.CustomContextMenu)
            control.customContextMenuRequested.connect(
                lambda pos, widget=control: self._caption_context_menu(widget.mapToGlobal(pos)))
        self.video_frame.setContextMenuPolicy(Qt.CustomContextMenu)
        self.video_frame.customContextMenuRequested.connect(self._video_menu)
        self.video_frame.edited.connect(self._update_video_tools)
        self.video_frame.availabilityChanged.connect(self._update_video_tools)
        self.editor = VideoEditor(self, self.video_frame, self.video_transport.media.activeVideoTrack)
        self.stage = QStackedWidget()
        self.stage.setObjectName("stage")
        self.stage.setFocusPolicy(Qt.StrongFocus)
        idle = QWidget()
        idle.setObjectName("stageIdle")
        idle_layout = QVBoxLayout(idle)
        idle_layout.setAlignment(Qt.AlignCenter)
        self.stage_icon = QLabel()
        self.stage_icon.setAlignment(Qt.AlignCenter)
        self.stage_icon.setPixmap(self.brand_icon.pixmap(80, 80))
        self.stage_caption = QLabel("Drop media here to play, or select a library recording")
        self.stage_caption.setObjectName("stageCaption")
        self.stage_caption.setTextFormat(Qt.PlainText)
        self.stage_caption.setWordWrap(True)
        self.stage_caption.setAlignment(Qt.AlignCenter)
        idle_layout.addWidget(self.stage_icon)
        idle_layout.addWidget(self.stage_caption)
        self.open_button = QPushButton("Open media…   Ctrl+O")
        self.open_button.setObjectName("playSelected")
        self.open_button.clicked.connect(self.open_action.trigger)
        idle_layout.addWidget(self.open_button, 0, Qt.AlignHCenter)
        self.stage.addWidget(idle)
        self.stage.addWidget(self.video_frame)
        self.photo_view = PhotoView()
        self.stage.addWidget(self.photo_view)
        self.review_splitter = ReviewSplitter(Qt.Vertical)
        self.review_splitter.setHandleWidth(13)
        self.review_splitter.setChildrenCollapsible(False)
        center_layout.addWidget(self.review_splitter, 1)
        top = QWidget()
        playback = QVBoxLayout(top)
        playback.setContentsMargins(0, 0, 0, 0)
        playback.addWidget(self.stage, 1)
        self.review_splitter.addWidget(top)
        self.control_panel = QWidget()
        panel_layout = QVBoxLayout(self.control_panel)
        panel_layout.setContentsMargins(0, 0, 0, 0)
        playback.addWidget(self.control_panel)

        self.queue_bar = QWidget()
        queue = QHBoxLayout(self.queue_bar)
        queue.setContentsMargins(0, 0, 0, 0)
        self.previous_button = QPushButton("Previous")
        self.previous_button.clicked.connect(lambda: self._play_item(self.queue_index - 1))
        self.next_button = QPushButton("Next")
        self.next_button.clicked.connect(lambda: self._play_item(self.queue_index + 1))
        self.queue_box = QComboBox()
        self.queue_box.setAccessibleName("Now playing")
        self.queue_box.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.queue_box.activated.connect(self._play_item)
        queue.addWidget(self.previous_button)
        queue.addWidget(self.queue_box, 1)
        queue.addWidget(self.next_button)
        self.queue_bar.hide()
        panel_layout.addWidget(self.queue_bar)

        controls = QHBoxLayout()
        self.play_button = QPushButton("Play")
        self.play_button.setMinimumWidth(78)
        self.play_button.clicked.connect(self._toggle_play)
        controls.addWidget(self.play_button)
        self.stop_button = QPushButton("Stop")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self._stop_playback)
        controls.addWidget(self.stop_button)
        self.edit_button = QToolButton()
        self.edit_button.setText("↻ 90°")
        self.edit_button.setToolTip("Rotate clockwise (Ctrl+R). Open the arrow for all video edits and export.")
        self.edit_button.setPopupMode(QToolButton.MenuButtonPopup)
        self.edit_button.setMenu(self.editor.menu)
        self.edit_button.clicked.connect(lambda: self._rotate_video(1))
        self.edit_button.hide()
        controls.addWidget(self.edit_button)
        self.position = BookmarkTimeline(self)
        self.position.jump.connect(self._jump_bookmark)
        self.position.edit.connect(self._edit_bookmark)
        self.position.sliderPressed.connect(self._slider_pressed)
        self.position.sliderReleased.connect(self._slider_released)
        timeline = QVBoxLayout()
        timeline.setSpacing(0)
        timeline.addWidget(self.position)
        self.bands = DetectionBands(self.position)
        self.bands.jump.connect(self._jump_detection)
        self.bands.failed.connect(lambda error: self.statusBar().showMessage(f"Timeline unavailable · {error}", 8000))
        timeline.addWidget(self.bands)
        panel_layout.addLayout(timeline)
        self.pin_button = QToolButton()
        self.pin_button.setObjectName("frameBookmark")
        self.pin_button.setText("⚑  Bookmark")
        self.pin_button.setToolTip("Bookmark the displayed frame (Ctrl+B). Use the arrow for saved bookmarks.")
        self.pin_button.setPopupMode(QToolButton.MenuButtonPopup)
        self.pin_button.clicked.connect(self._bookmark_frame)
        self.pin_menu = QMenu(self.pin_button)
        self.pin_menu.aboutToShow.connect(self._populate_bookmark_menu)
        self.pin_button.setMenu(self.pin_menu)
        self.pin_button.setEnabled(False)
        controls.addWidget(self.pin_button)
        self.fit_button = QPushButton()
        self.fit_button.setToolTip("Fit the entire frame without resetting other edits")
        self.fit_button.clicked.connect(lambda: self.video_frame.set_edits(
            self.video_frame.edits.viewport(1, .5, .5)))
        self.fit_button.hide()
        controls.addWidget(self.fit_button)
        controls.addStretch()
        self.mute_button = QToolButton()
        self.mute_button.setAccessibleName("Mute")
        self.mute_button.setCheckable(True)
        self.mute_button.setToolTip("Mute or restore sound (Ctrl+M)")
        self.volume = QSlider(Qt.Horizontal)
        self.volume.setAccessibleName("Playback volume")
        self.volume.setRange(0, 100)
        self.volume.setValue(100)
        self.volume.setFixedWidth(80)
        self.volume.valueChanged.connect(self._volume_changed)
        self.mute_button.toggled.connect(self._apply_volume)
        controls.addWidget(self.mute_button)
        controls.addWidget(self.volume)
        self._apply_volume()
        self.time_label = QLabel("00:00:00 / 00:00:00")
        controls.addWidget(self.time_label)
        self.rate = QComboBox()
        for label, value in [
            ("0.5x", 0.5), ("1.0x", 1.0), ("1.5x", 1.5),
            ("2.0x", 2.0), ("3.0x", 3.0), ("4.0x", 4.0),
        ]:
            self.rate.addItem(label, value)
        self.rate.setCurrentText("1.0x")
        self.rate.currentIndexChanged.connect(self._set_rate)
        controls.addWidget(self.rate)
        self.use_preview = QCheckBox("Show annotated preview")
        self.use_preview.setChecked(False)
        self.use_preview.setToolTip("Toggle between source media and annotated AI preview")
        self.use_preview.toggled.connect(self._reload_current_at_same_time)
        options = QHBoxLayout()
        options.addWidget(self.use_preview)
        self.auto_skip = QCheckBox("Auto-skip inactive")
        self.auto_skip.setToolTip("Skip directly to the next review interval")
        options.addWidget(self.auto_skip)
        options.addStretch()
        options.addWidget(self.captions)
        self.full_button = QPushButton("Full screen")
        self.full_button.setToolTip("Full screen (F11 or double-click the video). Press Esc to return.")
        self.full_button.clicked.connect(self._toggle_fullscreen)
        options.addWidget(self.full_button)
        panel_layout.addLayout(controls)
        panel_layout.addLayout(options)
        splitter.addWidget(center)

        right = QWidget()
        right_layout = QVBoxLayout(right)

        search_row = QHBoxLayout()
        self.transcript_search = QLineEdit()
        self.transcript_search.setPlaceholderText("Search transcript")
        self.transcript_search.setClearButtonEnabled(True)
        self.transcript_search.returnPressed.connect(self._find_transcript)
        search_row.addWidget(self.transcript_search)
        self.word_seek = QCheckBox("Word links")
        self.word_seek.setChecked(True)
        self.word_seek.setToolTip("Show clickable time links for individual words")
        self.word_seek.toggled.connect(lambda: self._render_page(self.transcript_page))
        search_row.addWidget(self.word_seek)
        self.find_button = QPushButton("Find")
        self.find_button.clicked.connect(self._find_transcript)
        search_row.addWidget(self.find_button)
        self.language_button = QPushButton("Transcribe / translate…")
        self.language_button.clicked.connect(lambda: self._language_dialog(self.current_path))
        search_row.addWidget(self.language_button)
        self.speaker_button = QPushButton("Confirm speakers…")
        self.speaker_button.setToolTip("Estimate voices locally, listen to examples and confirm individual passages")
        self.speaker_button.setEnabled(False)
        self.speaker_button.clicked.connect(self._confirm_speakers)
        search_row.addWidget(self.speaker_button)
        right_layout.addLayout(search_row)

        self.transcript_view = QTextBrowser()
        self.transcript_view.setOpenLinks(False)
        self.transcript_view.anchorClicked.connect(self._seek_from_anchor)
        self.transcript_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.transcript_view.customContextMenuRequested.connect(self._transcript_menu)
        for shortcut, redo in (("Ctrl+Z", False), ("Ctrl+Shift+Z", True), ("Ctrl+Y", True)):
            action = QShortcut(QKeySequence(shortcut), self.transcript_view)
            action.setContext(Qt.WidgetWithChildrenShortcut)
            action.activated.connect(lambda forward=redo: self._edit_transcript(redo=forward))
        right_layout.addWidget(self.transcript_view)
        self.empty_transcript = QWidget()
        empty_layout = QVBoxLayout(self.empty_transcript)
        self.empty_message = QLabel()
        self.empty_message.setWordWrap(True)
        self.empty_message.setTextFormat(Qt.PlainText)
        empty_layout.addWidget(self.empty_message)
        self.retry_transcript = QPushButton("Retry transcription now")
        self.retry_transcript.setObjectName("retryTranscript")
        self.retry_transcript.setToolTip("Transcribe the open recording locally on CPU")
        self.retry_transcript.clicked.connect(lambda: self._index_file(self.current_path, retry_empty=True))
        empty_layout.addWidget(self.retry_transcript, 0, Qt.AlignLeft)
        empty_layout.addStretch()
        right_layout.addWidget(self.empty_transcript, 1)
        self.empty_transcript.hide()
        self.transcript_nav = QWidget()
        nav = QHBoxLayout(self.transcript_nav)
        nav.setContentsMargins(0, 0, 0, 0)
        self.prev_page = QPushButton("Previous")
        self.next_page = QPushButton("Next")
        self.page_label = QLabel()
        for widget in (self.prev_page, self.page_label, self.next_page):
            nav.addWidget(widget)
        self.prev_page.clicked.connect(lambda: self._render_page(self.transcript_page - 1))
        self.next_page.clicked.connect(lambda: self._render_page(self.transcript_page + 1))
        right_layout.addWidget(self.transcript_nav)
        self.transcript_nav.hide()

        event_header = QHBoxLayout()
        event_header.addWidget(QLabel("Event type"))
        self.event_filter = QComboBox()
        self.event_filter.addItems(["all", "bookmark", *LANES, "speech"])

        event_header.addWidget(self.event_filter)
        self.event_search = QLineEdit()
        self.event_search.setPlaceholderText("Search events, notes and tracks")
        self.event_search.setClearButtonEnabled(True)
        event_header.addWidget(self.event_search, 1)
        self.event_summary_label = QLabel()
        event_header.addWidget(self.event_summary_label)
        events_tab = QWidget()
        events_layout = QVBoxLayout(events_tab)
        events_layout.addLayout(event_header)
        self.detection_summary = QLabel()
        self.detection_summary.setWordWrap(True)
        self.detection_summary.hide()
        events_layout.addWidget(self.detection_summary)
        self.event_list = QListView()
        self.events = EventModel(self)
        self.event_list.setModel(self.events)
        self.event_list.setUniformItemSizes(True)
        self.event_search_timer = QTimer(self, singleShot=True, interval=240)
        self.event_search_timer.timeout.connect(self._reload_events)
        self.event_search.textChanged.connect(lambda: self.event_search_timer.start())
        self.event_filter.currentTextChanged.connect(self._reload_events)
        self.event_list.clicked.connect(self._seek_from_item)
        self.event_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.event_list.customContextMenuRequested.connect(self._event_context_menu)
        events_layout.addWidget(self.event_list)
        self.details = QTabWidget()
        self.details.addTab(right, "Transcript")
        self.details.addTab(events_tab, "Analysis events")
        files = QWidget()
        file_layout = QVBoxLayout(files)
        file_actions = QHBoxLayout()
        self.copy_output_button = QPushButton("Copy path")
        self.copy_output_button.setEnabled(False)
        self.copy_output_button.clicked.connect(self._copy_output_path)
        self.export_button = QPushButton("Export selected…")
        self.export_button.setEnabled(False)
        self.export_button.clicked.connect(self._export_selected)
        self.load_preview_button = QPushButton("Load finished AI preview")
        self.load_preview_button.clicked.connect(self._load_finished_preview)
        self.auto_load_preview = QCheckBox("Switch when preview finishes")
        for widget in (self.export_button, self.copy_output_button, self.load_preview_button, self.auto_load_preview):
            file_actions.addWidget(widget)
        self.subtitle_files = None
        self.output_list = QListWidget()
        self.output_list.setAlternatingRowColors(True)
        self.output_list.setSpacing(2)
        self.output_list.setTextElideMode(Qt.ElideMiddle)
        self.output_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.output_path = QLineEdit()
        self.output_path.setReadOnly(True)
        self.output_path.setAccessibleName("Selected file path")
        self.output_path.setPlaceholderText("Select a file to see its location")
        self.reveal_button = QPushButton("Show in folder")
        self.reveal_button.setEnabled(False)
        self.reveal_button.clicked.connect(self._reveal_output)
        self.output_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.output_list.customContextMenuRequested.connect(self._output_menu)
        self.output_list.currentItemChanged.connect(self._output_selected)
        self.output_list.itemDoubleClicked.connect(self._open_output_item)
        file_layout.addLayout(file_actions)
        file_layout.addWidget(self.output_list)
        location = QHBoxLayout()
        location.addWidget(self.output_path, 1)
        location.addWidget(self.reveal_button)
        file_layout.addLayout(location)
        self.details.addTab(files, "Files")
        self.details.currentChanged.connect(self._load_detail_tab)
        self.details.setMinimumHeight(120)
        self.review_splitter.addWidget(self.details)
        self.review_splitter.setSizes([520, 285])
        saved_split = self.settings.value("reviewSplitter")
        if saved_split:
            self.review_splitter.restoreState(saved_split)

        splitter.setSizes([645, 785])

    def _theme_changed(self, colours):
        self.theme = colours
        if self.review_map:
            self.review_map.apply_theme()
        scrollbar = self.transcript_view.verticalScrollBar()
        position = scrollbar.value()
        self._render_page(self.transcript_page)
        scrollbar.setValue(position)
        self.event_list.viewport().update()
        if 2 in self.loaded_tabs:
            self._load_outputs()

    def _arrow_preferences(self):
        self.arrow_menu = self.menuBar().addMenu("Settings").addMenu("Left / Right arrows")
        self.arrow_group = QActionGroup(self)
        saved = str(self.settings.value("playback/arrowSeconds", "0"))
        self.arrow_seconds = next((s for s in ARROW_STEPS if str(s) == saved), 0)
        for seconds, label in ARROW_STEPS.items():
            action = self.arrow_menu.addAction(label)
            action.setData(seconds)
            action.setCheckable(True)
            self.arrow_group.addAction(action)
            action.setChecked(seconds == self.arrow_seconds)
        self.arrow_group.triggered.connect(self._set_arrow_step)
        self.video_frame.setToolTip(self.video_frame.toolTip() + "\nClick the video, then use ← / → to step. "
                                    "Choose the interval in Settings.")

    def _set_arrow_step(self, action):
        self.arrow_seconds = action.data()
        self.settings.setValue("playback/arrowSeconds", self.arrow_seconds)
        self.settings.sync()
        self.statusBar().showMessage(f"Left / Right arrows · {action.text()}", 4000)
        if self.player is self.video_transport:
            self.video_frame.setFocus()

    def _bind_shortcuts(self) -> None:
        QShortcut(QKeySequence("F9"), self, activated=self.player_view.click)
        QShortcut(QKeySequence("Ctrl+R"), self, activated=lambda: self._rotate_video(1))
        QShortcut(QKeySequence("Ctrl+Shift+R"), self, activated=lambda: self._rotate_video(-1))
        QShortcut(QKeySequence("Ctrl+M"), self, activated=self.mute_button.click)
        QShortcut(QKeySequence("Alt+Right"), self, activated=self.next_button.click)
        QShortcut(QKeySequence("Alt+Left"), self, activated=self.previous_button.click)
        QShortcut(QKeySequence("F11"), self, activated=self._toggle_fullscreen)
        QShortcut(QKeySequence("Esc"), self, activated=self._leave_fullscreen)
        QShortcut(QKeySequence("Ctrl+B"), self, activated=self._bookmark_frame)
        play_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Space), self.media_list, activated=self._toggle_play)
        play_shortcut.setContext(Qt.WidgetShortcut)
        QShortcut(
            QKeySequence("Ctrl+F"),
            self,
            activated=self._focus_transcript,
        )

    def _focus_transcript(self):
        self._leave_fullscreen()
        self.player_view.setChecked(False)
        self.details.setCurrentIndex(0)
        self.transcript_search.setFocus(Qt.ShortcutFocusReason)

    def _set_player_view(self, enabled):
        self._leave_fullscreen()
        if enabled:
            self.suite_layout = (self.library_splitter.saveState(), self.review_splitter.saveState())
        self.library_pane.setVisible(not enabled)
        self.details.setVisible(not enabled)
        self.open_more.setVisible(enabled)
        self.player_view.setText("Show suite" if enabled else "Player view")
        if not enabled and self.suite_layout:
            self.library_splitter.restoreState(self.suite_layout[0])
            self.review_splitter.restoreState(self.suite_layout[1])
            self.suite_layout = None
        self.stage.setFocus()

    def _toggle_fullscreen(self):
        if self.fullscreen_state is not None:
            self._leave_fullscreen()
            return
        if not self.current_path:
            return
        self.fullscreen_state = (self.windowState(), self.library_splitter.saveState(),
                                 self.review_splitter.saveState())
        for widget in (self.library_pane, self.header_widget, self.playback_label, self.details,
                       self.menuBar(), self.statusBar()):
            widget.hide()
        self.centralWidget().layout().setContentsMargins(0, 0, 0, 0)
        self.player_layout.setContentsMargins(0, 0, 0, 0)
        self.full_button.setText("Exit full screen")
        self.showFullScreen()
        self.stage.setFocus()
        self._reveal_controls()

    def _leave_fullscreen(self):
        if self.fullscreen_state is None:
            return
        state, library, review = self.fullscreen_state
        self.fullscreen_state = None
        self.controls_timer.stop()
        self.setWindowState(state)
        for widget in (self.header_widget, self.playback_label, self.menuBar(), self.statusBar(), self.control_panel):
            widget.show()
        self.library_pane.setVisible(self.suite_layout is None)
        self.details.setVisible(self.suite_layout is None)
        self.centralWidget().layout().setContentsMargins(12, 8, 12, 6)
        self.player_layout.setContentsMargins(14, 12, 14, 12)
        self.full_button.setText("Full screen")
        self.library_splitter.restoreState(library)
        self.review_splitter.restoreState(review)

    def _reveal_controls(self):
        if self.fullscreen_state is not None:
            self.control_panel.show()
            self.controls_timer.start()

    def _hide_fullscreen_controls(self):
        if self.fullscreen_state is None:
            return
        if self.seeking or self.control_panel.underMouse() or QApplication.activePopupWidget():
            self.controls_timer.start()
        elif self.player is self.video_transport and self.player.is_playing():
            self.control_panel.hide()

    def _embedded_tracks(self):
        if self.video_transport.media.subtitleTracks():
            self.captions.add_embedded()

    def _show_captions(self):
        if self.player is self.video_transport:
            media = self.video_transport.media
            active = self.captions.current == "embedded" and self.captions.button.isChecked()
            track = 0 if active else -1
            if media.activeSubtitleTrack() != track:
                media.setActiveSubtitleTrack(track)
            self.video_transport.update_caption(media.position())
        elif self.current_path and self.stage.currentIndex() == 0:
            self.stage_caption.setText(self.captions.at(self.player.get_time()) or "Audio recording")

    def _reset_captions(self, preferred=None):
        embedded = self.player is self.video_transport and bool(self.video_transport.media.subtitleTracks())
        rows = []
        corrected = []
        if self.current_media_id is not None:
            review = load_review(self.conn, self.speaker_key) if self.speaker_key else None
            try:
                use_catalog = not (self.current_work_dir / "transcript.srt").stat().st_size
            except OSError:
                use_catalog = True
            if use_catalog or (review and review.corrections):
                rows = self.conn.execute("""
                    SELECT start, end, text FROM transcript WHERE media_id=? ORDER BY start, id
                """, (self.current_media_id,)).fetchall()
                if review and review.corrections:
                    edited = review.transcript_rows(rows)
                    if any(r.get("edited") for r in edited):
                        corrected = edited
                if not use_catalog:
                    rows = []
        self.captions.reset(self.current_path, self.current_work_dir, preferred, embedded=embedded,
                            catalog=rows, corrected=corrected)

    def _start_media(self, path, audio_only):
        self.audio_player.stop()
        self.video_transport.detach()
        self.editor.set_source(None if audio_only else path)
        self._set_stage(audio_only)
        self._set_review_source(video=not audio_only, audio=True)
        if audio_only:
            self.player = self.audio_player
            media = self.vlc_instance.media_new_path(str(path))
            media.add_option(":no-video")
            self.audio_player.set_media(media)
            media.release()
            self.stage.setFocus()
        else:
            self.player = self.video_transport
            self.video_transport.open(path)
            self.video_frame.setFocus()
        self._reset_captions()
        self._set_rate()
        self._apply_volume()
        self.player.play()

    def _set_review_source(self, *, video=False, audio=False):
        self.speaker_key = None
        self.position.set_duration(0)
        self.position.setValue(0)
        self.bands.load(self.db_path, self.current_media_id if audio else None)
        if audio:
            try:
                self.speaker_key = source_key(self.current_path)
            except OSError as error:
                self.statusBar().showMessage(str(error), 6000)
        self.speaker_button.setEnabled(bool(self.speaker_key))
        self.bookmark_key = self.speaker_key if video else None
        self._reload_bookmarks()
        self._update_video_tools()

    def _confirm_speakers(self):
        if not self.speaker_key:
            return
        if self.player.is_playing():
            self.player.pause()
        try:
            if source_key(self.current_path) != self.speaker_key:
                raise ValueError("The recording changed. Reopen it before reviewing speakers.")
            confirm_speakers(self, self.current_path, self.conn, self.current_media_id)
            self._reload_review()
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as error:
            QMessageBox.warning(self, "Could not review speakers", str(error))

    def _reload_review(self):
        position = self.transcript_view.verticalScrollBar().value()
        page = self.transcript_page
        if self.current_media_id is not None:
            self.json_words = {}
            self._load_transcript(self.current_media_id, self.current_work_dir)
            self._render_page(min(page, (len(self.transcript_segments) - 1) // SEGMENTS_PER_PAGE))
            self.transcript_view.verticalScrollBar().setValue(position)
        self._reset_captions()
        if (self.captions.current == "original" and self.captions.button.isChecked()
                and "corrected" in self.captions.choices):
            self.captions.select("corrected")
        self._refresh_files()

    def _edit_transcript(self, index=None, *, redo=None):
        if not self.speaker_key:
            return
        try:
            key = self.speaker_key
            review = load_review(self.conn, key) or SpeakerReview("", [])
            if source_key(self.current_path) != key:
                raise ValueError("Recording changed. Reopen it before editing.")
            if review.revision != self.transcript_revision:
                self._reload_review()
                raise ValueError("Another window changed this review. The transcript has been refreshed.")
            history = ReviewHistory(self.conn, key, review)
            if redo is not None:
                if history.action(redo):
                    history.move(redo)
                else:
                    return
            else:
                if not 0 <= index < len(self.transcript_segments):
                    return
                if self.player.is_playing():
                    self.player.pause()
                cue = self.transcript_segments[index]
                if not edit_words(self, review, [cue]):
                    return
                if self.speaker_key != key or source_key(self.current_path) != key:
                    raise ValueError("Recording changed. Reopen it before editing.")
                ms = round(cue["start"] * 1000)
                turn = next((i for i, t in enumerate(review.turns) if t.end > ms), 0)
                history.commit("transcript edit", turn)
            self._reload_review()
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
            QMessageBox.warning(self, "Could not edit transcript", str(error))

    def _reload_bookmarks(self, refresh=False):
        marks = load_bookmarks(self.conn, self.bookmark_key) if self.bookmark_key else []
        if marks == self.bookmarks:
            return
        self.bookmarks = marks
        self.position.set_bookmarks(marks)
        self.loaded_tabs.discard(1)
        if refresh and self.details.currentIndex() == 1:
            self._load_detail_tab(1)

    def _update_video_tools(self):
        available = bool(self.bookmark_key and self.video_transport.frame_us is not None
                         and not self.video_frame.image.isNull())
        self.pin_button.setEnabled(available)
        self.edit_button.setVisible(self.editor.source is not None)
        self.edit_button.setEnabled(not self.video_frame.image.isNull())
        zoom = self.video_frame.edits.zoom
        self.fit_button.setVisible(available and zoom > 1)
        self.fit_button.setText(f"{zoom:.2f}× · Fit")

    def _rotate_video(self, turns):
        if self.editor.source is not None and not self.video_frame.image.isNull():
            self.editor.change(self.video_frame.edits.rotate(turns))
            self._reveal_controls()

    def _populate_bookmark_menu(self):
        self._reload_bookmarks(refresh=True)
        self._bookmark_actions(self.pin_menu)

    def _bookmark_actions(self, menu):
        menu.clear()
        if not self.bookmarks:
            menu.addAction("No bookmarks yet").setEnabled(False)
        for mark in self.bookmarks:
            actions = menu.addMenu(mark.summary.replace("&", "&&"))
            actions.setToolTip(mark.tooltip)
            actions.addAction("Jump to frame", lambda checked=False, m=mark: self._jump_bookmark(m))
            actions.addAction("Edit bookmark…", lambda checked=False, m=mark: self._edit_bookmark(m))

    def _video_menu(self, position):
        if not self.pin_button.isEnabled():
            return
        playing = self.player.is_playing()
        position_us = self.video_transport.frame_us
        self.player.pause()
        menu = QMenu(self)
        pin = menu.addAction("Bookmark this frame…    Ctrl+B")
        self._bookmark_actions(menu.addMenu("Saved bookmarks"))
        menu.addMenu("Video edits").addActions(self.editor.menu.actions())
        fill = menu.addAction("Fill playback pane")
        fit = menu.addAction("Fit video")
        fit.setEnabled(self.video_frame.edits.zoom > 1)
        # The context menu is temporary. Share the actions, keeping Settings alive.
        menu.addMenu(self.arrow_menu.title()).addActions(self.arrow_group.actions())
        chosen = menu.exec(self.video_frame.mapToGlobal(position))
        if chosen == pin:
            self._bookmark_at(position_us)
        elif chosen == fill:
            self.video_frame.fill_pane()
        elif chosen == fit:
            self.fit_button.click()
        if playing and (not chosen or chosen in (fit, fill) or chosen in self.arrow_group.actions()
                        or chosen in self.editor.menu.actions()):
            self._resume_playback()
        menu.deleteLater()

    def _event_context_menu(self, position):
        mark = self.event_list.indexAt(position).data(BOOKMARK_ROLE)
        if mark:
            self._edit_bookmark(mark)

    def _bookmark_frame(self):
        if self.pin_button.isEnabled():
            self._bookmark_at(self.video_transport.frame_us)

    def _bookmark_at(self, position_us):
        self.player.pause()
        self._reload_bookmarks(refresh=True)
        existing = next((m for m in self.bookmarks if m.position_us == position_us), None)
        self._edit_bookmark(existing, position_us)

    def _edit_bookmark(self, mark, position_us=None):
        if not self.bookmark_key:
            return
        self.player.pause()
        key = self.bookmark_key
        if mark:
            position_us = mark.position_us
        dialog = BookmarkDialog(self, self.current_path, position_us, mark)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            if source_key(self.current_path) != key:
                raise ValueError("The recording changed. Reopen it before adding bookmarks.")
            if dialog.remove:
                delete_bookmark(self.conn, key, mark)
            else:
                save_bookmark(self.conn, key, position_us, dialog.title.currentText(),
                              dialog.note.toPlainText(), dialog.in_events.isChecked(), previous=mark)
            self.statusBar().showMessage("Bookmark deleted" if dialog.remove else "Bookmark saved", 3500)
        except (sqlite3.Error, OSError, ValueError) as error:
            QMessageBox.warning(self, "Could not change bookmark", str(error))
        finally:
            dialog.deleteLater()
            self._reload_bookmarks(refresh=True)

    def _jump_detection(self, detection):
        if not self.current_path or self.stage.currentWidget() is self.photo_view:
            return
        # Qt includes the prior frame at an exact millisecond boundary.
        target = detection.start + int(self.player is self.video_transport)
        self.player.set_time(min(target, max(0, self.position.duration_ms - 1)))
        self.last_tick = None
        self._tick()
        self._reveal_controls()
        self.statusBar().showMessage(detection.summary, 6000)

    def _jump_bookmark(self, mark):
        if self.bookmark_key and mark in self.bookmarks:
            self.player.pause()
            # Seek inside the frame. At an exact millisecond boundary Qt can
            # return the previous frame whose end time equals the requested time.
            self.player.set_time(mark.position_us // 1000 + 1)
            self.last_tick = None
            self._tick()
            self.statusBar().showMessage(mark.summary, 5000)

    @staticmethod
    def _date_control():
        box = QDateEdit()
        box.setCalendarPopup(True)
        box.setDisplayFormat("yyyy-MM-dd")
        box.setMinimumDate(QDate(1752, 9, 14))
        box.setSpecialValueText("Any date")
        box.setDate(box.minimumDate())
        today = QDate.currentDate()
        box.calendarWidget().setCurrentPage(today.year(), today.month())
        return box

    def _refresh_catalog(self, force=False):
        self._check_preview()
        try:
            stamp = self.registry_path.stat().st_mtime_ns if self.registry_path.exists() else 0
            signature = (self.conn.execute("PRAGMA data_version").fetchone()[0], stamp)
            if not force and signature == self.last_catalog_signature:
                return
        except (sqlite3.Error, OSError) as error:
            self.intake_status.setText(f"Could not read the library: {error}")
            return
        if self.catalog_reader is not None:
            self.reload_pending = True
            return
        self.last_catalog_signature = signature
        self.catalog_reader = CatalogReader(self.db_path.resolve(), self.registry_path, self)
        self.catalog_reader.finished.connect(self._catalog_loaded)
        self.catalog_reader.start()

    def _catalog_loaded(self):
        if self.closing:
            return
        reader = self.catalog_reader
        self.catalog_reader = None
        reader.deleteLater()
        if reader.error:
            self.last_catalog_signature = None
            self.intake_status.setText(f"Could not read the library: {reader.error}")
            if self.refresh_map:
                self.refresh_map = False
                self.review_map.refresh.setEnabled(True)
                self.review_map.load_info.setText("Could not refresh the recording library.")
                self.review_map.load_info.setToolTip(reader.error)
        else:
            self.catalog_ready = True
            self._reload_bookmarks(refresh=True)
            self.records, folders, labels, warning = reader.snapshot
            self.catalog_paths = {record.path for record in self.records}
            self._sort_records()
            self._set_filter_choices(folders, labels)
            if self.pending_selection is not None:
                path = str(self.pending_selection)
                self.media_search.setText(path)
                self._filter_media()
                for i, record in enumerate(self.model.rows):
                    if self.model.record_at(i) and record.path == path:
                        self.media_list.selectRow(i)
                        self.media_list.scrollTo(self.model.index(i, 0))
                        break
                self.pending_selection = None
            else:
                self._filter_media()
            if warning:
                self.intake_status.setText(f"Could not read older intake entries: {warning}")
            self._set_import_controls(self.import_worker is None)
            if self.pending_map:
                self.pending_map = False
                self._show_review_map()
            if self.refresh_map and not self.reload_pending:
                self.refresh_map = False
                self.review_map.reload()
            if self.current_media_id is not None:
                updated = self.conn.execute("SELECT status, indexed_at FROM media WHERE id=?",
                                            (self.current_media_id,)).fetchone()
                if updated and tuple(updated) != (self.current_status, self.current_indexed_at):
                    self.refresh_open_after_job = True
            if self.refresh_open_after_job and self.catalog_reader is None and not self.reload_pending:
                self.refresh_open_after_job = False
                record = next((r for r in self.records if r.path == str(self.current_path)), None)
                if record and record.media_id is not None:
                    row = self.conn.execute("SELECT * FROM media WHERE id=?", (record.media_id,)).fetchone()
                    if row:
                        self.current_media_id = record.media_id
                        self.current_work_dir = Path(row["work_dir"])
                        self.current_status, self.current_error = row["status"], row["error"] or ""
                        self.current_indexed_at = row["indexed_at"]
                        self._reset_details()
                        if self.current_path.suffix.lower() in IMAGE_EXTENSIONS:
                            self._show_photo(self.current_path)
                        else:
                            self.bands.load(self.db_path, self.current_media_id)
                            self._read_intervals()
                            preferred = None
                            if self.pending_subtitles and self.pending_subtitles[0] == self.current_path:
                                preferred = self.pending_subtitles[1]
                            self._reset_captions(preferred)
                            self._load_detail_tab(self.details.currentIndex())
                        self._update_actions()
                self.pending_subtitles = None
        if self.reload_pending:
            self.reload_pending = False
            self._refresh_catalog(force=True)

    def _set_filter_choices(self, folders, labels):
        options = [("All cases and collections", ""), ("HRTO · label or path", "HRTO"),
                   ("LTB · label or path", "LTB"), ("Without a label", "unassigned")]
        for box, pairs in ((self.case_filter, options + [(tag, "label:" + tag) for tag in labels]),
                           (self.folder_filter, [("All folders", "")] + [(f, f) for f in folders])):
            current = box.currentData()
            box.blockSignals(True)
            box.clear()
            for name, value in pairs:
                box.addItem(name, value)
            box.setCurrentIndex(max(0, box.findData(current)))
            box.blockSignals(False)

    def _sort_changed(self, column, order):
        self.sort_column = column
        self.sort_descending = order == Qt.DescendingOrder
        with QSignalBlocker(self.sort_by):
            self.sort_by.setCurrentIndex(column)
        self.order_button.setText("↓" if self.sort_descending else "↑")
        self.order_button.setToolTip(("Descending" if self.sort_descending else "Ascending") + " · click to reverse")
        self._sort_records()
        self._filter_media()

    def _sort_records(self):
        self.records = sort_recordings(self.records, self.sort_column, self.sort_descending)

    def _filter_media(self, *_):
        selected = {row.path for row in self._selected()}
        words = self.media_search.text().casefold().split()
        case = self.case_filter.currentData() or ""
        folder = self.folder_filter.currentData() or ""
        start, end = (box.date().toString(Qt.ISODate) if box.date() != box.minimumDate() else ""
                      for box in (self.from_date, self.to_date))
        self.search_timer.stop()
        rows = self.records
        if self.status_filter.currentIndex():
            status = self.status_filter.currentText().casefold()
            rows = [row for row in rows if row.status.casefold() == status]
        if case in ("HRTO", "LTB"):
            rows = [row for row in rows if case in row.tribunals]
        elif case == "unassigned":
            rows = [row for row in rows if not row.labels]
        elif case.startswith("label:"):
            tag = case[6:].strip().casefold()
            rows = [row for row in rows if any(t.strip().casefold() == tag for t in row.labels)]
        if folder:
            rows = [row for row in rows if in_folder(row, folder)]
        if start or end:
            rows = [row for row in rows if row.day and row.day >= start and (not end or row.day <= end)]
        for word in words:
            rows = [row for row in rows if word in row.search]
        self.model.show_rows(rows, self.group_by.currentText())
        selection = self.media_list.selectionModel()
        if selected:
            ranges = QItemSelection()
            first = None
            for i in range(self.model.rowCount()):
                row = self.model.record_at(i)
                if row and row.path in selected:
                    if first is None:
                        first = i
                elif first is not None:
                    ranges.select(self.model.index(first, 0), self.model.index(i - 1, 0))
                    first = None
            if first is not None:
                ranges.select(self.model.index(first, 0), self.model.index(self.model.rowCount() - 1, 0))
            selection.select(ranges, selection.SelectionFlag.Select | selection.SelectionFlag.Rows)
        self.catalog_label.setText("End date precedes start date" if start and end and end < start
                                   else f"{len(rows):,} of {len(self.records):,} recordings")
        if not rows and self.catalog_ready and not (start and end and end < start):
            self.catalog_label.setText("No matching recordings" if self.records else "No recordings added")
        self._update_actions()

    def _clear_filters(self):
        for box in (self.case_filter, self.folder_filter, self.status_filter):
            with QSignalBlocker(box):
                box.setCurrentIndex(0)
        for box in (self.from_date, self.to_date):
            with QSignalBlocker(box):
                box.setDate(box.minimumDate())
        self.media_search.clear()
        self._filter_media()

    def _selected(self):
        return [row for index in self.media_list.selectionModel().selectedRows() if (row := self.model.record_at(index.row()))]

    def _copy_selection(self):
        paths = [Path(row.path) for row in self._selected()]
        if paths and all(path.is_file() for path in paths):
            copy_paths(paths)

    def _keyboard_file_menu(self):
        index = self.media_list.currentIndex()
        if not index.isValid():
            selected = self.media_list.selectionModel().selectedRows()
            if selected:
                index = selected[0]
        if index.isValid():
            self.media_list.scrollTo(index)
            self._record_context_menu(self.media_list.visualRect(index).center())

    def _record_context_menu(self, position):
        index = self.media_list.indexAt(position)
        row = self.model.record_at(index.row()) if index.isValid() else None
        if row is None:
            return
        if not self.media_list.selectionModel().isRowSelected(index.row()):
            self.media_list.selectRow(index.row())
        records = self._selected() or [row]
        self._show_file_menu(row, records, self.media_list.viewport().mapToGlobal(position))

    def _playback_context_menu(self, position):
        row = next((r for r in self.records if r.path == str(self.current_path)), None)
        if row is None and self.current_path:
            try:
                row = self._playback_record(self.current_path)
            except (OSError, sqlite3.Error) as error:
                self.statusBar().showMessage(str(error), 6000)
        if row:
            self._show_file_menu(row, [row], self.playback_label.mapToGlobal(position))

    def _show_review_map(self, row=None):
        if not self.catalog_ready:
            return
        first = self.review_map is None
        if first:
            self.review_map = ReviewMap(self)
        dialog = self.review_map
        if row is not None or first:
            case = self.case_filter.currentData() or ""
            scope = case[6:].strip().casefold() if case.startswith("label:") else ""
            if row is not None:
                dialog.focus_record(row, scope)
            elif scope and dialog.space.findData(scope) >= 0:
                dialog.space.setCurrentIndex(dialog.space.findData(scope))
                dialog._switch_space()
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _show_file_menu(self, row, records, position):
        path = Path(row.path)
        in_library = row.path in self.catalog_paths
        can_retry = row.kind in ("Audio", "Video") and self.speech_job is None
        menu = file_menu(self, [Path(r.path) for r in records], editor=self.editor,
                         details=lambda: self._record_details(row),
                         languages=(lambda: self._language_dialog(path)) if can_retry else None,
                         retry=(lambda: self._index_file(path, retry=True)) if can_retry else None,
                         activate=lambda: self._activate_video(row), video=row.kind == "Video",
                         label_actions=(lambda submenu: self._label_actions(submenu, records)) if in_library else None,
                         analyze=lambda: self._drop_options([Path(r.path) for r in records], timeline=True),
                         open_file=lambda: self._open_record(row))
        if not in_library:
            menu.addAction("Add to library", lambda: self._start_import([str(path)]))
        elif len(records) == 1:
            menu.addAction("Review in map…", lambda: self._show_review_map(row))
        menu.addAction("Upload selection to lab…").triggered.connect(lambda: upload_selection(self, records))
        if len(records) == 1 and row.kind in ("Audio", "Video"):
            files = menu.addMenu("Subtitle and transcript files")
            files.aboutToShow.connect(lambda: self._subtitle_menu(files, row=row))
        try:
            menu.exec(position)
        finally:
            menu.deleteLater()

    def _label_actions(self, menu, records):
        try:
            names = saved_labels(self.conn)
        except sqlite3.Error as error:
            menu.addAction("Labels unavailable").setEnabled(False)
            self.statusBar().showMessage(f"Could not read labels · {error}", 8000)
            return
        paths = tuple(row.path for row in records)
        new = menu.addAction("New tag / case / collection…")
        new.triggered.connect(lambda: self._choose_label(paths, names))
        if len(names) > 12:
            find = menu.addAction("Find existing…")
            find.triggered.connect(lambda: self._choose_label(paths, names, existing=True))
            menu.addSection("Most used")
        elif names:
            menu.addSeparator()
        for name in sorted(list(names.values())[:12], key=str.casefold):
            count = sum(any(t.strip().casefold() == name.strip().casefold() for t in r.labels)
                        for r in records)
            title = name.replace("&", "&&")
            if 0 < count < len(paths):
                title += f"  ({count} of {len(paths)})"
            action = menu.addAction(title)
            action.setData(name)
            if count == len(paths):
                action.setCheckable(True)
                action.setChecked(True)
                action.setEnabled(False)
            else:
                action.triggered.connect(lambda checked=False, tag=name: self._add_label(paths, tag))

    def _choose_label(self, paths, names, existing=False):
        dialog = QDialog(self)
        dialog.setWindowTitle("Find a tag, case or collection" if existing else "New tag, case or collection")
        form = QFormLayout(dialog)
        target = QLabel()
        target.setTextFormat(Qt.PlainText)
        target.setWordWrap(True)
        target.setText(Path(paths[0]).name if len(paths) == 1 else f"{len(paths):,} selected files")
        form.addRow("Add to", target)
        box = QComboBox()
        box.setMinimumWidth(330)
        box.setEditable(True)
        box.setInsertPolicy(QComboBox.NoInsert)
        box.addItems(sorted(names.values(), key=str.casefold))
        box.setCurrentIndex(-1)
        box.completer().setFilterMode(Qt.MatchContains)
        box.completer().setCaseSensitivity(Qt.CaseInsensitive)
        box.lineEdit().setPlaceholderText("Search by name or number" if existing else "Enter a name or case number")
        form.addRow("Name", box)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        save = buttons.button(QDialogButtonBox.Ok)

        def validate(text):
            key = text.strip().casefold()
            save.setEnabled(bool(key) and (not existing or key in names))
            save.setText("Add" if existing or key in names else "Create and add")

        box.currentTextChanged.connect(validate)
        validate("")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        box.setFocus()
        if dialog.exec() and save.isEnabled():
            self._add_label(paths, box.currentText())
        dialog.deleteLater()

    def _add_label(self, paths, name):
        try:
            with self.conn:
                tag, count = add_label(self.conn, paths, name)
        except (ValueError, sqlite3.Error) as error:
            QMessageBox.warning(self, "Could not add label", str(error))
            return
        self._refresh_catalog(force=True)
        message = (f"Added “{tag}” to {count:,} file{'s' if count != 1 else ''}" if count
                   else f"Selection already has “{tag}”")
        self.statusBar().showMessage(message, 6000)

    def _activate_video(self, record):
        path = Path(record.path)
        if self.current_path != path or self.editor.source != path:
            with QSignalBlocker(self.use_preview):
                self.use_preview.setChecked(False)
            self._open_record(record)
        return self.editor.source == path

    def _record_details(self, record):
        lines = [record.path, f"{record.kind} · {record.file_format}", f"Analysis   {record.status}",
                 f"Library date   {record.day or 'Unknown'} ({record.basis})"]
        if record.size_bytes is not None:
            lines.append(f"Library size   {record.size_bytes:,} bytes")
        if record.media_id is not None:
            catalog = self.conn.execute("SELECT sha256,work_dir FROM media WHERE id=?", (record.media_id,)).fetchone()
            if catalog:
                lines.extend([f"Indexed SHA-256   {catalog['sha256']}", f"Analysis folder   {catalog['work_dir']}"])
        show_inspection(self, "media", record.path, "\n".join(lines))

    def _update_actions(self, *_):
        self._update_queue()
        self.add_current.setEnabled(self.current_path is not None and str(self.current_path) not in self.catalog_paths
                                    and self.import_worker is None)
        audio = self.current_path is not None and self.stage.currentWidget() is not self.photo_view
        self.mute_button.setEnabled(audio)
        self.volume.setEnabled(audio)
        self.map_action.setEnabled(self.catalog_ready)
        self.map_button.setEnabled(self.catalog_ready)
        selection = self.media_list.selectionModel().selection()
        single = len(selection) == 1 and selection[0].height() == 1
        row = self.model.record_at(selection[0].top()) if single else None
        single = row is not None
        self.selected_recording_path = Path(row.path) if single else None
        self.retry_transcript.setEnabled(self.speech_job is None)
        self.retry_transcript.setText("Transcribing…" if self.transcribing_path and self.transcribing_path == self.current_path
                                     else "Retry transcription now")
        self.index_action.setEnabled(self.speech_job is None)
        self.index_selected.setEnabled(single and self.speech_job is None and self.selected_recording_path.suffix.lower() in MEDIA_EXTENSIONS)
        self.language_action.setEnabled(self.index_selected.isEnabled())
        self.language_button.setEnabled(self.speech_job is None and bool(self.speaker_key))
        self.analyze_button.setEnabled(self.current_path is not None and self.speech_job is None)
        self.full_button.setEnabled(self.current_path is not None)
        self.external_vlc_button.setEnabled(self.current_path is not None)
        self.load_preview_button.setEnabled(self._preview_ready())
        self.organize_button.setEnabled(bool(selection))
        self.lab_action.setEnabled(bool(selection))
        self.play_selected.setEnabled(single)
        self.play_button.setEnabled(single or self.current_path is not None)
        self._update_play_caption()
        self.stop_button.setEnabled(self.current_path is not None)
        selected_photo = single and self.selected_recording_path.suffix.lower() in IMAGE_EXTENSIONS
        self.play_selected.setText("View selected image" if selected_photo else "Play selected recording")
        if self.stage.currentWidget() is self.photo_view:
            self.play_button.setEnabled(single and self.selected_recording_path != self.current_path)
            self.stop_button.setEnabled(False)
        self.open_source_button.setEnabled(self.current_path is not None)
        self.open_analysis_button.setEnabled(self.current_work_dir is not None)

    def _organize(self):
        selected = self._selected()
        if not selected:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Organize {len(selected)} recording(s)")
        layout = QFormLayout(dialog)
        action = QComboBox()
        action.addItems(["Add label", "Remove label"])
        label = QComboBox()
        label.setEditable(True)
        label.addItems(sorted({"HRTO", "LTB", *(tag for row in self.records for tag in row.labels)}, key=str.casefold))
        label.setCurrentIndex(-1)
        label.lineEdit().setPlaceholderText("e.g. HRTO 2026-12345 or an investigation name")
        label.setMinimumWidth(300)
        layout.addRow(action, label)
        dates = QComboBox()
        dates.addItems(["Keep existing dates", "Set recording date", "Restore inferred date"])
        day = QDateEdit(QDate.currentDate())
        day.setDisplayFormat("yyyy-MM-dd")
        day.setCalendarPopup(True)
        if len(selected) == 1 and selected[0].day:
            day.setDate(QDate.fromString(selected[0].day, Qt.ISODate))
        day.setEnabled(False)
        dates.currentIndexChanged.connect(lambda index: day.setEnabled(index == 1))
        layout.addRow(dates, day)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if not dialog.exec():
            return
        tag = label.currentText().strip()
        try:
            with self.conn:
                if tag and action.currentIndex() == 0:
                    add_label(self.conn, (row.path for row in selected), tag)
                for row in selected:
                    if tag and action.currentIndex() == 1:
                        self.conn.execute("DELETE FROM review_labels WHERE path=? AND label=?", (row.path, tag))
                    if dates.currentIndex() == 1:
                        self.conn.execute("INSERT OR REPLACE INTO review_dates VALUES (?, ?)",
                                          (row.path, day.date().toString(Qt.ISODate)))
                    elif dates.currentIndex() == 2:
                        self.conn.execute("DELETE FROM review_dates WHERE path=?", (row.path,))
        except sqlite3.Error as error:
            QMessageBox.warning(self, "Could not save changes", str(error))
            return
        self._refresh_catalog(force=True)

    def _drop_highlight(self, enabled):
        if bool(self.drop_hint.property("hover")) != enabled:
            self.drop_hint.setProperty("hover", enabled)
            self.drop_hint.style().unpolish(self.drop_hint)
            self.drop_hint.style().polish(self.drop_hint)
            self.drop_hint.update()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind == QEvent.MouseButtonDblClick and watched in (self.video_frame, self.photo_view):
            if event.button() == Qt.LeftButton:
                self._toggle_fullscreen()
                return True
        if kind == QEvent.MouseMove and self.fullscreen_state is not None:
            self._reveal_controls()
        if (kind == QEvent.KeyPress and isinstance(watched, QWidget) and watched.window() is self
                and event.modifiers() == Qt.NoModifier and not isinstance(watched, (QLineEdit, QComboBox, QDateEdit))):
            if (event.key() in (Qt.Key_Left, Qt.Key_Right) and self.player is self.video_transport
                    and self.stage.currentWidget() is self.video_frame and not self.seeking
                    and (watched in (self.video_frame, self.stage, self.bands, self.play_selected)
                         or self.control_panel.isAncestorOf(watched) and watched not in (self.rate, self.volume))):
                self._reveal_controls()
                self.video_transport.step(1 if event.key() == Qt.Key_Right else -1, self.arrow_seconds)
                return True
            if event.key() == Qt.Key_C and self.captions.isEnabled():
                self._reveal_controls()
                self.captions.button.click()
                return True
            if event.key() == Qt.Key_Space and (self.fullscreen_state is not None or watched in (self.video_frame, self.stage)):
                self._reveal_controls()
                self._toggle_play()
                return True
        if kind not in (QEvent.DragEnter, QEvent.DragMove, QEvent.DragLeave, QEvent.Drop):
            return super().eventFilter(watched, event)
        if not isinstance(watched, QWidget) or watched.window() is not self:
            return super().eventFilter(watched, event)
        if kind == QEvent.DragLeave:
            self._drop_highlight(False)
            return False
        if not event.mimeData().hasUrls():
            return False
        urls = event.mimeData().urls()
        if (not event.possibleActions() & Qt.CopyAction or not urls
                or any(not url.isLocalFile() or url.host() not in ("", "localhost") for url in urls)):
            event.ignore()
            return True
        event.setDropAction(Qt.CopyAction)
        event.accept()
        point = self.stage.mapFromGlobal(watched.mapToGlobal(event.position().toPoint()))
        play = self.stage.rect().contains(point) and all(
            Path(url.toLocalFile()).suffix.lower() in LIBRARY_EXTENSIONS for url in urls)
        self._drop_highlight(kind != QEvent.Drop and not play)
        if kind == QEvent.Drop:
            paths = list(dict.fromkeys(Path(url.toLocalFile()) for url in urls))
            # Return control to the file manager before opening our choice dialog.
            if any(p.suffix.lower() == ".zip" for p in paths):
                QTimer.singleShot(0, self, lambda: self._cloud_import(paths=paths))
            else:
                handler = self.open_media if play and not any(p.is_dir() for p in paths) else self._drop_options
                QTimer.singleShot(0, self, lambda: handler(paths))
        return True

    def _cloud_import(self, *, paths=None):
        dialog = CloudImportDialog(self, self.db_path, can_analyze=self.speech_job is None)
        if paths:
            takeout = any(p.name.lower().startswith("takeout-") for p in paths)
            dialog.provider.setCurrentText("Google Photos" if takeout else "Other")
            dialog.scan(paths)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            result = dialog.result_data
            self._refresh_catalog(force=True)
            action = "Import stopped" if result.stopped else "Cloud import"
            self.intake_status.setText(f"{action} · Added {result.added:,} · Already listed "
                                       f"{len(result.paths) - result.added:,} · Errors {len(result.errors):,}")
            if dialog.analyze and not result.stopped:
                self._drop_options(result.paths, timeline=True)
        finally:
            dialog.shutdown()
            dialog.deleteLater()

    def _drop_options(self, paths, *, timeline=False):
        if self.speech_job is not None:
            self.statusBar().showMessage("An analysis job is running. Drop again after it finishes.", 8000)
            return
        folders = [p for p in paths if p.is_dir()]
        files = [p for p in paths if p.is_file() and p.suffix.lower() in LIBRARY_EXTENSIONS]
        if not folders and not files:
            QMessageBox.information(self, "No supported media", "Drop a local image, audio file, video or folder.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Analyze timeline" if timeline else "Add or analyze media")
        layout = QVBoxLayout(dialog)
        summary = QLabel(f"{len(files)} file(s) · {len(folders)} folder(s)")
        if len(paths) == 1:
            summary.setTextFormat(Qt.PlainText)
            summary.setText(paths[0].name or str(paths[0]))
        summary.setWordWrap(True)
        layout.addWidget(summary)
        if timeline:
            layout.addWidget(QLabel("Choose what to detect. Select a coloured mark to seek to that time."))
        else:
            layout.addWidget(QLabel("Catalog supported files" + (" in these folders and subfolders." if folders else ".")))
        if len(files) + len(folders) < len(paths):
            layout.addWidget(QLabel(f"Unavailable or unsupported items skipped: {len(paths) - len(files) - len(folders)}"))
        speech = QCheckBox("Transcribe speech in audio and video")
        objects = QCheckBox("Detect people and other objects in photos and video frames")
        context = QCheckBox("Analyze video scene changes and camera-compensated motion")
        sounds = QCheckBox("Mark loud sounds and possible crying in audio and video")
        sounds.setToolTip("Checks the first audio track locally. Listen to verify each suggestion.")
        speech.setEnabled(bool(folders) or any(p.suffix.lower() in MEDIA_EXTENSIONS for p in files))
        objects.setEnabled(bool(folders) or any(p.suffix.lower() in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS for p in files))
        context.setEnabled(bool(folders) or any(p.suffix.lower() in VIDEO_EXTENSIONS for p in files))
        sounds.setEnabled(speech.isEnabled())
        for option in (objects, context, sounds):
            option.setChecked(timeline and option.isEnabled())
        layout.addWidget(speech)
        languages = LanguageOptions(dialog)
        languages.hide()
        layout.addWidget(languages)
        language_note = QLabel()
        language_note.setWordWrap(True)
        layout.addWidget(language_note)
        layout.addWidget(objects)
        layout.addWidget(context)
        layout.addWidget(sounds)
        layout.addWidget(QLabel("Selected analysis runs locally. Object detection and motion analysis run on CPU."))
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        accept = buttons.button(QDialogButtonBox.Ok)
        single_speech = len(files) == 1 and not folders
        def caption():
            detections = any(box.isChecked() for box in (objects, context, sounds))
            prompt = single_speech and speech.isChecked() and not detections
            languages.setVisible(speech.isChecked() and not prompt)
            if prompt:
                accept.setText("Choose language…")
                accept.setEnabled(True)
                language_note.setText("Whisper will check the spoken language before you start.")
                language_note.show()
                return
            accept.setText("Analyze" if timeline else "Add and analyze" if speech.isChecked() or detections else "Add to library")
            code = languages.source.currentData()
            error = languages.validate(None if code == "auto" else code, False) if speech.isChecked() else ""
            accept.setEnabled(not error and (not timeline or speech.isChecked() or detections))
            language_note.setVisible(speech.isChecked())
            language_note.setText(error or ("Auto-detect checks each new recording separately." if code == "auto"
                                             else "This choice re-transcribes each selected recording and keeps previous versions."))
        languages.source.currentIndexChanged.connect(caption)
        languages.target.currentIndexChanged.connect(caption)
        speech.toggled.connect(caption)
        objects.toggled.connect(caption)
        context.toggled.connect(caption)
        sounds.toggled.connect(caption)
        caption()
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.Accepted:
            analyses = [name for name, enabled in (
                ("speech", speech.isChecked()), ("objects", objects.isChecked()), ("context", context.isChecked()),
                ("sounds", sounds.isChecked()),
            ) if enabled]
            if single_speech and analyses == ["speech"]:
                self._language_dialog(files[0])
                return
            arguments = ["--dropped-files"]
            if speech.isChecked():
                arguments.extend(languages.arguments())
            for analysis in analyses:
                arguments.extend(("--analysis", analysis))
            self._start_index_job(arguments, "Analyzing timeline" if timeline else "Processing dropped media", files + folders)

    def _choose_index_file(self):
        extensions = " ".join("*" + ext for ext in sorted(MEDIA_EXTENSIONS))
        name, _ = QFileDialog.getOpenFileName(self, "Index speech for one recording on CPU",
            str(self.selected_recording_path.parent if self.selected_recording_path else Path.home()),
            f"Recordings ({extensions});;All files (*)")
        if name:
            self._index_file(Path(name))

    def _saved_speech(self, path):
        record = next((r for r in self.records if r.path == str(path)), None)
        if record is None or record.media_id is None:
            return None
        row = self.conn.execute("""
            SELECT work_dir FROM media WHERE id=? AND EXISTS(
                SELECT 1 FROM transcript WHERE media_id=media.id)
        """, (record.media_id,)).fetchone()
        return Path(row["work_dir"]) if row else None

    def _language_dialog(self, path, *, retry=False):
        if self.speech_job is not None or not path or not ready(self):
            return
        saved = self._saved_speech(path)
        metadata = language_metadata(saved)
        code = "mixed" if metadata.get("requested_language") == "mixed" else metadata.get("language")
        dialog = LanguageDialog(self, path, self.derived_dir, existing=bool(saved), saved=code)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            options = dialog.arguments()
            if retry and not saved:
                options.append("--retry-transcript")
            target = dialog.options.target.currentData() or "original"
            self.pending_subtitles = (path, target)
            self._start_index_job(["--file", str(path), *options], f"Processing speech · {path.name}", speech_path=path)
        finally:
            dialog.deleteLater()

    def _index_file(self, path, *, retry_empty=False, retry=False, interactive=True):
        if self.speech_job is not None or path is None:
            return
        if interactive and (retry or retry_empty or not self._saved_speech(path)):
            self._language_dialog(path, retry=retry or retry_empty)
            return
        arguments = ["--file", str(path), "--language", "auto"]
        if retry:
            arguments.append("--retry-transcript")
        elif retry_empty:
            arguments.append("--retry-empty-transcript")
        self._start_index_job(arguments, f"Transcribing on CPU · {path.name}", speech_path=path)

    def _start_index_job(self, arguments, message, paths=None, *, speech_path=None):
        if not ready(self):
            self.pending_subtitles = None
            return
        command = index_command()
        try:
            self.speech_log = tempfile.TemporaryFile()
            with tempfile.TemporaryFile() as inputs:
                if paths is not None:
                    inputs.write(json.dumps([str(p) for p in paths]).encode())
                    inputs.seek(0)
                self.speech_job = subprocess.Popen(
                    [*command, "--derived", str(self.derived_dir), *arguments],
                    stdin=inputs, stdout=self.speech_log, stderr=subprocess.STDOUT, start_new_session=True,
                )
        except OSError as error:
            self.pending_subtitles = None
            if self.speech_log:
                self.speech_log.close()
            QMessageBox.warning(self, "Could not start indexing", str(error))
            return
        self.transcribing_path = speech_path
        self.intake_status.setText(message)
        self.speech_timer.start()
        self._update_actions()

    def _check_index_job(self):
        result = self.speech_job.poll()
        if result is None:
            if not hasattr(os, "pread"):
                return
            fd = self.speech_log.fileno()
            size = os.fstat(fd).st_size
            for line in reversed(os.pread(fd, 4096, max(0, size - 4096)).decode(errors="replace").splitlines()):
                if "INFO Translating " in line:
                    self.intake_status.setText(line.partition("INFO ")[2][:110])
                    break
                if re.match(r"^\[\d+/\d+\]", line):
                    self.intake_status.setText(line[:110])
                    break
            return
        self.speech_timer.stop()
        self.speech_log.seek(max(0, self.speech_log.seek(0, os.SEEK_END) - 3000))
        output = self.speech_log.read().decode(errors="replace").strip()
        self.speech_log.close()
        finished_path = self.transcribing_path
        self.speech_job = None
        self.transcribing_path = None
        if result:
            self.pending_subtitles = None
        self._update_actions()
        self.refresh_open_after_job = True
        self._refresh_catalog(force=True)
        if result == 75 and index_control.paused():
            self.intake_status.setText("Indexing paused · resume from the indexing menu to start a task.")
        elif result:
            self.intake_status.setText("Indexing finished with errors")
            QMessageBox.warning(self, "Media indexing", output or f"Exit code {result}")
        elif finished_path is not None:
            self.intake_status.setText(f"Transcription finished · {finished_path.name}")
        else:
            self.intake_status.setText(output.splitlines()[-1] if output else "Indexing finished")

    def _add_files(self) -> None:
        self._pick_media(folder=False)

    def _add_folder(self) -> None:
        self._pick_media(folder=True)

    def _pick_media(self, *, folder, playback=False):
        dialog = ImportDialog(self, folder=folder)
        if playback:
            dialog.setWindowTitle("Open media")
            if self.current_path and self.current_path.parent.is_dir():
                dialog.setDirectory(str(self.current_path.parent))
        try:
            if dialog.exec() == QDialog.Accepted:
                paths = dialog.selectedFiles()
                if paths and playback:
                    self.open_media(paths)
                elif paths:
                    self._start_import(paths)
        finally:
            dialog.deleteLater()

    def _set_import_controls(self, enabled: bool) -> None:
        self.add_files_button.setEnabled(enabled)
        self.add_folder_button.setEnabled(enabled)
        self.add_current.setEnabled(enabled and self.current_path is not None and str(self.current_path) not in self.catalog_paths)
        self.cloud_action.setEnabled(enabled)
        self.cloud_button.setEnabled(enabled)

    def _start_import(self, selections):
        if self.import_worker is not None or not ready(self):
            return
        self._set_import_controls(False)
        self.intake_status.setText("Reading filenames and dates…")
        self.import_worker = ImportWorker(selections, self.db_path, {row.path for row in self.records})
        self.import_worker.progress.connect(lambda count, name: self.intake_status.setText(f"{count:,} files scanned · {name}"))
        self.import_worker.completed.connect(self._import_completed)
        self.import_worker.failed.connect(lambda error: self.intake_status.setText(f"Import failed: {error}"))
        self.import_worker.finished.connect(self._import_finished)
        self.import_worker.start()

    def _import_finished(self):
        self.import_worker.deleteLater()
        self.import_worker = None
        self._set_import_controls(True)

    def _import_completed(self, result):
        added, seen, errors = result
        self._refresh_catalog(force=True)
        self.intake_status.setText(f"Added {added:,} · Already listed {seen - added:,} · Errors {len(errors):,}")
        if errors:
            QMessageBox.warning(self, "Files skipped", "\n".join(errors[:10]))

    def _play_selected(self):
        rows = self._selected()
        if len(rows) == 1:
            self._open_record(rows[0])

    def open_media(self, items):
        """Open a temporary queue immediately, without waiting for a library scan."""
        paths, skipped = [], []
        for item in items:
            try:
                text = str(item)
                if text.lower().startswith("file:"):
                    url = QUrl(text)
                    if not url.isValid() or not url.isLocalFile() or url.host() not in ("", "localhost"):
                        raise ValueError("Only local media files can be opened.")
                    url.setHost("")
                    text = url.toLocalFile()
                path = Path(text).expanduser().resolve(strict=True)
                if not path.is_file() or path.suffix.lower() not in LIBRARY_EXTENSIONS:
                    raise ValueError("Choose an audio file, video or image.")
                paths.append(path)
            except (OSError, ValueError, RuntimeError) as error:
                skipped.append(f"{Path(str(item)).name} · {error}")
        if paths:
            self.play_queue = paths
            self.queue_box.clear()
            for i, path in enumerate(paths):
                self.queue_box.addItem(f"{i+1} / {len(paths)}   {path.name}")
                self.queue_box.setItemData(i, str(path), Qt.ToolTipRole)
            self._play_item(0)
        if skipped:
            self.statusBar().showMessage(f"Could not open {len(skipped)} file(s) · {skipped[0]}", 12000)
        return bool(paths)

    def _playback_record(self, path):
        # Look up just the requested file, even while the complete catalog loads.
        stat = path.stat()
        info = self.conn.execute("""SELECT id, size_bytes, mtime_ns, duration FROM media
                                    WHERE source_path=?""", (str(path),)).fetchone()
        if info is None and sql_table_exists(self.conn, "media_aliases"):
            info = self.conn.execute("""
                SELECT m.id, m.size_bytes, r.mtime_ns, m.duration FROM media_aliases a
                JOIN media m ON m.id=a.media_id AND m.sha256=a.sha256
                JOIN review_sources r ON r.path=a.source_path WHERE a.source_path=?
            """, (str(path),)).fetchone()
        matched = info and (info[1], info[2]) == (stat.st_size, stat.st_mtime_ns)
        ext = path.suffix.lower()
        kind = "Video" if ext in VIDEO_EXTENSIONS else "Image" if ext in IMAGE_EXTENSIONS else "Audio"
        return Recording(str(path), path.name, str(path.parent), "", "", (), set(),
                         "Indexed" if matched else "Playback only", info[0] if matched else None,
                         str(path).casefold(), info[3] if matched else 0, "", kind, ext[1:].upper(),
                         stat.st_size, stat.st_mtime_ns)

    def _play_item(self, index):
        if not 0 <= index < len(self.play_queue):
            return
        path = self.play_queue[index]
        try:
            row = self._playback_record(path)
        except (OSError, sqlite3.Error) as error:
            self.statusBar().showMessage(f"Cannot open {path.name} · {error}", 8000)
            self._update_queue()
            return
        self.pending_selection = None
        self.media_list.clearSelection()
        self.queue_index = index
        # A direct file open always starts on the requested original.
        with QSignalBlocker(self.use_preview):
            self.use_preview.setChecked(False)
        self._open_record(row)
        self._reveal_controls()

    def _update_queue(self):
        active = (len(self.play_queue) > 1 and 0 <= self.queue_index < len(self.play_queue)
                  and self.play_queue[self.queue_index] == self.current_path)
        self.queue_bar.setVisible(active)
        self.previous_button.setEnabled(active and self.queue_index > 0)
        self.next_button.setEnabled(active and self.queue_index + 1 < len(self.play_queue))
        if active:
            self.queue_box.setCurrentIndex(self.queue_index)
            self.queue_box.setToolTip(str(self.current_path))

    def _open_record(self, record):
        if record is None:
            return
        if record.media_id is not None:
            self._open_media_id(record.media_id, preserve_ms=None, source_path=Path(record.path))
            return
        path = Path(record.path)
        if not path.is_file():
            QMessageBox.warning(self, "Source unavailable", str(path))
            return
        self.current_media_id = self.current_work_dir = None
        self.current_status = self.current_error = ""
        self.current_path = self.opened_playback_path = path
        self.review_intervals = []
        self.statusBar().clearMessage()
        self._reset_details()
        if path.suffix.lower() in IMAGE_EXTENSIONS:
            self._show_photo(path)
            return
        self._show_missing_transcript()
        self._start_media(path, path.suffix.lower() not in VIDEO_EXTENSIONS)
        self._load_detail_tab(self.details.currentIndex())
        self.setWindowTitle(f"OphanimAV · {path.name}")
        self.playback_label.setText(path.name)
        self._update_actions()

    def _open_media_id(self, media_id: int, preserve_ms: int | None, source_path=None) -> None:
        self.conn.commit()
        row = self.conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
        if not row:
            return
        source_path = source_path or Path(row["source_path"])
        work_dir = Path(row["work_dir"])
        if not source_path.is_file():
            QMessageBox.critical(self, "Missing file", f"Source file no longer exists:\n{source_path}")
            return

        if str(source_path) != row["source_path"]:
            alias = self.conn.execute("""
                SELECT r.mtime_ns FROM media_aliases a LEFT JOIN review_sources r ON r.path=a.source_path
                WHERE a.source_path=? AND a.media_id=? AND a.sha256=?
            """, (str(source_path), media_id, row["sha256"])).fetchone()
            stat = source_path.stat()
            if (alias is None or stat.st_size != row["size_bytes"]
                    or (alias[0] is not None and alias[0] != stat.st_mtime_ns)):
                QMessageBox.warning(self, "Recording has changed", "Choose File → Index selected recording to verify this copy.")
                return

        changed = self.current_media_id != media_id or self.current_path != source_path
        previous_key = self.speaker_key
        self.current_media_id = media_id
        self.current_path = source_path
        self.current_work_dir = work_dir
        self.current_status = str(row["status"])
        self.current_indexed_at = row["indexed_at"]
        self.current_error = str(row["error"] or "")

        if source_path.suffix.lower() in IMAGE_EXTENSIONS:
            self._reset_details()
            self._show_photo(source_path)
            return

        annotated = work_dir / "annotated-preview.mp4"
        playback_path = annotated if self.use_preview.isChecked() and annotated.is_file() else source_path
        self.opened_playback_path = playback_path
        self._start_media(playback_path, row["media_type"] == "audio" and playback_path == source_path)
        if preserve_ms is not None:
            QTimer.singleShot(500, lambda: self.player.set_time(max(0, preserve_ms))
                              if self.opened_playback_path == playback_path else None)
        self.play_button.setText("Pause")

        source_kind = "Annotated preview" if playback_path == annotated else "Original"
        self.playback_label.setText(f"{source_path.name} · {source_kind}")
        self.statusBar().clearMessage()
        self._update_actions()

        if changed or self.speaker_key != previous_key:
            self._reset_details()
            self._load_detail_tab(self.details.currentIndex())
        self._read_intervals()
        self.setWindowTitle(f"OphanimAV · {source_path.name}")

    def _read_intervals(self):
        review_path = self.current_work_dir / "review-intervals.json"
        try:
            self.review_intervals = (
                json.loads(review_path.read_text(encoding="utf-8"))
                if review_path.is_file() else []
            )
        except Exception:
            self.review_intervals = []

    def _show_photo(self, path):
        self.timer.stop()
        self.player.stop()
        self.video_transport.detach()
        self.editor.set_source(None)
        self._set_review_source()
        self.review_intervals = []
        self.stage.setCurrentWidget(self.photo_view)
        self.captions.reset(None, None)
        preview = self.current_work_dir / "detected-image.jpg" if self.current_work_dir else None
        show_boxes = preview and preview.is_file() and self.use_preview.isChecked()
        self.opened_playback_path = preview if show_boxes else path
        try:
            self.photo_view.load(self.opened_playback_path)
        except (OSError, ValueError) as error:
            self.photo_view.picture = QPixmap()
            self.photo_view.update()
            QMessageBox.warning(self, "Could not display image", str(error))
        self.playback_label.setText(f"{path.name} · " + ("Detected objects" if show_boxes else "Original image"))
        self.playback_label.setVisible(self.fullscreen_state is None)
        self.time_label.setText("Still image")
        self.position.setValue(0)
        for control in (self.position, self.rate, self.auto_skip):
            control.setEnabled(False)
        self.use_preview.setEnabled(bool(preview and preview.is_file()))
        self.details.setCurrentIndex(1)
        self._load_detail_tab(1)
        self.setWindowTitle(f"OphanimAV · {path.name}")
        self._update_actions()

    def _set_stage(self, audio_only):
        for control in (self.position, self.rate, self.auto_skip, self.use_preview):
            control.setEnabled(True)
        self.playback_label.setVisible(self.fullscreen_state is None)
        self.open_button.hide()
        self.stage.setCurrentIndex(0 if audio_only else 1)
        if audio_only:
            icon = QIcon.fromTheme("audio-headphones", self.style().standardIcon(QStyle.SP_MediaVolume))
            self.stage_icon.setPixmap(icon.pixmap(64, 64))
            self.stage_caption.setText("Audio recording")
        self.last_tick = None
        self.timer.start()

    def _reload_current_at_same_time(self) -> None:
        if self.current_media_id is None:
            return
        self._open_media_id(self.current_media_id, preserve_ms=max(0, self.player.get_time()), source_path=self.current_path)

    def _reset_details(self):
        self.loaded_tabs.clear()
        self.transcript_revision = 0
        self.transcript_segments = []
        self.speaker_labels = {}
        self.json_words = {}
        self.has_sql_words = False
        self.word_starts = []
        self.word_records = []
        self.active_word_index = None
        self.transcript_page = 0
        self.empty_transcript.hide()
        self.transcript_view.show()
        self.transcript_view.clear()
        self.transcript_nav.hide()
        self.detection_summary.hide()
        self.events.set_events([])
        self.subtitle_files = None
        self.output_list.clear()
        self.event_summary_label.clear()

    def _reload_events(self):
        self.loaded_tabs.discard(1)
        if self.details.currentIndex() == 1:
            self._load_detail_tab(1)

    def _load_detail_tab(self, tab):
        if (tab in self.loaded_tabs and tab != 2) or not self.current_path or (tab == 0 and self.current_media_id is None):
            return
        if tab == 0:
            self._load_transcript(self.current_media_id, self.current_work_dir)
        elif tab == 2:
            self._load_outputs()
        else:
            kind = self.event_filter.currentText()
            query = self.event_search.text().strip().lower()
            clauses, parameters = ["media_id=?"], [self.current_media_id]
            if kind == "person":
                clauses.append("(kind='person' OR (kind='object' AND lower(trim(label))='person'))")
            elif kind != "all":
                clauses.append("kind=?")
                parameters.append(kind)
            if query:
                clauses.append("instr(lower(kind || ' ' || label || ' ' || coalesce(metadata_json, '')), ?)>0")
                parameters.append(query)
            where = " AND ".join(clauses)
            total = self.conn.execute(f"SELECT COUNT(*) FROM events WHERE {where}", parameters).fetchone()[0]
            rows = self.conn.execute(f"""
                SELECT start, end, kind, label, confidence, metadata_json FROM events
                WHERE {where} ORDER BY start, kind, label LIMIT ?
            """, [*parameters, MAX_EVENTS_PER_VIEW]).fetchall()
            if kind in ("all", "bookmark"):
                pins = [b.as_event() for b in self.bookmarks if b.in_events and
                        query in f"bookmark {b.title} {b.note}".lower()]
                total += len(pins)
                rows.extend(pins)
                rows.sort(key=lambda row: row["start"])
            self.event_summary_label.setText(f"{len(rows):,} of {total:,}" if total > len(rows) else f"{total:,} events")
            self.events.set_events(rows, self.current_error)
            summary = self.current_work_dir and self.current_work_dir / "object-index.json"
            if summary and summary.is_file():
                try:
                    info = json.loads(summary.read_text())
                    text = f"{info['detections']:,} detections · {info['frames_examined']:,} frames examined"
                    if self.current_path.suffix.lower() in VIDEO_EXTENSIONS:
                        text += f" · every {info['sample_stride']} frame(s)"
                    self.detection_summary.setText(text)
                    self.detection_summary.show()
                except (OSError, ValueError, KeyError, TypeError):
                    pass
        self.loaded_tabs.add(tab)

    def _show_missing_transcript(self, detail=""):
        self.empty_message.setText("No transcript is available for this recording." + detail)
        self.retry_transcript.setVisible(self.current_path is not None and self.current_path.suffix.lower() in MEDIA_EXTENSIONS)
        self.transcript_view.hide()
        self.empty_transcript.show()

    def _load_transcript(self, media_id, work_dir):
        self.transcript_segments = self.conn.execute("""
            SELECT start, end, text, speaker, sentiment_label, sentiment_score
            FROM transcript WHERE media_id=? ORDER BY start, id
        """, (media_id,)).fetchall()
        self.has_sql_words = sql_table_exists(self.conn, "transcript_words") and bool(
            self.conn.execute("SELECT 1 FROM transcript_words WHERE media_id=? LIMIT 1", (media_id,)).fetchone()
        )
        if not self.has_sql_words:
            transcript_json = work_dir / "transcript.json"
            if transcript_json.is_file():
                try:
                    legacy = json.loads(transcript_json.read_text(encoding="utf-8"))
                    for segment in legacy:
                        words = [word for word in segment.get("words", [])
                                 if word.get("start") is not None and word.get("end") is not None]
                        self.json_words.setdefault(float(segment["start"]), []).extend(words)
                    self.word_records = sorted((w for group in self.json_words.values() for w in group),
                                               key=lambda word: float(word["start"]))
                    self.word_starts = [float(word["start"]) for word in self.word_records]
                except (OSError, TypeError, ValueError, KeyError, AttributeError):
                    self.json_words.clear()
        if not self.transcript_segments:
            detail = ""
            if self.current_error:
                detail = f"\nIndexer error: {self.current_error}"
            elif self.current_status == "processing":
                detail = "\nThe previous analysis was incomplete."
            elif (work_dir / "transcription-metadata.json").is_file():
                detail = "\nThe previous transcription returned no speech segments."
            self._show_missing_transcript(detail)
            return
        try:
            review = (load_review(self.conn, self.speaker_key) if self.speaker_key else None) or SpeakerReview("", [])
            self.transcript_revision = review.revision
            self.transcript_segments = review.transcript_rows(self.transcript_segments)
            self.speaker_labels = review.transcript_speakers(self.transcript_segments)
        except (ValueError, TypeError, KeyError, sqlite3.Error) as error:
            self.statusBar().showMessage(f"Could not load speaker review · {error}", 8000)
        self._render_page(0)

    def _render_page(self, page):
        count = (len(self.transcript_segments) + SEGMENTS_PER_PAGE - 1) // SEGMENTS_PER_PAGE
        if not 0 <= page < count:
            return
        self.transcript_page = page
        start = page * SEGMENTS_PER_PAGE
        segments = self.transcript_segments[start:start + SEGMENTS_PER_PAGE]
        self.transcript_nav.setVisible(count > 1)
        self.prev_page.setEnabled(page > 0)
        self.next_page.setEnabled(page + 1 < count)
        self.page_label.setText(f"Page {page + 1} of {count}")
        words_by_segment = self.json_words if self.word_seek.isChecked() else {}
        if self.has_sql_words and self.word_seek.isChecked():
            words_by_segment = {}
            for word in self.conn.execute("""
                SELECT segment_start, start, end, word, probability FROM transcript_words
                WHERE media_id=? AND segment_start BETWEEN ? AND ? ORDER BY start, id
            """, (self.current_media_id, segments[0]["start"], segments[-1]["start"])):
                words_by_segment.setdefault(word["segment_start"], []).append(word)

        style = Template("""
        <style>
          body { font-family: sans-serif; font-size: 10.5pt; }
          .segment { margin-bottom: 10px; line-height: 1.55; }
          .time { font-family: monospace; font-weight: bold; }
          .meta { color: $muted; font-size: 9pt; }
          a.word { color: $text; text-decoration: none; padding: 1px 2px; }
          a.word:hover { background: $hover; text-decoration: underline; }
          a.time { color: $link; text-decoration: none; }
        </style>
        """).substitute(self.theme)
        blocks = [style]
        for i, segment in enumerate(segments, start):
            start = float(segment["start"])
            corrected = "edited" in segment.keys() and segment["edited"]
            segment_words = [] if corrected else words_by_segment.get(start, [])
            meta_parts = []
            if corrected:
                meta_parts.append("Edited")
            speaker = self.speaker_labels.get((round(start * 1000), round(segment["end"] * 1000)))
            if speaker:
                meta_parts.append(" / ".join(
                    f'<span style="color: {voice_colour(n, self.theme)}">{html.escape(label)}</span>'
                    for n, label in speaker))
            elif segment["speaker"]:
                meta_parts.append(html.escape(f"{segment['speaker']} · suggested"))
            if segment["sentiment_label"]:
                score = float(segment["sentiment_score"] or 0.0)
                meta_parts.append(f"{html.escape(str(segment['sentiment_label']))} {score:.2f}")
            meta = " | ".join(meta_parts)
            blocks.append('<div class="segment">')
            blocks.append(
                f'<a class="time" href="seek:{start:.3f}">[{format_time(start, True)}]</a> '
            )
            blocks.append(f'<span class="meta">{meta}</span> ')
            blocks.append(f'<a class="time" href="edit:{i}">Edit words</a><br>')
            if segment_words:
                for word in segment_words:
                    token = str(word["word"]).strip()
                    if not token:
                        continue
                    probability = word["probability"] if "probability" in word.keys() else None
                    title = (
                        f"{format_time(float(word['start']), True)} to "
                        f"{format_time(float(word['end']), True)}"
                    )
                    if probability is not None:
                        title += f"; confidence {float(probability):.3f}"
                    blocks.append(
                        f' <a class="word" href="seek:{float(word["start"]):.3f}" '
                        f'title="{html.escape(title)}">{html.escape(token)}</a>'
                    )
            else:
                blocks.append(html.escape(str(segment["text"])))
            blocks.append("</div>")
        self.transcript_view.setHtml("".join(blocks))

    def _find_transcript(self):
        query = self.transcript_search.text().strip()
        if not query or self.transcript_view.find(query):
            return
        # Continue through other pages, then wrap to the top of the current one.
        original = self.transcript_page
        pages = (len(self.transcript_segments) + SEGMENTS_PER_PAGE - 1) // SEGMENTS_PER_PAGE
        needle = query.casefold()
        for step in range(1, pages):
            page = (original + step) % pages
            start = page * SEGMENTS_PER_PAGE
            if any(needle in row["text"].casefold() for row in self.transcript_segments[start:start + SEGMENTS_PER_PAGE]):
                self._render_page(page)
                if self.transcript_view.find(query):
                    return
        if original != self.transcript_page:
            self._render_page(original)
        cursor = self.transcript_view.textCursor()
        cursor.movePosition(cursor.MoveOperation.Start)
        self.transcript_view.setTextCursor(cursor)
        self.transcript_view.find(query)

    def _seek_from_anchor(self, url: QUrl) -> None:
        text = url.toString()
        if text.startswith("edit:") and text[5:].isdigit():
            self._edit_transcript(int(text[5:]))
            return
        if not text.startswith("seek:"):
            return
        try:
            start = float(text.split(":", 1)[1])
        except ValueError:
            return
        self.player.set_time(int(start * 1000.0))
        if not self.player.is_playing():
            self._resume_playback()
            self.play_button.setText("Pause")

    def _seek_from_item(self, item: QModelIndex) -> None:
        if self.stage.currentWidget() is self.photo_view:
            return
        mark = item.data(BOOKMARK_ROLE)
        if mark:
            self._jump_bookmark(mark)
            return
        value = item.data(START_ROLE)
        if value is None:
            return
        self.player.set_time(int(float(value) * 1000.0))
        if not self.player.is_playing():
            self._resume_playback()
            self.play_button.setText("Pause")

    def _toggle_play(self) -> None:
        if (self.fullscreen_state is None and self.selected_recording_path is not None
                and self.selected_recording_path != self.current_path):
            self._play_selected()
            return
        if self.current_path is None or self.stage.currentWidget() is self.photo_view:
            return
        if self.player.is_playing():
            self.player.pause()
            self.play_button.setText("Play")
        else:
            self._resume_playback()

    def _stop_playback(self):
        self.player.stop()
        self.timer.start()

    def _resume_playback(self) -> None:
        if self.player.get_state() in (vlc.State.Ended, vlc.State.Error):
            self.player.stop()
        self.player.play()
        self.timer.start()

    def _update_play_caption(self) -> None:
        controls_current = self.selected_recording_path is None or self.selected_recording_path == self.current_path
        self.play_button.setText("Pause" if controls_current and self.player.is_playing() else "Play")

    def _slider_pressed(self) -> None:
        self.seeking = True

    def _slider_released(self) -> None:
        length = max(0, self.player.get_length())
        if length:
            self.player.set_time(round(length * self.position.value() / self.position.maximum()))
        self.seeking = False
        self._tick()

    def _set_rate(self) -> None:
        self.player.set_rate(float(self.rate.currentData() or 1.0))

    def _volume_changed(self, value):
        if value:
            self.mute_button.setChecked(False)
        self._apply_volume()

    def _apply_volume(self):
        level = self.volume.value()
        muted = self.mute_button.isChecked() or level == 0
        icon = QStyle.SP_MediaVolumeMuted if muted else QStyle.SP_MediaVolume
        self.mute_button.setIcon(self.style().standardIcon(icon))
        self.volume.setToolTip(f"Volume · {level}%")
        if self.player is self.video_transport:
            self.video_transport.audio.setVolume(level / 100)
            self.video_transport.audio.setMuted(muted)
        elif self.current_path is not None and self.stage.currentWidget() is not self.photo_view:
            self.audio_player.audio_set_volume(level)
            self.audio_player.audio_set_mute(muted)

    def _tick(self) -> None:
        if self.current_path is None:
            return
        state = self.player.get_state()
        if state == vlc.State.Ended and self.next_button.isEnabled():
            self.timer.stop()
            self._play_item(self.queue_index + 1)
            return
        if (self.player is self.audio_player and state == vlc.State.Playing
                and (self.last_tick is None or self.last_tick[0] != state)):
            # The sound server can restore its own stream volume as libVLC opens the output.
            self._apply_volume()
        if state == vlc.State.Error:
            self.playback_label.setText(f"Could not play {self.current_path.name}")
        current_ms = max(0, self.player.get_time())
        length_ms = max(0, self.player.get_length())
        self.position.set_duration(length_ms)
        tick = (state, current_ms, length_ms)
        if tick == self.last_tick:
            return
        self.last_tick = tick
        self._update_play_caption()
        if state in (vlc.State.Paused, vlc.State.Stopped, vlc.State.Ended, vlc.State.Error):
            self.timer.stop()
            self._reveal_controls()
        if self.player is self.audio_player:
            self._show_captions()
        current = current_ms / 1000.0
        length = length_ms / 1000.0
        precise = self.player is self.video_transport and state == vlc.State.Paused
        self.time_label.setText(f"{format_time(current, precise)} / {format_time(length)}")
        if length_ms and not self.seeking:
            self.position.setValue(round(current_ms * self.position.maximum() / length_ms))
        if self.auto_skip.isChecked() and self.player.is_playing() and self.review_intervals:
            self._auto_skip(current)
        if self.has_sql_words:
            word = self.conn.execute("""
                SELECT start, end, word FROM transcript_words
                WHERE media_id=? AND start<=? ORDER BY start DESC, id DESC LIMIT 1
            """, (self.current_media_id, current)).fetchone()
        elif self.word_starts:
            index = bisect_right(self.word_starts, current) - 1
            word = self.word_records[index] if index >= 0 else None
        else:
            word = None
        if word is not None and self.active_word_index != word["start"]:
            self.active_word_index = word["start"]
            self.statusBar().showMessage(
                f"Word: {str(word['word']).strip()}  "
                f"{format_time(float(word['start']), True)} to {format_time(float(word['end']), True)}"
            )

    def _auto_skip(self, current: float) -> None:
        next_bookmark = None
        for mark in self.bookmarks:
            position = mark.position_us / 1_000_000
            if position - 5 <= current <= position + 8:
                return
            if position - 5 > current:
                next_bookmark = position - 5
                break
        for interval in self.review_intervals:
            if float(interval["start"]) <= current <= float(interval["end"]):
                return
            if float(interval["start"]) > current:
                target = float(interval["start"])
                if next_bookmark is not None:
                    target = min(target, next_bookmark)
                self.player.set_time(round(target * 1000.0))
                return

    def _preview_ready(self):
        if not self.current_work_dir or not self.current_path or self.current_path.suffix.lower() not in VIDEO_EXTENSIONS:
            return False
        preview = self.current_work_dir / "annotated-preview.mp4"
        return preview != self.opened_playback_path and preview.is_file()

    def _check_preview(self):
        ready = self._preview_ready()
        if ready != self.load_preview_button.isEnabled():
            self.load_preview_button.setEnabled(ready)
            self.loaded_tabs.discard(2)
            if self.details.currentIndex() == 2:
                self._load_detail_tab(2)
        if ready and self.use_preview.isChecked() and self.auto_load_preview.isChecked():
            self._load_finished_preview()

    def _load_finished_preview(self):
        if self._preview_ready():
            with QSignalBlocker(self.use_preview):
                self.use_preview.setChecked(True)
            self._reload_current_at_same_time()

    def _refresh_files(self):
        if self.details.currentIndex() == 2:
            self._load_outputs()

    def _recording_files(self, row=None):
        path = Path(row.path) if row else self.current_path
        if not path or path.suffix.lower() not in MEDIA_EXTENSIONS:
            return None
        try:
            if path == self.current_path:
                return SubtitleFiles(self.conn, self.derived_dir, path, self.current_media_id, self.current_work_dir,
                                     external=map(Path, self.captions.external), expected_key=self.speaker_key)
            work = self.conn.execute("SELECT work_dir FROM media WHERE id=?", (row.media_id,)).fetchone()
            return SubtitleFiles(self.conn, self.derived_dir, path, row.media_id, Path(work[0]) if work else None)
        except (OSError, sqlite3.Error, ValueError) as error:
            self.statusBar().showMessage(f"Could not list subtitle files · {error}", 10000)
            return None

    def _export_output(self, files, output, parent):
        target = files.export(parent, output)
        if target:
            self._refresh_files()

    def _file_actions(self, menu, files, output, parent):
        export = None
        if files and files.key and output.suggested_name:
            def export():
                self._export_output(files, output, parent)
        output_actions(menu, parent, output, export)

    def _subtitle_menu(self, menu, *, row=None, parent=None):
        for child in menu.findChildren(QMenu, options=Qt.FindDirectChildrenOnly):
            child.deleteLater()
        menu.clear()
        parent = parent or self
        files = self._recording_files(row)
        if files:
            for output in files.items:
                submenu = menu.addMenu(output.title.replace("&", "&&"))
                submenu.menuAction().setToolTip(str(output.path))
                self._file_actions(submenu, files, output, parent)
            if files.key and self.opened_playback_path == files.source == self.current_path and self.player is self.video_transport:
                for i, _ in enumerate(self.video_transport.media.subtitleTracks()):
                    embedded = menu.addMenu(f"Embedded subtitles · track {i + 1}")
                    embedded.addAction("Export SRT…", lambda checked=False, idx=i: self._export_stream(files, parent, idx, False))
                    if (files.review and files.review.turns) or files.suggestions:
                        embedded.addAction("Export speaker-labelled SRT…",
                                           lambda checked=False, idx=i: self._export_stream(files, parent, idx, True))
            for error in files.errors:
                menu.addAction(error).setEnabled(False)
        if menu.isEmpty():
            menu.addAction("No subtitle or transcript files yet").setEnabled(False)

    def _export_stream(self, files, parent, index, speakers):
        if files.export_embedded(parent, index, speakers):
            self._refresh_files()

    def _caption_context_menu(self, position, parent=None):
        menu = QMenu(parent or self)
        self._subtitle_menu(menu, parent=parent)
        menu.exec(position)
        menu.deleteLater()

    def _transcript_menu(self, position):
        menu = self.transcript_view.createStandardContextMenu(position)
        menu.addSeparator()
        if self.speaker_key and self.transcript_segments:
            line = self.transcript_view.cursorForPosition(position).blockNumber()
            index = self.transcript_page * SEGMENTS_PER_PAGE + line
            if index < len(self.transcript_segments):
                menu.addAction("Edit words…", lambda: self._edit_transcript(index))
            menu.addAction("Undo review edit    Ctrl+Z", lambda: self._edit_transcript(redo=False))
            menu.addAction("Redo review edit    Ctrl+Y", lambda: self._edit_transcript(redo=True))
            menu.addSeparator()
        files = menu.addMenu("Subtitle and transcript files")
        files.aboutToShow.connect(lambda: self._subtitle_menu(files))
        menu.exec(self.transcript_view.viewport().mapToGlobal(position))
        menu.deleteLater()

    def _load_outputs(self):
        selected = self.output_path.text()
        self.output_list.clear()
        self._output_selected(None)
        files = self.subtitle_files = self._recording_files()
        outputs = list(files.items) if files else []
        if files and files.errors:
            self.statusBar().showMessage(" · ".join(files.errors), 10000)
        if self.current_work_dir:
            outputs.extend(Output(label, self.current_work_dir / name) for label, name in OUTPUT_FILES)
        self.output_list.setUpdatesEnabled(False)
        current = 0
        for i, output in enumerate(outputs):
            ready = output.path.is_file()
            state = "" if ready else "Pending   ·   "
            label = output.title
            if output.path.name not in label:
                label += "   ·   " + output.path.name
            item = QListWidgetItem(state + label)
            item.setData(OUTPUT_ROLE, output)
            item.setToolTip(str(output.path))
            if not ready:
                item.setForeground(QColor(self.theme["disabled"]))
            if str(output.path) == selected:
                current = i
            self.output_list.addItem(item)
        self.output_list.setUpdatesEnabled(True)
        if outputs:
            self.output_list.setCurrentRow(current)

    def _output_selected(self, item):
        output = item.data(OUTPUT_ROLE) if item else None
        ready = bool(output and output.path.is_file())
        self.output_path.setText(str(output.path) if output else "")
        self.output_path.setToolTip(self.output_path.text())
        self.copy_output_button.setEnabled(ready)
        self.reveal_button.setEnabled(ready)
        self.export_button.setEnabled(bool(ready and output.suggested_name and self.subtitle_files and self.subtitle_files.key))

    def _export_selected(self):
        item = self.output_list.currentItem()
        if item and self.export_button.isEnabled():
            self._export_output(self.subtitle_files, item.data(OUTPUT_ROLE), self)

    def _output_menu(self, position):
        item = self.output_list.itemAt(position)
        if not item:
            return
        self.output_list.setCurrentItem(item)
        output = item.data(OUTPUT_ROLE)
        if not output.path.is_file():
            self.statusBar().showMessage("File is not available yet.", 5000)
            return
        menu = QMenu(self)
        self._file_actions(menu, self.subtitle_files, output, self)
        menu.exec(self.output_list.viewport().mapToGlobal(position))
        menu.deleteLater()

    def _open_output_item(self, item):
        path = item.data(OUTPUT_ROLE).path
        if path.is_file():
            open_local(self, path)

    def _reveal_output(self):
        item = self.output_list.currentItem()
        if item:
            open_local(self, item.data(OUTPUT_ROLE).path, reveal=True)

    def _copy_output_path(self):
        item = self.output_list.currentItem()
        if item:
            path = item.data(OUTPUT_ROLE).path
            QApplication.clipboard().setText(str(path))
            self.statusBar().showMessage(f"Copied path · {path}", 5000)

    def _open_external_vlc(self) -> None:
        if self.current_path is None:
            return
        executable = which("vlc") or which("cvlc")
        if not executable:
            QMessageBox.critical(self, "VLC unavailable", "Could not find vlc or cvlc in PATH.")
            return
        playback_path = self.opened_playback_path or self.current_path
        command = [executable]
        if self.captions.button.isChecked():
            _, tracks = self.captions.choices.get(self.captions.current, ("", []))
            subtitle = tracks[-1].path if tracks else None
            if self.captions.current == "original" and self.current_work_dir:
                subtitle = self.current_work_dir / "transcript.srt"
            elif self.captions.current == "corrected":
                files = self._recording_files()
                if files:
                    subtitle = next((f.path for f in files.items
                                     if f.title in ("Speaker-labelled SRT", "Corrected SRT")), None)
            if subtitle and subtitle.is_file():
                command.append(f"--sub-file={subtitle}")
        command.append(str(playback_path))
        try:
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as error:
            QMessageBox.critical(self, "Could not open VLC", str(error))

    def _open_source_directory(self) -> None:
        if self.current_path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.current_path.parent)))

    def _open_analysis_directory(self) -> None:
        if self.current_work_dir:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.current_work_dir)))

    def closeEvent(self, event) -> None:
        self.closing = True
        if self.review_map:
            self.review_map.shutdown()
            self.review_map.close()
        self.event_search_timer.stop()
        self.controls_timer.stop()
        self.settings.setValue("reviewSplitter", self.suite_layout[1] if self.suite_layout else
                               self.fullscreen_state[2] if self.fullscreen_state else self.review_splitter.saveState())
        self.speech_timer.stop()
        QApplication.instance().removeEventFilter(self)
        if self.import_worker is not None and self.import_worker.isRunning():
            self.import_worker.requestInterruption()
            self.import_worker.wait()
        if self.catalog_reader is not None:
            self.catalog_reader.finished.disconnect(self._catalog_loaded)
            self.catalog_reader.wait()
        self.search_timer.stop()
        self.timer.stop()
        self.refresh_timer.stop()
        self.bands.shutdown()
        self.editor.shutdown()
        self.video_transport.shutdown()
        self.audio_player.stop()
        self.audio_player.release()
        self.vlc_instance.release()
        self.conn.close()
        self.index_pill.timer.stop()
        self.index_presence.close()
        super().closeEvent(event)


def main() -> int:
    parser = argparse.ArgumentParser(description="OphanimAV review player")
    parser.add_argument("media", nargs="*", metavar="FILE", help="Play local audio, video or images in order")
    opening = parser.add_mutually_exclusive_group()
    opening.add_argument("--open", "--open-file", dest="open_files", nargs="+", metavar="FILE",
                         help="Open one or more files without adding them to the library")
    opening.add_argument("--review-map", action="store_true", help="Explore the library and review local suggestions")
    opening.add_argument("--select-file", type=Path, help="Select this recording in the library")
    opening.add_argument("--retry-transcript", type=Path, help="Re-run local transcription for this recording")
    opening.add_argument("--analyze-file", type=Path, help="Open the local studio analysis choices for this file")
    add_inspection_arguments(parser)
    headless_options = {"--inspect-" + kind for kind in INSPECTIONS} | {"-h", "--help"}
    if any(arg.partition("=")[0] in headless_options for arg in sys.argv[1:]):
        return run_requested_inspection(parser.parse_args()) or 0
    app = QApplication(sys.argv)
    app.setDesktopFileName("ophanim-av-player")
    args = parser.parse_args(app.arguments()[1:])
    if args.media and (args.open_files or args.analyze_file or args.retry_transcript or args.select_file or args.review_map):
        parser.error("Use file paths by themselves or choose a single opening mode.")
    media = args.open_files or args.media
    derived = Path(os.environ.get("OPHANIM_AV_DERIVED", "./derived")).expanduser().resolve()
    if args.analyze_file:
        path = args.analyze_file.expanduser().resolve()
        if not path.is_file() or path.suffix.lower() not in LIBRARY_EXTENSIONS:
            parser.error("--analyze-file requires a supported local image, audio file or video")
    if args.retry_transcript:
        retry_path = args.retry_transcript.expanduser().resolve()
        if not retry_path.is_file() or retry_path.suffix.lower() not in MEDIA_EXTENSIONS:
            parser.error("--retry-transcript requires a local audio or video file")
    selected = args.select_file or args.retry_transcript
    window = OphanimAVPlayer(derived / "catalog.sqlite3", selected.expanduser().resolve() if selected else None)
    window.pending_map = args.review_map
    window.player_view.setChecked(bool(media))
    window.show()
    if media:
        QTimer.singleShot(0, window, lambda: window.open_media(media))
    if args.retry_transcript:
        QTimer.singleShot(0, lambda: window._index_file(retry_path, retry=True, interactive=False))
    if args.analyze_file:
        QTimer.singleShot(0, lambda: window._drop_options([path]))
    interrupted = False
    def mark_interrupted(signum, frame):
        nonlocal interrupted
        interrupted = True

    def check_interrupt():
        if interrupted:
            timer.stop()
            for dialog in app.topLevelWidgets():
                if isinstance(dialog, QDialog):
                    dialog.reject()
            window.close()

    previous = signal.signal(signal.SIGINT, mark_interrupted)
    timer = QTimer(app, interval=150)
    timer.timeout.connect(check_interrupt)
    timer.start()
    try:
        return app.exec()
    finally:
        # Terminal repeats can still arrive during libVLC and Qt finalization.
        signal.signal(signal.SIGINT, signal.SIG_IGN if interrupted else previous)


if __name__ == "__main__":
    raise SystemExit(main())

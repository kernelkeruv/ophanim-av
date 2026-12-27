"""Pick a sync folder, downloaded export or configured storage remote for local review."""
from __future__ import annotations

import shutil
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QLocale, QModelIndex, Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QProgressBar, QPushButton, QStackedWidget, QTableView, QVBoxLayout, QWidget,
)

from catalog_schema import LIBRARY_EXTENSIONS
from cloud_media import ImportCancelled, import_media, local_media
from cloud_remote import remote_media, remote_names


PROVIDERS = {
    "Google Drive": ("Choose files from Drive for desktop, a downloaded ZIP or an existing rclone remote.",
                     "Open Google Drive", "https://drive.google.com/"),
    "Google Photos": ("Download selected photos and videos or choose one or more ZIPs from Google Takeout. "
                      "You can also choose an unpacked export folder.",
                      "Open Google Photos", "https://photos.google.com/"),
    "iCloud Drive": ("Choose downloaded files from iCloud Drive, an exported folder or an existing rclone remote.",
                     "Open iCloud Drive", "https://www.icloud.com/iclouddrive/"),
    "iCloud Photos": ("In Photos, export unmodified originals or download them from iCloud. "
                      "Choose the exported folder, ZIP or files. Include both the photo and MOV for a Live Photo.",
                      "Open iCloud Photos", "https://www.icloud.com/photos/"),
    "Other": ("Choose a synced folder, downloaded media, ZIP export or configured storage remote.", "", ""),
}


def default_folder(provider):
    home = Path.home()
    locations = {
        "Google Drive": ["Google Drive", "My Drive", "Library/CloudStorage/GoogleDrive-*"],
        "iCloud Drive": ["iCloudDrive", "iCloud Drive", "Library/Mobile Documents/com~apple~CloudDocs"],
        "iCloud Photos": ["Pictures/iCloud Photos/Photos", "Pictures/iCloud Photos"],
    }
    for pattern in [*locations.get(provider, ()), "Downloads"]:
        for folder in home.glob(pattern):
            if folder.is_dir():
                return str(folder)
    return str(home)


def size_text(size):
    return QLocale().formattedDataSize(min(size, 2**63 - 1), 1)


class Selection(QAbstractTableModel):
    """Filtering changes visibility only. Keep the same choices across searches."""

    def __init__(self, items, parent):
        super().__init__(parent)
        self.items = items
        self.shown = range(len(items))
        self.checked = set(self.shown)
        self.size = sum(item.size for item in items)

    def filter(self, text):
        self.beginResetModel()
        term = text.strip().casefold()
        self.shown = [i for i, item in enumerate(self.items) if term in item.relative.casefold()]
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.shown)

    def columnCount(self, parent=QModelIndex()):
        return 2

    def headerData(self, section, orientation, role):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return ("File", "Size")[section]

    def data(self, index, role):
        if not index.isValid():
            return None
        row = self.shown[index.row()]
        item = self.items[row]
        if role == Qt.CheckStateRole and index.column() == 0:
            return Qt.Checked if row in self.checked else Qt.Unchecked
        if role == Qt.DisplayRole:
            return size_text(item.size) if index.column() else item.relative
        if role == Qt.ToolTipRole:
            return item.relative

    def flags(self, index):
        flags = super().flags(index)
        return flags if index.column() else flags | Qt.ItemIsUserCheckable

    def setData(self, index, value, role):
        if role != Qt.CheckStateRole or index.column() or not index.isValid():
            return False
        row = self.shown[index.row()]
        checked = Qt.CheckState(value) == Qt.Checked
        if checked == (row in self.checked):
            return True
        if not checked:
            self.checked.remove(row)
            self.size -= self.items[row].size
        else:
            self.checked.add(row)
            self.size += self.items[row].size
        self.dataChanged.emit(index, index)
        return True

    def choose(self, shown):
        self.checked = set(self.shown) if shown else set()
        self.size = sum(self.items[i].size for i in self.checked)
        self.dataChanged.emit(self.index(0, 0), self.index(self.rowCount() - 1, 0))

    def selected(self):
        return [item for i, item in enumerate(self.items) if i in self.checked]


class Task(QThread):
    progress = Signal(int, str)

    def __init__(self, parent, work):
        super().__init__(parent)
        self.work = work
        self.error = ""
        self.result = None
        self.last = 0

    def update(self, percent, text):
        now = time.monotonic()
        if now - self.last >= .1:
            self.progress.emit(percent, text)
            self.last = now

    def run(self):
        try:
            self.result = self.work(self.update)
        except ImportCancelled:
            pass
        except Exception as error:
            self.error = str(error)


class CloudImportDialog(QDialog):
    def __init__(self, parent, db_path, *, can_analyze=True):
        super().__init__(parent)
        self.setWindowTitle("Import cloud media")
        self.resize(660, 365)
        self.db_path = db_path
        self.can_analyze = can_analyze
        self.worker = self.result_data = None
        self.analyze = False
        self.stack = ExitStack()
        self.stop = threading.Event()
        layout = QVBoxLayout(self)
        layout.setSpacing(12)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages)
        self.status = QLabel()
        self._source_page()
        self._selection_page()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.hide()
        layout.addWidget(self.progress)
        buttons = QHBoxLayout()
        self.back = QPushButton("Change source")
        self.back.clicked.connect(self._reset)
        buttons.addWidget(self.back)
        buttons.addStretch()
        self.cancel = QPushButton("Cancel")
        self.cancel.clicked.connect(self.reject)
        buttons.addWidget(self.cancel)
        self.copy = QPushButton("Import")
        self.copy.clicked.connect(lambda: self._import(False))
        buttons.addWidget(self.copy)
        self.analyze_button = QPushButton("Import and analyze…")
        self.analyze_button.clicked.connect(lambda: self._import(True))
        self.analyze_button.setToolTip("Choose analysis stages after import." if can_analyze else
                                       "Finish the current analysis first. You can still import files.")
        buttons.addWidget(self.analyze_button)
        layout.addLayout(buttons)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self._reset()

    def _source_page(self):
        page = QWidget()
        self.pages.addWidget(page)
        form = QVBoxLayout(page)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(12)
        title = QLabel("Choose a media source")
        title.setObjectName("paneTitle")
        form.addWidget(title)
        self.provider = QComboBox()
        self.provider.addItems(list(PROVIDERS))
        form.addWidget(self.provider)
        self.tip = QLabel()
        self.tip.setWordWrap(True)
        form.addWidget(self.tip)
        row = QHBoxLayout()
        self.files = QPushButton("Files or ZIPs…")
        self.files.clicked.connect(self._files)
        row.addWidget(self.files)
        self.folder = QPushButton("Folder…")
        self.folder.clicked.connect(self._folder)
        row.addWidget(self.folder)
        row.addStretch()
        self.takeout = QPushButton("Google Takeout ↗")
        self.takeout.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://takeout.google.com/")))
        row.addWidget(self.takeout)
        self.web = QPushButton()
        self.web.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(PROVIDERS[self.provider.currentText()][2])))
        row.addWidget(self.web)
        form.addLayout(row)
        self.remotes = QPushButton("Browse a configured rclone remote…")
        self.remotes.clicked.connect(lambda: self._start("Looking for configured remotes…",
                                                          lambda update: remote_names(), self._names))
        form.addWidget(self.remotes, 0, Qt.AlignLeft)
        self.remote_box = QWidget()
        remote = QVBoxLayout(self.remote_box)
        remote.setContentsMargins(0, 0, 0, 0)
        remote.addWidget(QLabel("Enter a file or folder path. Leave blank to list the entire remote."))
        fields = QHBoxLayout()
        self.remote = QComboBox()
        self.path = QLineEdit()
        self.path.setPlaceholderText("Folder or file, e.g. Camera/2025")
        self.list_remote = QPushButton("List files")
        self.list_remote.clicked.connect(lambda: self.scan(remote=(self.remote.currentText(), self.path.text())))
        fields.addWidget(self.remote)
        fields.addWidget(self.path, 1)
        fields.addWidget(self.list_remote)
        remote.addLayout(fields)
        form.addWidget(self.remote_box)
        form.addStretch()
        note = QLabel("OphanimAV copies selected media into your local library for offline analysis. "
                      "Your originals stay in place. Make synced files available offline first.")
        note.setObjectName("summary")
        note.setWordWrap(True)
        form.addWidget(note)
        self.provider.currentTextChanged.connect(self._provider)
        self._provider(self.provider.currentText())

    def _provider(self, provider):
        self.status.clear()
        hint, title, url = PROVIDERS[provider]
        self.tip.setText(hint)
        self.web.setText(title + " ↗")
        self.web.setVisible(bool(url))
        self.takeout.setVisible(provider == "Google Photos")
        self.remote_box.hide()
        self.remotes.setVisible(provider not in ("Google Photos", "iCloud Photos"))
        self.path.clear()

    def _names(self, names):
        if not names:
            self.status.setText("No supported remotes found. Set up storage with rclone config first.")
            return
        self.remote.clear()
        self.remote.addItems(names)
        self.remotes.hide()
        self.remote_box.show()

    def _files(self):
        patterns = " ".join(f"*{ext} *{ext.upper()}" for ext in sorted(LIBRARY_EXTENSIONS))
        paths, _ = QFileDialog.getOpenFileNames(
            self, "Choose downloaded originals or exports", default_folder(self.provider.currentText()),
            f"Media and exports (*.zip *.ZIP {patterns});;All files (*)")
        if paths:
            self.scan([Path(path) for path in paths])

    def _folder(self):
        path = QFileDialog.getExistingDirectory(self, "Choose a synced or exported folder",
                                                default_folder(self.provider.currentText()))
        if path:
            self.scan([Path(path)])

    def _selection_page(self):
        page = QWidget()
        self.pages.addWidget(page)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        self.destination = QLabel()
        self.destination.setTextFormat(Qt.PlainText)
        self.destination.setWordWrap(True)
        layout.addWidget(self.destination)
        row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter by file or folder name")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda term: self.table.model().filter(term))
        row.addWidget(self.search)
        for label, shown in (("Select only shown", True), ("Clear all", False)):
            button = QPushButton(label)
            button.clicked.connect(lambda _, shown=shown: self.table.model().choose(shown))
            row.addWidget(button)
        layout.addLayout(row)
        self.table = QTableView()
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.verticalHeader().hide()
        self.table.setTextElideMode(Qt.ElideLeft)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        layout.addWidget(self.table)

    def _reset(self):
        self.stack.close()
        self.pages.setCurrentIndex(0)
        self.status.clear()
        self.back.hide()
        self.copy.hide()
        self.analyze_button.hide()

    def _start(self, text, work, done):
        self.stop.clear()
        self.pages.setEnabled(False)
        self.cancel.setText("Stop")
        self.back.hide()
        self.copy.hide()
        self.analyze_button.hide()
        self.progress.setRange(0, 0)
        self.progress.show()
        self.status.setText(text)
        self.done_callback = done
        self.worker = Task(self, work)
        self.worker.progress.connect(self._progress)
        self.worker.finished.connect(self._finished)
        self.worker.start()

    def _progress(self, percent, text):
        if self.stop.is_set():
            return
        if percent >= 0:
            self.progress.setRange(0, 100)
            self.progress.setValue(percent)
        self.status.setText(text)

    def _finished(self):
        worker, self.worker = self.worker, None
        if worker is None:
            return
        worker.deleteLater()
        self.pages.setEnabled(True)
        self.progress.hide()
        self.cancel.setText("Cancel")
        self.cancel.setEnabled(True)
        if self.pages.currentIndex():
            self._summary()
        if worker.error or not self.pages.currentIndex():
            self.status.setText(worker.error)
        if worker.result is not None:
            self.done_callback(worker.result)
        elif not self.pages.currentIndex():
            self.stack.close()

    def scan(self, paths=None, remote=None):
        def discover(update):
            errors = []
            cancelled = self.stop.is_set
            source = (remote_media(*remote, cancelled) if remote else
                      local_media(paths, self.db_path.parent, self.stack, cancelled, errors))
            items = []
            for item in source:
                items.append(item)
                if len(items) % 100 == 0:
                    update(-1, f"Found {len(items):,} media files…")
            return items, errors, shutil.disk_usage(self.db_path.parent).free

        self._start("Looking for photos, recordings and videos…", discover, self._preview)

    def _preview(self, result):
        items, errors, self.free = result
        if not items:
            self._reset()
            self.status.setText("No supported media found. Check the selection or download the originals.")
        else:
            self.search.clear()
            previous = self.table.model()
            if previous:
                previous.deleteLater()
            model = Selection(items, self)
            model.dataChanged.connect(self._summary)
            self.table.setModel(model)
            self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
            self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
            destination = self.db_path.parent / "cloud-media" / self.provider.currentText()
            self.destination.setText(f"Copy selected media to {destination}")
            self.pages.setCurrentIndex(1)
            self._summary()
        self._errors(errors)

    def _summary(self):
        model = self.table.model()
        selected = len(model.checked)
        enough = model.size <= self.free
        self.status.setText(f"{selected:,} of {len(model.items):,} selected   ·   {size_text(model.size)}   ·   "
                            f"{size_text(self.free)} free" + ("" if enough else "   ·   Select fewer files"))
        self.back.show()
        self.copy.show()
        self.copy.setEnabled(bool(selected) and enough)
        self.analyze_button.show()
        self.analyze_button.setEnabled(self.copy.isEnabled() and self.can_analyze)

    def _import(self, analyze):
        self.analyze = analyze
        items = self.table.model().selected()
        provider = self.provider.currentText()

        def transfer(update):
            def progress(number, copied, total):
                update(100 * copied // max(1, total), f"Copying file {number:,} of {len(items):,} · "
                       f"{size_text(copied)} of {size_text(total)}")

            return import_media(self.db_path, provider, items, self.stop.is_set, progress)

        self._start("Preparing local copies…", transfer, self._copied)

    def _errors(self, errors):
        if errors:
            box = QMessageBox(QMessageBox.Warning, "Cloud import", "", QMessageBox.Ok, self)
            box.setTextFormat(Qt.PlainText)
            box.setText(f"Skipped {len(errors):,} item(s).\n" + "\n".join(errors[:8]))
            box.exec()

    def _copied(self, result):
        self._errors(result.errors)
        if result.paths:
            self.result_data = result
            self.accept()

    def reject(self):
        if self.worker:
            self.stop.set()
            self.cancel.setEnabled(False)
            self.status.setText("Stopping after the current read…")
            return
        super().reject()

    def done(self, code):
        self.shutdown()
        super().done(code)

    def shutdown(self):
        # Application shutdown can leave exec() without a normal dialog close.
        if self.worker:
            self.stop.set()
            self.worker.wait()
            self.worker = None
        self.stack.close()

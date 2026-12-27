"""Cloud import fixtures never touch a real account or user library."""
import io
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMainWindow

from catalog_schema import init_db, init_review
from cloud_import import CloudImportDialog
from cloud_media import MediaItem, import_media, local_media
from player import OphanimAVPlayer


def media(name, data, size=None):
    return MediaItem(name, len(data) if size is None else size, None, lambda: io.BytesIO(data))


class Library(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.stack = stack
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.library = self.root / "library"
        self.db_path = self.library / "catalog.sqlite3"
        self.db = init_db(self.db_path)
        stack.callback(self.db.close)
        init_review(self.db)
        self.cancel = threading.Event()

    def scan(self, *paths):
        errors = []
        items = list(local_media(paths, self.library, self.stack, self.cancel.is_set, errors))
        self.assertEqual(errors, [])
        return items

    def copy(self, items, progress=lambda *_: None):
        return import_media(self.db_path, "Google Photos", items, self.cancel.is_set, progress)


class ImportTests(Library):
    def test_synced_folder_reimport_dates_and_conflicts(self):
        folder = self.root / "Album"
        folder.mkdir()
        original = folder / "IMG_1.MOV"
        original.write_bytes(b"video")
        original.with_suffix(".MOV.json").write_text('{"photoTakenTime":{"timestamp":"1523456789"}}')
        (folder / "Private.photoslibrary").mkdir()
        (folder / "Private.photoslibrary" / "internal.jpg").write_bytes(b"skip")
        (self.library / "preview.mp4").write_bytes(b"skip")
        first = self.copy(self.scan(self.root))
        self.assertEqual(first.added, 1, first.errors)
        target, = first.paths
        self.assertEqual(target.name, original.name)
        self.assertTrue(target.is_relative_to(self.library))
        self.assertFalse(target.samefile(original))
        self.assertEqual(int(target.stat().st_mtime), 1523456789)
        second = self.copy(self.scan(self.root))
        self.assertEqual(second.paths, [target])
        self.assertEqual(second.added, 0)
        original.write_bytes(b"other")
        changed = self.copy(self.scan(folder))
        self.assertEqual(changed.added, 1)
        self.assertEqual(changed.paths[0].read_bytes(), b"other")
        self.assertEqual(target.read_bytes(), b"video")
        self.assertEqual(changed.paths, self.copy(self.scan(folder)).paths)

    def test_missing_source_does_not_give_new_file_old_analysis(self):
        original, = self.copy([media("same.mov", b"old")]).paths
        original.unlink()
        with self.db:
            self.db.execute("""INSERT INTO media(source_path,sha256,size_bytes,mtime_ns,media_type,work_dir,indexed_at)
                               VALUES(?, 'old-hash', 3, 0, 'video', 'existing', 'test')""", (str(original),))
        replacement, = self.copy([media("same.mov", b"new")]).paths
        self.assertNotEqual(original, replacement)
        self.assertFalse(original.exists())
        self.assertEqual(replacement.read_bytes(), b"new")

    def test_incomplete_changed_and_cancelled_transfers(self):
        path = self.root / "sync.wav"
        path.write_bytes(b"first")
        stale, = self.scan(path)
        path.write_bytes(b"changed")
        result = self.copy([stale, media("truncated.wav", b"short", 10), media("wrong.jpg", b"extra", 4)])
        self.assertEqual(len(result.errors), 3)
        self.assertFalse(result.paths)

        def stop(number, completed, total):
            if number == 2 and completed > 5:
                self.cancel.set()

        result = self.copy([media("a.jpg", b"first"), media("b.mp4", b"x" * 2_000_000)], stop)
        self.assertTrue(result.stopped)
        self.assertEqual(result.added, 1)
        self.assertEqual([p for p in (self.library / "cloud-media").rglob("*") if p.is_file()], result.paths)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM review_sources").fetchone()[0], 1)

    def test_insufficient_space_or_failed_catalog_keeps_files_out(self):
        item = media("test.mov", b"test")
        with patch("cloud_media.shutil.disk_usage", return_value=SimpleNamespace(free=2)):
            with self.assertRaisesRegex(OSError, "space"):
                self.copy([item])
        self.db.execute("""CREATE TRIGGER reject_new BEFORE INSERT ON review_sources
                           BEGIN SELECT RAISE(ABORT, 'blocked'); END""")
        self.assertEqual(len(self.copy([item]).errors), 1)
        self.assertFalse(list(self.library.rglob("*.mov")))

    @unittest.skipIf(os.name == "nt", "Windows symlink privileges differ")
    def test_private_destination_cannot_be_redirected(self):
        (self.library / "cloud-media").symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(OSError, "link"):
            self.copy([media("test.jpg", b"photo")])
        self.assertFalse((self.root / "Google Photos").exists())


class DialogTests(Library):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        super().setUp()
        self.archive = self.root / "takeout-001.zip"
        with ZipFile(self.archive, "w") as writer:
            writer.writestr("Trip/one.HEIC", b"photo")
            writer.writestr("Trip/one.MOV", b"video")
            writer.writestr("Trip/two.jpg", b"second")
        self.dialog = CloudImportDialog(None, self.db_path)
        self.addCleanup(self.dialog.shutdown)
        self.addCleanup(self.dialog.close)
        self.dialog.show()

    def wait(self):
        deadline = time.monotonic() + 5
        while self.dialog.worker and time.monotonic() < deadline:
            QTest.qWait(10)
        self.assertIsNone(self.dialog.worker)

    def test_preview_filter_confirm_and_reopen_without_zip(self):
        dialog = self.dialog
        dialog.provider.setCurrentText("iCloud Photos")
        dialog.scan([self.archive])
        self.wait()
        self.assertFalse((self.library / "cloud-media").exists())
        self.assertEqual(dialog.pages.currentIndex(), 1, dialog.status.text())
        model = dialog.table.model()
        dialog.search.setText("ONE.")
        model.choose(True)
        self.assertEqual(model.rowCount(), 2)
        dialog.search.clear()
        model.setData(model.index(2, 0), Qt.Unchecked, Qt.CheckStateRole)
        self.assertEqual(model.size, 10)
        self.assertEqual(len(model.selected()), 2)
        dialog.analyze_button.click()
        self.wait()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertTrue(dialog.analyze)
        self.archive.unlink()
        self.assertEqual([p.read_bytes() for p in dialog.result_data.paths], [b"photo", b"video"])
        self.assertEqual(dialog.result_data.added, 2)

    def test_change_source_and_cancel_release_archive(self):
        self.dialog.scan([self.archive])
        self.wait()
        self.dialog.back.click()
        self.dialog.reject()
        self.archive.unlink()
        self.assertFalse((self.library / "cloud-media").exists())

    def test_shutdown_stops_active_worker(self):
        stopped = threading.Event()
        def wait_for_cancel(update):
            if self.dialog.stop.wait(3):
                stopped.set()

        self.dialog._start("Reading…", wait_for_cancel, lambda _: self.fail())
        self.dialog.shutdown()
        self.assertTrue(stopped.is_set())

    def test_player_passes_only_selected_local_copies_to_analysis(self):
        self.dialog.close()
        window = QMainWindow()
        self.addCleanup(window.close)
        window.db_path = self.db_path
        window.speech_job = None
        window.intake_status = self.dialog.status
        window._refresh_catalog = lambda force: None
        analyzed = []
        window._drop_options = lambda paths, timeline: analyzed.extend(paths) if timeline else None
        timer = QTimer()
        self.addCleanup(timer.stop)
        deadline = time.monotonic() + 5

        def confirm():
            dialog = self.app.activeModalWidget()
            if time.monotonic() > deadline:
                if dialog:
                    dialog.reject()
            elif isinstance(dialog, CloudImportDialog) and dialog.worker is None and dialog.pages.currentIndex():
                dialog.search.setText(".MOV")
                dialog.table.model().choose(True)
                dialog.analyze_button.click()

        timer.timeout.connect(confirm)
        timer.start(20)
        OphanimAVPlayer._cloud_import(window, paths=[self.archive])
        path, = analyzed
        self.assertTrue(path.is_relative_to(self.library / "cloud-media" / "Google Photos"))
        self.assertEqual(path.read_bytes(), b"video")
        self.assertEqual(self.db.execute("SELECT path FROM review_sources").fetchone()[0], str(path))

"""Exercise the editable paths using disposable local files and a private catalog."""
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import QItemSelectionModel, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileSystemModel, QListView

from player import ImportDialog, OphanimAVPlayer


class ImportPathTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        state = patch.dict(os.environ, OPHANIM_AV_STATE_DIR=str(self.root / "state"))
        state.start()
        self.addCleanup(state.stop)
        self.folder = self.root / "A folder"
        self.folder.mkdir()
        self.video = self.folder / "Clip 'one' #1.MP4"
        self.video.touch()
        self.photo = self.folder / "Photo.jpg"
        self.photo.touch()

    def dialog(self, folder=False):
        d = ImportDialog(None, folder=folder)
        self.addCleanup(d.deleteLater)
        self.addCleanup(d.close)
        d.setDirectory(str(self.root))
        d.show()
        QTest.qWait(50)
        self.assertTrue(d.address.hasFocus())
        self.assertEqual(d.path_edit.selectedText(), str(self.root))
        return d

    def paste(self, d, text):
        self.app.clipboard().setText(text)
        QTest.keyClick(d.address, Qt.Key_V, Qt.ControlModifier)
        self.assertEqual(d.path_edit.text(), text)

    def test_type_relative_directory_then_paste_file_url(self):
        d = self.dialog()
        QTest.keyClicks(d.address, self.folder.name)
        QTest.keyClick(d.address, Qt.Key_Return)
        self.assertTrue(d.isVisible())
        self.assertEqual(d.path_edit.text(), str(self.folder))
        self.assertEqual(d.selectedFiles(), [])
        QTest.keyClick(d.filename, Qt.Key_L, Qt.ControlModifier)
        self.assertTrue(d.address.hasFocus())
        self.paste(d, self.video.as_uri())
        QTest.keyClick(d.address, Qt.Key_Enter)
        self.assertTrue(d.isVisible())
        self.assertEqual(d.selectedFiles(), [str(self.video)])
        d.confirm.click()
        self.assertEqual(d.result(), QDialog.Accepted)

    def test_invalid_folder_cannot_submit_previous_selection(self):
        d = self.dialog(folder=True)
        self.paste(d, str(self.video))
        d.confirm.click()
        self.assertTrue(d.isVisible())
        self.assertTrue(d.error.isVisible())
        self.paste(d, str(self.folder))
        d.confirm.click()
        self.assertEqual(d.result(), QDialog.Accepted)
        self.assertEqual(d.selectedFiles(), [str(self.folder)])

    def test_go_replaces_an_old_folder_selection(self):
        d = self.dialog(folder=True)
        model = d.findChild(QFileSystemModel)
        view = d.findChild(QListView, "listView")
        view.selectionModel().select(model.index(str(self.folder)), QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.assertEqual(d.selectedFiles(), [str(self.folder)])
        self.paste(d, ".")
        d.go.click()
        self.assertEqual(d.selectedFiles(), [str(self.root)])
        self.assertTrue(d.isVisible())
        d.reject()
        self.assertEqual(d.result(), QDialog.Rejected)

    def test_multi_selection_after_changing_directory(self):
        d = self.dialog()
        self.paste(d, str(self.folder))
        d.go.click()
        QTest.qWait(60)
        model = d.findChild(QFileSystemModel)
        view = d.findChild(QListView, "listView")
        for path in (self.video, self.photo):
            view.selectionModel().select(model.index(str(path)), QItemSelectionModel.Select | QItemSelectionModel.Rows)
        d.confirm.click()
        self.assertEqual(d.result(), QDialog.Accepted)
        self.assertCountEqual(d.selectedFiles(), [str(self.video), str(self.photo)])

    def test_player_buttons_import_only_the_confirmed_paths(self):
        prefs = QSettings(str(self.root / "settings.ini"), QSettings.IniFormat)
        with patch("player.QSettings", return_value=prefs):
            w = OphanimAVPlayer(self.root / "catalog.sqlite3")
        self.addCleanup(w.close)
        w.show()

        def wait(condition):
            for _ in range(300):
                if condition():
                    return
                QTest.qWait(10)
            self.fail("Timed out waiting for the catalog")

        def choose(button, text):
            def enter():
                dialog = self.app.activeModalWidget()
                if isinstance(dialog, ImportDialog):
                    self.app.clipboard().setText(text)
                    QTest.keyClick(dialog.address, Qt.Key_V, Qt.ControlModifier)
                    dialog.confirm.click()
                    if dialog.isVisible():
                        dialog.reject()
            QTimer.singleShot(75, enter)
            with patch("player.Path.home", return_value=self.root):
                button.click()
            wait(lambda: w.import_worker is None and w.catalog_reader is None)

        wait(lambda: w.catalog_ready)
        choose(w.add_files_button, shlex.quote(str(self.video)))
        self.assertEqual([r.path for r in w.records], [str(self.video)])
        choose(w.add_folder_button, self.folder.as_uri())
        self.assertCountEqual([r.path for r in w.records], [str(self.video), str(self.photo)])

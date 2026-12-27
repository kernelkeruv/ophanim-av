"""Direct playback, navigation and export in a disposable library."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import QEvent, QMimeData, QPointF, QSettings, Qt, QTimer, QUrl
from PySide6.QtGui import QDropEvent, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from player import ImportDialog, OphanimAVPlayer


class DirectPlaybackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, OPHANIM_AV_STATE_DIR=str(self.root / "state"))
        env.start()
        self.addCleanup(env.stop)
        self.photo = self.root / "Photo 'one' #1.png"
        picture = QImage(120, 80, QImage.Format_RGB32)
        picture.fill(Qt.darkCyan)
        self.assertTrue(picture.save(str(self.photo)))
        self.audio = self.root / "Silent sound.wav"
        with wave.open(str(self.audio), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            out.writeframes(bytes(32000 * 3))
        prefs = QSettings(str(self.root / "settings.ini"), QSettings.IniFormat)
        with patch("player.QSettings", return_value=prefs):
            self.w = OphanimAVPlayer(self.root / "catalog.sqlite3")
        self.addCleanup(self.w.close)
        self.w.show()
        self.wait(lambda: self.w.catalog_ready)

    def wait(self, condition):
        deadline = time.monotonic()+6
        while time.monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            time.sleep(.01)
        self.fail("Timed out waiting for playback")

    def test_open_dialog_and_view_switch_preserve_playing_file(self):
        w = self.w
        def choose():
            dialog = self.app.activeModalWidget()
            if isinstance(dialog, ImportDialog):
                dialog.selectFile(str(self.photo))
                dialog.accept()
                if dialog.isVisible():
                    dialog.reject()
        QTimer.singleShot(100, choose)
        QTest.keyClick(w, Qt.Key_O, Qt.ControlModifier)
        self.assertEqual(w.current_path, self.photo)
        self.assertEqual(w.stage.currentWidget(), w.photo_view)
        self.assertTrue(w.add_current.isEnabled())
        self.assertIsNone(w.import_worker)
        self.assertEqual(w.conn.execute("SELECT count(*) FROM review_sources").fetchone()[0], 0)
        w.player_view.click()
        self.assertFalse(w.details.isVisible())
        w._toggle_fullscreen()
        w._leave_fullscreen()
        self.assertFalse(w.library_pane.isVisible())
        self.assertTrue(w.open_more.isVisible())
        w.player_view.click()
        self.assertTrue(w.library_pane.isVisible())
        self.assertTrue(w.details.isVisible())
        self.assertEqual(w.current_path, self.photo)

    def test_audio_and_photo_queue_with_invalid_items(self):
        w = self.w
        self.assertTrue(w.open_media([self.audio, self.root/"missing.mp4", self.photo.as_uri()]))
        self.assertEqual(w.current_path, self.audio)
        self.assertIs(w.player, w.audio_player)
        self.assertEqual(w.play_queue, [self.audio, self.photo])
        self.assertTrue(w.next_button.isEnabled())
        self.assertFalse(w.previous_button.isEnabled())
        w.next_button.click()
        self.assertFalse(w.photo_view.picture.isNull())
        self.assertFalse(w.next_button.isEnabled())
        self.assertEqual(w.queue_index, 1)
        self.assertFalse(w.open_media(["file://remote-host/other.wav", self.root]))
        self.assertEqual(w.current_path, self.photo)
        w.previous_button.click()
        self.assertEqual(w.current_path, self.audio)
        self.assertEqual(w.records, [])
        self.assertIsNone(w.speech_job)

    def test_drop_target_distinguishes_playback_from_import(self):
        w = self.w
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile(str(self.photo))])
        def drop(target):
            point = target.mapTo(w, target.rect().center())
            event = QDropEvent(QPointF(point), Qt.CopyAction, data, Qt.LeftButton, Qt.NoModifier)
            self.assertEqual(event.type(), QEvent.Drop)
            self.assertTrue(w.eventFilter(w, event))
            self.app.processEvents()
        with patch.object(w, "_drop_options") as options:
            drop(w.stage)
            self.assertEqual(w.current_path, self.photo)
            options.assert_not_called()
            drop(w.library_pane)
            options.assert_called_once_with([self.photo])

    def test_index_match_is_checked_without_waiting_for_library_rows(self):
        w = self.w
        stat = self.audio.stat()
        with w.conn:
            w.conn.execute("""INSERT INTO media(id,source_path,sha256,size_bytes,mtime_ns,media_type,
                            work_dir,indexed_at) VALUES(1,?,'fixture',?,?,'audio',?,'test')""",
                           (str(self.audio), stat.st_size, stat.st_mtime_ns, str(self.root)))
            w.conn.execute("INSERT INTO transcript(media_id,start,end,text) VALUES(1,0,1,'Test passage')")
        with patch.object(w, "_start_media"):
            w.open_media([self.audio])
            self.assertEqual(w.current_media_id, 1)
            self.assertIn("Test passage", w.transcript_view.toPlainText())
            self.audio.write_bytes(b"replacement")
            w.open_media([self.audio])
            self.assertIsNone(w.current_media_id)
            self.assertFalse(w.transcript_segments)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg needed")
    def test_rotate_switch_return_and_export_copy(self):
        w = self.w
        src = self.root / "Short clip.mp4"
        dst = self.root / "Rotated.mp4"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=160x90:rate=24:duration=3", "-c:v", "libx264", "-threads", "2",
                        str(src)], check=True)
        original = src.read_bytes()
        w.open_media([src, self.photo])
        self.wait(lambda: w.edit_button.isEnabled() and not w.video_frame.image.isNull())
        w.edit_button.click()
        self.assertEqual(w.video_frame.edits.turns, 1)
        self.assertTrue(w.editor.save_action.isEnabled())
        w.next_button.click()
        self.assertFalse(w.edit_button.isVisible())
        w.previous_button.click()
        self.wait(lambda: not w.video_frame.image.isNull())
        self.assertEqual(w.video_frame.edits.turns, 1)
        QTest.keyClick(w.video_frame, Qt.Key_R, Qt.ShiftModifier | Qt.ControlModifier)
        self.assertEqual(w.video_frame.edits.turns, 0)
        QTest.keyClick(w.video_frame, Qt.Key_R, Qt.ControlModifier)
        self.assertEqual(w.video_frame.edits.turns, 1)
        w.editor.start_export(dst)
        self.wait(lambda: w.editor.process is None)
        self.assertTrue(dst.is_file(), w.statusBar().currentMessage())
        meta = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams",
                                                   "-of", "json", str(dst)]))["streams"][0]
        self.assertEqual((meta["width"], meta["height"]), (90, 160))
        self.assertEqual(src.read_bytes(), original)
        self.assertIsNone(w.import_worker)

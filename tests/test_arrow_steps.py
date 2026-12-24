"""Video keyboard review without opening a user catalog or changing user preferences."""
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from player import OphanimAVPlayer
from review_video import adjacent_frame


class ArrowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.prefs = QSettings(str(self.root / "test.ini"), QSettings.IniFormat)

    def open_player(self):
        with patch("player.QSettings", return_value=self.prefs):
            player = OphanimAVPlayer(self.root / "catalog.sqlite3")
        self.addCleanup(player.close)
        player.video_transport.audio.setMuted(True)
        player.show()
        self.wait_for(lambda: player.catalog_ready)
        return player

    def wait_for(self, test):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            self.app.processEvents()
            if test():
                return
            time.sleep(.01)
        self.fail("Timed out waiting for player")

    def test_neighbours_use_presentation_times_and_tolerate_clock_rounding(self):
        times = [0, 33333, 66667, 166667, 200000]
        self.assertEqual(adjacent_frame(times, 66666, 1), 166667)
        self.assertEqual(adjacent_frame(times, 166668, -1), 66667)
        self.assertIsNone(adjacent_frame(times, 0, -1))
        self.assertIsNone(adjacent_frame(times, 200000, 1))
        self.assertIsNone(adjacent_frame([], 0, 1))

    def test_settings_persist_and_invalid_values_restore_frame_mode(self):
        self.prefs.setValue("playback/arrowSeconds", "invalid")
        w = self.open_player()
        self.assertEqual(w.arrow_seconds, 0)
        actions = {a.data(): a for a in w.arrow_group.actions()}
        self.assertEqual(set(actions), {0, 1, 5, 10, 30})
        for seconds in (1, 5, 10, 30):
            actions[seconds].trigger()
            self.assertEqual(w.arrow_seconds, seconds)
            self.assertEqual(self.prefs.value("playback/arrowSeconds"), seconds)
        self.assertEqual(self.open_player().arrow_group.checkedAction().data(), 30)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required to build a silent fixture")
    def test_variable_rate_arrows_paused_playing_and_fullscreen(self):
        import av

        path = self.root / "test.mp4"
        subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=6",
            "-vf", "select='if(lt(mod(n,12),4),1,not(mod(n,5)))'", "-fps_mode", "vfr",
            "-c:v", "libx264", "-g", "18", "-threads", "2", str(path),
        ], check=True)
        with av.open(str(path)) as container:
            stamps = [round(frame.pts * frame.time_base * 1_000_000) for frame in container.decode(video=0)]
        w = self.open_player()
        v = w.video_transport
        w._open_record(SimpleNamespace(media_id=None, path=str(path)))
        self.wait_for(lambda: v.frame_us is not None and v.media.isSeekable() and v.get_time() > 100)
        QTest.keyClick(w.video_frame, Qt.Key_Right)
        self.assertFalse(v.is_playing())
        v.set_time(0)
        self.wait_for(lambda: v.frame_us == 0)

        def step(index, key):
            QTest.keyClick(w.video_frame, key)
            self.wait_for(lambda: not v.pending and v.reader is None and abs(v.frame_us - stamps[index]) <= 1)
            self.assertFalse(v.is_playing())

        step(0, Qt.Key_Left)
        for _ in range(4):
            QTest.keyClick(w.video_frame, Qt.Key_Right)
        self.wait_for(lambda: abs(v.frame_us - stamps[4]) <= 1)
        w._toggle_fullscreen()
        step(3, Qt.Key_Left)
        w._leave_fullscreen()
        QTimer.singleShot(50, lambda: self.app.activePopupWidget().close())
        w._video_menu(w.video_frame.rect().center())
        QTest.qWait(60)
        self.assertEqual([a.data() for a in w.arrow_menu.actions()], [0, 1, 5, 10, 30])
        w.media_search.setText("abcd")
        w.media_search.setFocus()
        QTest.keyClick(w.media_search, Qt.Key_Left)
        self.assertEqual(w.media_search.cursorPosition(), 3)
        self.assertEqual(v.step_target, stamps[3])
        v.set_time(stamps[-5] // 1000 + 1)
        self.wait_for(lambda: abs(v.frame_us - stamps[-5]) <= 1)
        for index in (-4, -3, -2, -1, -1):
            step(index, Qt.Key_Right)
        step(-2, Qt.Key_Left)
        w.arrow_group.actions()[1].trigger()
        v.set_time(1500)
        QTest.keyClick(w.video_frame, Qt.Key_Right)
        self.assertEqual(v.get_time(), 2500)
        QTest.keyClick(w.position, Qt.Key_Left)
        self.assertEqual(v.get_time(), 1500)
        self.assertFalse(v.is_playing())
        w._resume_playback()
        QTest.keyClick(w.video_frame, Qt.Key_Right)
        self.assertTrue(v.is_playing())

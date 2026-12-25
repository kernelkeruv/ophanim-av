"""Resource controls use disposable state and never signal the test runner or a live indexer."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import psutil

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QSettings
from PySide6.QtTest import QTest

import index_control as control
import ophanim_av
from catalog_schema import init_db, init_review
from player import OphanimAVPlayer


class Controls(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        environment = patch.dict(os.environ, OPHANIM_AV_STATE_DIR=str(self.root / "state"),
                                 OPHANIM_AV_ENABLE_ANALYSIS="0", OPHANIM_AV_SCHEDULED="0",
                                 PYTHONPATH=str(SRC))
        environment.start()
        self.addCleanup(environment.stop)

    def wait(self, condition):
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.05)
        self.fail(f"Timed out waiting for worker. Status {control.status()}")

    def test_pause_is_persistent_and_timeout_does_not_change_the_mode(self):
        self.assertEqual(control.status(), ("manual", "Manual", 0))
        control.change("automatic")
        control.change("limit", 12)
        control.change("pause")
        self.assertTrue(control.paused())
        control.change("manual")
        self.assertTrue(control.paused())
        with patch("index_control.time.time", return_value=200):
            control.change("timeout", control.duration("10m"))
        with patch("index_control.time.time", return_value=801):
            self.assertEqual(control.status()[0], "manual")
        self.assertEqual(control.policy().percent, 12)
        self.assertFalse(control.policy().paused)
        control.change("resume")
        self.assertFalse(control.policy().paused)
        self.assertEqual(control.duration("2h"), 7200)

    def test_stale_pid_and_crashed_windows(self):
        control.change("limit", 0)
        path = control.directory() / "player-stale.json"
        path.write_text(json.dumps([os.getpid(), 1, "active"]))
        self.assertFalse(control.player_open())
        self.assertFalse(path.exists())
        a, b = control.Activity("player"), control.Activity("player")
        self.assertTrue(control.paused())
        a.close()
        self.assertTrue(control.paused())
        b.close()
        self.assertFalse(control.paused())
        self.assertEqual(control.pool(list(range(16)), 25), [0, 1, 2, 3])
        self.assertEqual(control.pool([6], 12), [6])

    def test_bulk_video_inference_releases_catalog_writer(self):
        db = self.root / "catalog.sqlite3"
        conn = init_db(db)
        self.addCleanup(conn.close)
        init_review(conn)
        reviewer = sqlite3.connect(db, timeout=.2)
        self.addCleanup(reviewer.close)
        path = self.root / "source.mp4"
        path.touch()
        switches = SimpleNamespace(force=False, whisper_model="test", object_model="test", object_stride=3,
                                   skip_transcription=False, skip_sentiment=True, diarize=False,
                                   skip_scenes=True, skip_motion=False, skip_objects=True)
        probes = {"streams": [{"codec_type": "video"}], "format": {"duration": 12}}
        segments = [{"start": 1., "end": 3., "text": "Test."}]

        def concurrent_edit(*_):
            with reviewer:
                reviewer.execute("INSERT INTO review_sources(path,mtime_ns) VALUES ('manual edit',1)")
            return []

        with (patch.object(ophanim_av, "ffprobe", return_value=probes),
              patch.object(ophanim_av, "extract_audio"),
              patch.object(ophanim_av, "transcribe", return_value=(segments, {})),
              patch.object(ophanim_av, "compensated_motion", side_effect=concurrent_edit)):
            ophanim_av.process_media(conn, path, self.root, switches, "cpu", "int8", None)
        self.assertEqual(reviewer.execute("SELECT COUNT(*) FROM review_sources").fetchone()[0], 1)
        self.assertEqual(reviewer.execute("SELECT text FROM transcript").fetchone()[0], "Test.")
        self.assertEqual(reviewer.execute("SELECT kind FROM events").fetchone()[0], "speech")

    def test_gui_populates_actions_and_follows_external_changes(self):
        self.app = QApplication.instance() or QApplication([])
        prefs = QSettings(str(self.root / "preferences.ini"), QSettings.IniFormat)
        with patch("player.QSettings", return_value=prefs):
            window = OphanimAVPlayer(self.root / "catalog.sqlite3")
        self.addCleanup(window.close)
        window.show()
        QTest.qWait(50)
        pill = window.index_pill
        self.assertEqual(pill.property("indexState"), "manual")
        self.assertTrue(control.player_open())

        def action(name):
            pill._populate()
            return next(item for item in pill.menu().actions() if item.text() == name)

        job = control.Activity("worker")
        pill.refresh()
        self.assertEqual(pill.property("indexState"), "active")
        action("Pause until resumed").trigger()
        self.assertTrue(control.paused())
        self.assertEqual(pill.text(), "Pausing…")
        job.update("paused")
        pill.refresh()
        self.assertEqual(pill.text(), "Paused")
        action("Resume now").trigger()
        self.assertFalse(control.paused())
        job.close()
        action("Manual indexing only").trigger()
        self.assertEqual(pill.property("indexState"), "idle")
        limit_action = action("CPU limit while player is open")
        limit_action.menu().actions()[0].trigger()
        self.assertEqual(pill.text(), "Player standby")
        control.change("limit", 25)
        QTest.qWait(950)
        self.assertEqual(pill.text(), "Ready")
        time_action = action("Pause for")
        time_action.menu().actions()[1].trigger()
        self.assertTrue(890 < control.policy().until - time.time() <= 900)
        self.assertEqual(pill.property("indexState"), "paused")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux affinity and POSIX locks")
    def test_worker_and_child_pause_around_database_commit_then_wake_automatically(self):
        script = """
import os, pathlib, sqlite3, subprocess, sys, time
import index_control as control
control.start_worker()
database = sqlite3.connect("catalog.sqlite3")
database.execute("PRAGMA journal_mode=WAL")
database.execute("CREATE TABLE changes (i INTEGER)")
database.execute("INSERT INTO changes VALUES(1)")
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(35)"])
pathlib.Path("running").write_text(str(child.pid))
while not pathlib.Path("commit").exists():
    time.sleep(.05)
database.commit()
pathlib.Path("saved").touch()
while not pathlib.Path("finish").exists():
    time.sleep(.05)
child.terminate()
child.wait()
"""
        proc = subprocess.Popen([sys.executable, "-c", script], cwd=self.root)
        def cleanup():
            if proc.poll() is None:
                for child in psutil.Process(proc.pid).children():
                    with child.oneshot():
                        if "-c" in child.cmdline():
                            child.kill()
                proc.kill()
                proc.wait()
        self.addCleanup(cleanup)
        worker = psutil.Process(proc.pid)
        self.wait(lambda: (self.root / "running").exists() and control.status()[0] == "active")
        child = psutil.Process(int((self.root / "running").read_text()))
        self.assertGreaterEqual(worker.nice(), 10)
        a, b = control.Activity("player"), control.Activity("player")
        n = len(os.sched_getaffinity(0))
        cap = max(1, min(8, round(n / 4)))
        self.wait(lambda: len(worker.cpu_affinity()) == len(child.cpu_affinity()) == cap)
        self.assertTrue(control._saving(proc.pid))
        control.change("pause")
        time.sleep(.65)
        self.assertNotEqual(worker.status(), psutil.STATUS_STOPPED)
        (self.root / "commit").touch()
        self.wait(lambda: worker.status() == child.status() == psutil.STATUS_STOPPED)
        self.assertTrue((self.root / "saved").exists())
        with sqlite3.connect(self.root / "catalog.sqlite3", timeout=.3) as connection:
            connection.execute("INSERT INTO changes VALUES(2)")
        connection.close()
        control.change("resume")
        self.wait(lambda: worker.status() != psutil.STATUS_STOPPED and child.status() != psutil.STATUS_STOPPED)
        control.change("limit", 0)
        self.wait(lambda: worker.status() == psutil.STATUS_STOPPED)
        a.close()
        time.sleep(.5)
        self.assertEqual(worker.status(), psutil.STATUS_STOPPED)
        b.close()
        self.wait(lambda: worker.status() != psutil.STATUS_STOPPED)
        self.assertEqual(len(worker.cpu_affinity()), max(1, min(8, round(n / 2))))
        control.change("timeout", 1.2)
        self.wait(lambda: child.status() == psutil.STATUS_STOPPED)
        self.wait(lambda: worker.status() != psutil.STATUS_STOPPED and child.status() != psutil.STATUS_STOPPED)
        (self.root / "finish").touch()
        self.assertEqual(proc.wait(timeout=4), 0)
        self.wait(lambda: control.status()[0] == "manual")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Fedora launchers")
    def test_cli_controls_bypass_the_active_index_lock_and_scheduled_jobs_respect_manual(self):
        import fcntl
        scripts = SRC.parent / "scripts/launchers"
        (self.root / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        for module in ("index_control", "ophanim_av"):
            (self.root / f"{module}.py").symlink_to(SRC / f"{module}.py")
        for name in ("index", "pause", "standby", "timeout", "resume"):
            dest = self.root / f"ophanim-{name}"
            shutil.copyfile(scripts / ("ophanim-index" if name == "index" else "ophanim-control"), dest)
            dest.chmod(0o700)
        cfg = self.root / "config.env"
        cfg.write_text(f'OPHANIM_AV_ENABLE_ANALYSIS=0\nOPHANIM_AV_DERIVED="{self.root}/unused"\n')
        (self.root / "runtime-env.sh").touch()

        def run(name, *args, scheduled=False):
            return subprocess.run([str(self.root / f"ophanim-{name}"), *args], capture_output=True,
                                  text=True, timeout=6, env=dict(os.environ, OPHANIM_AV_CONFIG=str(cfg),
                                  OPHANIM_AV_SCHEDULED=str(int(scheduled)), OPHANIM_AV_APP_DIR=str(self.root)))
        control.change("manual")
        self.assertIn("manual only", run("index", scheduled=True).stderr)
        with (control.directory() / "index.lock").open("a") as locked:
            fcntl.flock(locked, fcntl.LOCK_EX)
            self.assertEqual(run("pause").returncode, 0)
            self.assertIn("Paused", run("index", "--status").stdout)
            self.assertEqual(run("resume").returncode, 0)
            self.assertFalse(control.paused())
            self.assertEqual(run("timeout", "15m").returncode, 0)
            self.assertTrue(control.policy().until > time.time())
            self.assertEqual(run("standby").returncode, 0)
            self.assertEqual(control.policy().until, -1)
        self.assertEqual(run("index", "--file", "missing.wav").returncode, 75)
        self.assertEqual(run("index", scheduled=True).returncode, 0)
        self.assertFalse((self.root / "unused").exists())
        self.assertEqual(run("index", "--resume").returncode, 0)
        self.assertFalse(control.paused())

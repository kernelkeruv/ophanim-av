"""Local timeline tests use a disposable database, silence and mock classifier scores."""
import hashlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from catalog_schema import init_db, init_review
from ophanim_av import index_sounds
from review_bookmarks import BookmarkTimeline
from review_timeline import DetectionBands, LANES, ROW, load_lanes
from sound_events import HOP, RATE, analyze_stream


class TimelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "example.mp4"
        self.source.write_bytes(b"mock recording")
        self.db = init_db(self.root / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        init_review(self.db)
        digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.db.execute("""INSERT INTO media(id,source_path,sha256,size_bytes,mtime_ns,
            media_type,work_dir,indexed_at,status) VALUES (1,?,?,14,0,'video',?,'test','transcribed')""",
                        (str(self.source), digest, str(self.root)))
        self.db.execute("INSERT INTO transcript(media_id,start,end,text) VALUES(1,0,1,'Saved speech')")
        self.db.commit()

    def insert(self, events):
        with self.db:
            self.db.executemany("INSERT INTO events(media_id,start,end,kind,label) VALUES(1,?,?,?,?)", events)

    def test_overlap_is_clickable_in_each_lane_and_independent_of_slider_dragging(self):
        self.insert([(2, 3, "motion", "compensated-motion"), (2, 2, "object", "person"),
                     (2, 2, "object", "door"), (2, 3, "scene", "cut"),
                     (2, 2.4, "cry", "Possible crying"), (2, 2.1, "loud", "Loud sound")])
        lanes = load_lanes(self.db, 1)
        self.assertEqual(list(lanes), list(LANES))
        slider = BookmarkTimeline(None)
        self.addCleanup(slider.close)
        slider.set_duration(10000)
        bands = DetectionBands(slider)
        self.addCleanup(bands.close)
        bands.set_lanes(lanes)
        jumps = []
        bands.jump.connect(jumps.append)
        for width in (600, 1050):
            slider.resize(width, 32)
            bands.resize(width, bands.height())
            slider.show()
            bands.show()
            self.app.processEvents()
            left, right = slider.limits()
            x = left + round(.2 * (right - left))
            for i, lane in enumerate(lanes.values()):
                QTest.mouseClick(bands, Qt.LeftButton, Qt.NoModifier, QPoint(x, ROW * i + 5))
                self.assertIs(jumps[-1], lane.points[0])
                self.assertEqual(jumps[-1].start, 2000)
            self.assertFalse(bands.hits(QPoint(x + 60, ROW + 5)))
        self.assertEqual(len(jumps), 12)
        self.assertFalse(slider.isSliderDown())
        bands.set_lanes({})
        self.assertTrue(bands.isHidden())

    def test_late_and_simultaneous_events_survive_display_limit(self):
        self.insert([(i, i, "object", "item") for i in range(2101)])
        self.insert([(2000, 2101, "object", "overlapping"), (2100, 2100, "object", "another")])
        lane = load_lanes(self.db, 1)["object"]
        self.assertEqual({p.label for p in lane.near(2100000, 1)}, {"item", "another", "overlapping"})

    def test_stream_overlap_keeps_offsets_and_separates_cry_from_loudness(self):
        session = MagicMock()
        first, second = np.zeros((32, 521)), np.zeros((3, 521))
        first[31, 19], second[0, 20], second[1, 19] = .66, .82, .10
        session.run.side_effect = [[first], [second]]
        events = analyze_stream(io.BytesIO(bytes(35 * HOP * 4)), session)
        self.assertEqual([e["kind"] for e in events], ["cry"])
        self.assertEqual(events[0]["start"], 31 * HOP / RATE)
        self.assertEqual(events[0]["confidence"], .82)
        self.assertLessEqual(events[0]["end"], 35 * HOP / RATE)

    def test_rescan_preserves_speech_and_image_analysis_and_replaces_just_sound(self):
        self.insert([(3, 3, "object", "person"), (4, 5, "motion", "moving"), (6, 7, "cry", "old")])
        event = dict(kind="loud", start=1, end=2, label="Loud sound", metadata={"rms_dbfs": -9.8})
        probe = {"streams": [{"codec_type": "audio"}], "format": {"duration": 10}}
        with (patch("ophanim_av.ffprobe", return_value=probe),
              patch("sound_events.detect", return_value=([event], {"model": "mock"}))):
            for _ in range(2):
                index_sounds(self.db, self.source, self.root)
        lanes = load_lanes(self.db, 1)
        self.assertEqual(list(lanes), ["motion", "person", "loud"])
        self.assertEqual(len(lanes["loud"].points), 1)
        self.assertIn("-9.8 dBFS", lanes["loud"].points[0].summary)
        self.assertEqual(self.db.execute("SELECT text FROM transcript").fetchone()[0], "Saved speech")
        self.assertEqual(self.db.execute("SELECT status FROM media").fetchone()[0], "transcribed")
        self.assertEqual(self.source.read_bytes(), b"mock recording")
        self.assertTrue((self.root / "sound-index.json").is_file())

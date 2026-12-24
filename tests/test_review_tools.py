import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QImage, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from catalog_schema import init_db, init_review
from review_bookmarks import (
    Bookmark, BookmarkTimeline, delete_bookmark, load_bookmarks, save_bookmark,
    source_key, timestamp,
)
from review_library import add_label, load_recordings, saved_labels
from speaker_review import SpeakerReview, load_review, save_review
from video_editor import VideoCanvas
from video_edits import VideoEdits


class ReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "example.mp4"
        self.path.write_bytes(b"placeholder")
        self.key = source_key(self.path)
        self.db = init_db(self.root / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        init_review(self.db)
        self.db.execute("INSERT INTO review_sources VALUES(?,?)", (self.key[0], self.key[2]))
        self.db.commit()

    def test_case_menu_matches_existing_and_preserves_multiple_labels(self):
        paths = (str(self.path), "another.mp4")
        with self.db:
            self.assertEqual(add_label(self.db, paths[:1], " Case 1 "), ("Case 1", 1))
            self.assertEqual(add_label(self.db, paths, "case 1"), ("Case 1", 1))
            self.assertEqual(add_label(self.db, paths, "CASE 1"), ("Case 1", 0))
            self.assertEqual(add_label(self.db, paths[:1], "A & B"), ("A & B", 1))
        self.assertEqual(tuple(saved_labels(self.db).values()), ("Case 1", "A & B"))
        records, _ = load_recordings(self.db, self.root / "empty")
        self.assertEqual(records[0].labels, ("A & B", "Case 1"))
        with self.assertRaises(ValueError):
            add_label(self.db, paths, "  ")

    def test_frame_bookmarks_survive_open_and_cannot_overwrite_other_edits(self):
        save_bookmark(self.db, self.key, 3_456_789, "Return to room", "test", False)
        save_bookmark(self.db, self.key, 550_000, "Leave room")
        second = init_db(self.root / "catalog.sqlite3")
        self.addCleanup(second.close)
        init_review(second)
        a, b = load_bookmarks(second, self.key)
        self.assertEqual(a.as_event()["start"], 0.55)
        self.assertFalse(b.in_events)
        self.assertEqual(timestamp(b.position_us), "00:00:03.457")
        save_bookmark(self.db, self.key, b.position_us, "Custom", previous=b)
        with self.assertRaises(ValueError):
            delete_bookmark(second, self.key, b)
        delete_bookmark(second, self.key, a)
        self.assertEqual(load_bookmarks(self.db, self.key)[0].title, "Custom")
        self.path.write_bytes(b"replacement data")
        self.assertFalse(load_bookmarks(self.db, source_key(self.path)))

    def test_uncertain_turns_and_unmatched_speech_keep_machine_proposals(self):
        result = {"model": "fixture", "turns": [[0, 2000, 7, .9], [1750, 2050, 4, .2],
                                               [3000, 6000, 7, .9], [6450, 7800, 4, .8]]}
        rows = [{"text": "words", "start": .05, "end": 1.5},
                {"text": "[sound]", "start": 2.1, "end": 2.3},
                {"text": "missed", "start": 2.3, "end": 2.8},
                {"text": "other", "start": 3, "end": 5}]
        review = SpeakerReview.from_analysis(result, rows)
        self.assertEqual(review.groups, [1, 2])
        self.assertEqual(review.examples(1)[0], 3)
        self.assertEqual([t.uncertain for t in review.turns], [True, True, True, False, False])
        self.assertEqual(review.turns[2].speaker, 0)
        review.name(1, "Example")
        review.confirm(0, 1)
        review.merge(2, 1)
        review.confirm(2, 1)
        review.confirm(4, -1, new_name="Another")
        self.assertEqual(review.groups, [1, 3])
        self.assertEqual(review.estimated, 2)
        self.assertEqual(review.turns[1].suggested, 2)
        self.assertFalse(review.turns[1].confirmed)
        self.assertEqual(review.turns[1].speaker, 1)
        self.assertEqual(review.transcript_labels(rows), {
            (50, 1500): "Example · confirmed", (2300, 2800): "Example · confirmed",
            (3000, 5000): "Example · suggested"})
        save_review(self.db, self.key, review)
        other = load_review(self.db, self.key)
        self.assertEqual(review, other)
        review.confirm(4, 0)
        save_review(self.db, self.key, review)
        with self.assertRaises(ValueError):
            save_review(self.db, self.key, other)
        self.assertFalse(load_review(self.db, ("different", *self.key[1:])))
        self.assertFalse(load_review(self.db, (self.key[0], 1, 2)))
        self.assertEqual(self.db.execute("SELECT count(*) FROM transcript").fetchone()[0], 0)

    def test_no_automatic_speakers(self):
        review = SpeakerReview.from_analysis({"model": "test", "turns": []},
                                             [{"text": "quiet", "start": 2, "end": 4}])
        self.assertEqual(review.estimated, 0)
        self.assertEqual(review.groups, [])
        self.assertTrue(review.turns[0].uncertain)
        review.confirm(0, -1, new_name="First")
        self.assertEqual(review.names, {1: "First"})
        self.assertEqual(review.estimated, 0)
        self.assertEqual(review.groups, [1])

    def test_split_keeps_the_original_estimate_and_respects_overlap(self):
        review = SpeakerReview.from_analysis({"model": "test",
                                              "turns": [[0, 4500, 4, .7], [250, 1300, 6, .3]]})
        review.confirm(0, 1)
        with self.assertRaises(ValueError):
            review.split(0, 10)
        tail = review.split(0, 2000)
        self.assertEqual(tail, 2)
        self.assertEqual(review.turns[0].end, 2000)
        self.assertTrue(review.turns[tail].uncertain)
        self.assertTrue(review.turns[0].confirmed)
        review.confirm(tail, 2)
        self.assertEqual(review.turns[tail].suggested, 1)
        self.assertEqual(review.turns[tail].speaker, 2)
        self.assertEqual(review.estimated, 2)


class ControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def canvas(self, width=790, height=632):
        canvas = VideoCanvas()
        self.addCleanup(canvas.close)
        canvas.resize(width, height)
        canvas.image = QImage(1600, 900, QImage.Format_RGB32)
        canvas.image.fill(Qt.green)
        return canvas

    def test_zoom_uses_letterbox_area_and_fit_restores_it(self):
        canvas = self.canvas()
        fitted = canvas.image_rect()
        self.assertAlmostEqual(fitted.height(), 444.375)
        canvas.set_edits(VideoEdits().viewport(1.12, .5, .5))
        self.assertAlmostEqual(canvas.image_rect().height(), fitted.height() * 1.12)
        for factor in (3.05, 4.03):
            canvas.set_edits(VideoEdits().viewport(factor, .5, .5))
            self.assertEqual(canvas.image_rect().toRect(), canvas.rect())
            self.assertAlmostEqual(canvas._frame_rect().width() / canvas._frame_rect().height(), 16/9)
            picture = canvas.grab().toImage()
            for y in (0, picture.height()-1):
                self.assertEqual(picture.pixelColor(picture.width()//2, y).name(), "#00ff00")
        canvas.set_edits(canvas.edits.viewport(1, .5, .5))
        self.assertEqual(canvas.image_rect(), fitted)
        self.assertIsNone(canvas.export_crop())

    def test_fill_rotated_picture_and_pan_to_edges_after_resize(self):
        canvas = self.canvas(800, 600)
        canvas.set_edits(canvas.edits.rotate(1))
        self.assertLess(canvas.image_rect().width(), 400)
        canvas.fill_pane()
        self.assertEqual(canvas.image_rect().toRect(), canvas.rect())
        self.assertEqual(canvas.export_crop(), (0, 463, 900, 675))
        canvas.resize(650, 620)
        canvas.show()
        self.app.processEvents()
        for y in (-1200, 1800):
            QTest.mousePress(canvas, Qt.LeftButton, Qt.NoModifier, QPoint(325, 310))
            QTest.mouseMove(canvas, QPoint(325, y))
            QTest.mouseRelease(canvas, Qt.LeftButton, Qt.NoModifier, QPoint(325, y))
            self.assertEqual(canvas.image_rect().toRect(), canvas.rect())
            crop = canvas.export_crop()
            self.assertEqual(crop[1], 1600 - crop[3] if y < 0 else 0)

    def test_cursor_anchor_in_newly_visible_area_and_export_crop(self):
        canvas = self.canvas(800, 600)
        canvas.set_edits(canvas.edits.viewport(2, .5, .5))
        self.assertEqual(canvas.export_crop(), (400, 150, 800, 600))
        pointer = QPointF(240, 40)
        def source_point():
            rect = canvas._frame_rect()
            return ((pointer.x()-rect.x()) / rect.width(), (pointer.y()-rect.y()) / rect.height())
        before = source_point()
        canvas.zoom_by(1, pointer)
        self.assertEqual(canvas.edits.zoom, 2.5)
        for a, b in zip(before, source_point()):
            self.assertAlmostEqual(a, b)
        canvas.zoom_by(-1, pointer)
        self.assertEqual(canvas.export_crop(), (400, 150, 800, 600))
        canvas.resize(800, 450)
        self.assertEqual(canvas.export_crop(), (400, 225, 800, 450))

    def test_wheel_stays_on_source_pixel_and_ignores_black_bars(self):
        canvas = VideoCanvas()
        canvas.resize(800, 600)
        canvas.image = QImage(800, 400, QImage.Format_RGB32)
        canvas.image.fill(Qt.black)

        def wheel(angle, location=QPointF(600, 200), ctrl=True, pixels=0):
            event = QWheelEvent(location, location, QPoint(0, pixels), QPoint(0, angle),
                                Qt.NoButton, Qt.ControlModifier if ctrl else Qt.NoModifier,
                                Qt.ScrollUpdate, False)
            self.app.sendEvent(canvas, event)

        wheel(120, ctrl=False)
        wheel(120, QPointF(100, 20))
        self.assertEqual(canvas.edits.zoom, 1)
        wheel(120)
        self.assertAlmostEqual(canvas.edits.zoom, 1.25)
        self.assertAlmostEqual(canvas.edits.center_x + .25 / canvas.edits.zoom, .75)
        self.assertAlmostEqual(canvas.edits.center_y - .25 / canvas.edits.zoom, .25)
        wheel(0, pixels=-100)
        self.assertEqual(canvas.edits.zoom, 1)
        wheel(2000)
        self.assertEqual(canvas.edits.zoom, 8)
        canvas.close()

    def test_marker_clicks_edit_and_jump(self):
        bar = BookmarkTimeline(None)
        bar.resize(800, 32)
        mark = Bookmark(1, 2_500_000, "Pin", "", 1, 1)
        bar.set_duration(10000)
        bar.set_bookmarks([mark])
        bar.show()
        self.app.processEvents()
        _, x = next(bar._pins())
        self.assertAlmostEqual(x, 200, delta=8)
        jumps, edits = [], []
        bar.jump.connect(jumps.append)
        bar.edit.connect(edits.append)
        QTest.mouseClick(bar, Qt.RightButton, Qt.NoModifier, QPoint(x, 5))
        QTest.mouseClick(bar, Qt.LeftButton, Qt.NoModifier, QPoint(x, 5))
        self.assertEqual(jumps, [mark])
        self.assertEqual(edits, [mark])
        bar.close()

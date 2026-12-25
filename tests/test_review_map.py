import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QInputDialog, QLineEdit, QMessageBox, QSpinBox

from catalog_schema import init_db, init_review
from player import OphanimAVPlayer
from review_bookmarks import source_key
from review_guide import Decision, Focus, key, load_scope, read_index, save_decision, save_focus
from review_library import add_label, load_recordings
from review_map import rings
from speaker_review import SpeakerReview, Turn, save_review


class MapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = patch.dict(os.environ, OPHANIM_AV_STATE_DIR=str(self.root / "state"))
        self.state.start()
        self.addCleanup(self.state.stop)
        self.db = self.root / "catalog.sqlite3"
        self.conn = init_db(self.db)
        self.addCleanup(self.conn.close)
        init_review(self.conn)
        self.files = []
        with self.conn:
            for i, filename in enumerate(("Workshop.wav", "Hallway.mp4", "Meeting.m4a", "Phone call.wav",
                                          "Walkthrough.mp4", "Station.jpg", "Calendar.png"), 1):
                path = self.root / filename
                path.write_bytes(bytes([i]))
                self.files.append(str(path))
                kind = "image" if i >= 6 else "video" if i in (2, 5) else "audio"
                self.conn.execute("""INSERT INTO media(id,sha256,source_path,size_bytes,mtime_ns,
                                    duration,media_type,work_dir,indexed_at,status)
                                    VALUES(?,?,?,?,?,60,?,?,'fixture','complete')""",
                                  (i, f"hash-{i}", *source_key(path), kind, str(self.root)))
                if i <= 5:
                    self.conn.execute("""INSERT INTO transcript(media_id,start,end,text)
                                       VALUES(?,2.25,4.75,'Please check the inspection report for the repair.')""", (i,))
                else:
                    self.conn.executemany("""INSERT INTO events(media_id,start,end,kind,label)
                                          VALUES(?,?,5,'object','bicycle')""", [(i, 4), (i, 0)])
            add_label(self.conn, self.files[:3], "Workshop")
            add_label(self.conn, self.files[3:5], "Maintenance")
        self.rows = {r.path:r for r in load_recordings(self.conn, self.root / "none")[0]}

    def test_decisions_do_not_leak_between_cases_or_replaced_sources(self):
        path = self.files[0]
        row = self.rows[path]
        d = Decision("excellent", "concern", "Compare with the photo", 2500)
        saved = save_decision(self.conn, "workshop", row, None, d)
        f = save_focus(self.conn, "workshop", Focus("Alice", "repair", False, 12))
        self.assertEqual(load_scope(self.conn, "workshop", self.rows), (f, {path:saved}))
        self.assertEqual(load_scope(self.conn, "", self.rows), (Focus(), {}))
        self.assertEqual(load_scope(self.conn, "maintenance", self.rows), (Focus(), {}))
        with self.assertRaises(ValueError):
            save_decision(self.conn, "maintenance", row, None, d)
        with self.assertRaises(ValueError):
            save_focus(self.conn, "workshop", Focus())
        current = save_decision(self.conn, "workshop", row, saved, Decision("useful"))
        with self.assertRaises(ValueError):
            save_decision(self.conn, "workshop", row, saved, None)
        with self.assertRaises(ValueError):
            save_decision(self.conn, "workshop", row, current, Decision("useful", position=65000))
        Path(path).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            save_decision(self.conn, "workshop", row, current, None)
        self.assertFalse(load_scope(self.conn, "workshop", {path:replace(row, size_bytes=7)})[1])

    def test_suggestions_require_independent_matching_reviews(self):
        a, b, c, other, *_ = self.files
        g = read_index(self.conn, list(self.rows.values()))
        votes = {a:Decision("excellent", "concern")}
        self.assertEqual(g.suggest(self.rows, votes, ""), {})
        votes[b] = votes[a]
        hints = g.suggest(self.rows, votes, "")
        self.assertEqual(set(hints), {c})
        self.assertEqual(hints[c].impact, "concern")
        self.assertEqual(hints[c].rating, "excellent")
        self.assertIn("repair", hints[c].terms)
        self.assertEqual(set(hints[c].examples), {a,b})
        self.assertNotIn(other, hints)
        self.assertEqual(g.suggest(self.rows, votes, "maintenance"), {})
        votes[b] = Decision("useful", "supports")
        self.assertEqual(g.suggest(self.rows, votes, "workshop"), {})
        votes[b] = votes[a]
        g.hashes[2] = g.hashes[1]
        self.assertEqual(g.suggest(self.rows, votes, "workshop"), {})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM review_feedback").fetchone()[0], 0)

    def test_index_uses_corrected_words_confirmations_bookmarks_and_first_detection(self):
        path = self.files[0]
        row = self.rows[path]
        r = SpeakerReview("test", [Turn(0, 5000, 1, 1, .9, confirmed=True), Turn(5000, 7000, 2, 2, .4)],
                          {1:"Alex", 2:"Unconfirmed"})
        text = dict(self.conn.execute("SELECT start,end,text FROM transcript WHERE media_id=1").fetchone())
        r.edit_words(r.transcript_rows([text])[0], "We requested a replacement.")
        save_review(self.conn, key(row), r)
        with self.conn:
            self.conn.execute("""INSERT INTO review_bookmarks(path,size_bytes,mtime_ns,position_us,title,note)
                               VALUES(?,?,?,9621000,'Departed','gate')""", key(row))
        g = read_index(self.conn, list(self.rows.values()))
        self.assertFalse(g.search(row, ["inspection"], None))
        self.assertTrue(g.search(row, ["gate", "replacement", "alex", "workshop"], None))
        self.assertFalse(g.search(row, ["unconfirmed"], None))
        self.assertTrue(g.search(row, ["logbook"], Decision("limited", note="Logbook")))
        self.assertEqual(g.passages(row, ["replacement"])[0].ms, 2250)
        self.assertEqual(g.passages(row, ["departed"])[0].ms, 9621)
        self.assertEqual(g.mentions(self.rows.values(), Focus("Alex")), {path:"alex"})
        self.assertEqual(g.mentions(self.rows.values(), Focus("Ale")), {})
        photo = self.rows[self.files[-1]]
        self.assertEqual([c.ms for c in g.passages(photo, ["bicycle"])], [0])

    def test_groups_include_small_categories_and_overlapping_labels(self):
        rows = {str(i):replace(self.rows[self.files[0]], path=str(i), labels=(str(i), "Shared"))
                for i in range(23)}
        sectors = rings(list(rows), rows, {}, "Tags & cases")
        inner = [s for s in sectors if not s.depth]
        self.assertEqual(len(inner), 11)
        self.assertEqual(len(inner[0].paths), len(rows))
        self.assertEqual(set(p for s in inner[1:] for p in s.paths), set(rows))
        self.assertAlmostEqual(sum(s.sweep for s in inner), 360)

    def wait(self, predicate):
        for _ in range(300):
            if predicate():
                return
            QTest.qWait(10)
        self.fail("Timed out waiting for the map")

    def window(self):
        pref = QSettings(str(self.root / "settings.ini"), QSettings.IniFormat)
        with patch("player.QSettings", return_value=pref):
            w = OphanimAVPlayer(self.db)
        self.addCleanup(w.close)
        w.show()
        self.wait(lambda: w.catalog_ready)
        self.assertTrue(w.map_button.isEnabled())
        w.map_button.click()
        m = w.review_map
        self.wait(lambda: m.loaded)
        self.assertTrue(m.isVisible())
        return w, m

    def test_player_review_queue_and_undo(self):
        w, m = self.window()
        a, b, c = self.files[:3]
        w._show_review_map(self.rows[a])
        m.buttons["excellent"].click()
        m.impact.setCurrentText("Could hurt me")
        m.note.setPlainText("Check the preceding exchange")
        m.pin.click()
        self.assertEqual(m.time, 2250)
        m.table.selectRow(m.model.paths.index(b))
        m.table.selectRow(m.model.paths.index(a))
        self.assertEqual(m.note.toPlainText(), "Check the preceding exchange")
        m.save.click()
        self.assertNotEqual(m.current, a)
        self.assertEqual(m.decisions[a].position, 2250)
        m.focus_record(self.rows[b])
        m.buttons["excellent"].click()
        m.impact.setCurrentText("Could hurt me")
        m.stay.click()
        self.wait(lambda: m.matcher is None)
        self.assertIn(c, m.hints)
        m.view.setCurrentText("For you")
        m._changed()
        self.assertEqual(m.model.paths, [c])
        self.assertFalse(any(btn.isChecked() for btn in m.buttons.values()))
        self.assertTrue(m.examples.isVisible())
        m._reset()
        m.focus_record(self.rows[b])
        m.buttons["limited"].click()
        m.stay.click()
        m.undo.click()
        self.assertEqual(m.decisions[b].rating, "excellent")
        m.undo.click()
        self.assertNotIn(b, m.decisions)
        self.assertNotIn(c, m.hints)
        m.focus_record(self.rows[a])
        with patch.object(w, "_open_media_id") as play:
            m.play_hit.click()
            play.assert_called_once_with(1, preserve_ms=2250, source_path=Path(a))
        self.assertFalse(m.isVisible())
        w.map_action.trigger()
        self.assertEqual(m.current, a)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            m.remove.click()
        self.assertNotIn(a, m.decisions)
        m.undo.click()
        self.assertEqual(m.decisions[a].impact, "concern")
        m.undo.click()
        self.assertEqual(m.decisions, {})

    def test_review_round_keeps_its_membership_and_undo_preserves_saved_goal(self):
        w, m = self.window()
        m.view.setCurrentText("Unreviewed")
        m._changed()
        m.round_button.click()
        batch = list(m.model.paths)
        self.assertEqual(len(batch), 5)
        for code in ("unsure", "useful", "limited", "excellent", "useful"):
            m.buttons[code].click()
            m.save.click()
            self.wait(lambda: m.matcher is None)
            self.assertEqual(batch, m.model.paths)
        self.assertEqual(m.round_button.text(), "Finish round")
        self.assertEqual(m.goal.value(), 5)
        m.undo.click()
        self.assertEqual(m.goal.value(), 4)
        self.assertEqual(m.position.text().count("★"), 4)
        m.round_button.click()
        self.assertEqual(len(m.model.paths), 3)
        self.assertTrue(m.search.isEnabled())

    def test_focus_and_learning_can_be_changed_independently(self):
        w, m = self.window()
        for path in self.files[:2]:
            m.focus_record(self.rows[path])
            m.buttons["excellent"].click()
            m.stay.click()
        self.wait(lambda: m.matcher is None)
        self.assertTrue(m.hints)
        def configure():
            dialog = QApplication.activeModalWidget()
            dialog.findChildren(QLineEdit)[1].setText("bicycle")
            dialog.findChild(QSpinBox).setValue(7)
            dialog.findChild(QCheckBox).setChecked(False)
            dialog.accept()
        QTimer.singleShot(0, configure)
        m._preferences()
        self.wait(lambda: m.matcher is None)
        self.assertFalse(m.hints)
        self.assertEqual(set(m.mentions), set(self.files[-2:]))
        saved, decisions = load_scope(w.conn, "", self.rows)
        self.assertFalse(saved.learning)
        self.assertEqual(len(decisions), 2)
        self.assertEqual(saved.goal, 7)
        m.view.setCurrentText("My focus")
        m._changed()
        self.assertEqual(len(m.model.paths), 2)

    def test_refresh_after_catalog_change_and_pause(self):
        w, m = self.window()
        sample = self.root / "Local.wav"
        sample.touch()
        with self.conn:
            self.conn.execute("INSERT INTO review_sources VALUES (?,?)", (str(sample), sample.stat().st_mtime_ns))
        with patch("review_map.index_control.paused", return_value=True):
            m.refresh.click()
            self.wait(lambda: m.refresh.isEnabled())
            self.assertIn(str(sample), m.model.paths)
            self.assertFalse(m.loaded)
            self.assertIsNone(m.reader)
            m.focus_record(m.rows[str(sample)])
            m.buttons["unsure"].click()
            m.stay.click()
            self.assertIn(str(sample), m.decisions)
        m.refresh.click()
        self.wait(lambda: m.loaded)
        self.assertEqual(m.current, str(sample))
        self.assertTrue(m.buttons["unsure"].isChecked())
        m._tools(m.tools.menu())
        self.assertIn("Confirm speakers…", [a.text() for a in m.tools.menu().actions()])
        m.focus_record(self.rows[self.files[-1]])
        m._tools(m.tools.menu())
        self.assertIn("Image fingerprint…", [a.text() for a in m.tools.menu().actions()])

    def test_map_navigation_search_tags_and_profile(self):
        w, m = self.window()
        centre, radius, inner, width = m.chart._geometry()
        pos = centre.toPoint()
        pos.setY(round(pos.y()-inner-width*.5))
        QTest.mouseClick(m.chart, Qt.LeftButton, pos=pos)
        self.assertEqual(len(m.trail), 1)
        self.assertLess(len(m.model.paths), 7)
        m.back.click()
        self.assertEqual(len(m.model.paths), 7)
        m.search.setText("bicycle")
        m._changed()
        self.assertEqual(len(m.model.paths), 2)
        self.assertFalse(m.pin.isEnabled())
        with patch.object(QInputDialog, "getItem", return_value=("Bike", True)):
            m.add_tag.click()
        m.space.setCurrentIndex(m.space.findData("bike"))
        m._switch_space()
        self.assertEqual(len(m.model.paths), 1)
        m.buttons["useful"].click()
        m.stay.click()
        self.assertEqual(len(load_scope(w.conn, "bike", m.rows)[1]), 1)
        self.assertFalse(load_scope(w.conn, "", m.rows)[1])
        m.space.setCurrentIndex(0)
        m._switch_space()
        self.assertFalse(m.decisions)

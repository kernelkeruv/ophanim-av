"""Review edit history, interval corrections and local matching on private fixtures."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from PySide6.QtCore import QSettings, Qt, QUrl
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMainWindow, QMessageBox

from catalog_schema import init_db, init_review
from player import OphanimAVPlayer
from review_bookmarks import source_key
from review_captions import CaptionTrack
from review_speakers import SpeakerDialog, SplitDialog
from review_theme import theme_colours
from speaker_matching import cache_vectors, clean_spans, load_vectors, references
from speaker_review import ReviewHistory, SpeakerReview, Turn, load_review, save_review
from subtitle_files import SubtitleFiles
from test_speaker_matching import vector


class EditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "Demo.m4a"
        self.path.touch()
        self.key = source_key(self.path)
        self.conn = init_db(self.root / "test.sqlite3")
        self.addCleanup(self.conn.close)
        init_review(self.conn)
        self.rows = [dict(start=0., end=4., text="Hello Ana. Hello Pat."),
                     dict(start=4.5, end=6.5, text="Again."), dict(start=7., end=9., text="Reply.")]
        with self.conn:
            self.conn.execute("""INSERT INTO media(id,source_path,sha256,size_bytes,mtime_ns,media_type,work_dir,indexed_at)
                                 VALUES(1,?,'demo',?,?,'audio',?,'fixture')""", (*self.key, str(self.root)))
            self.conn.executemany("INSERT INTO transcript(media_id,start,end,text) VALUES(1,:start,:end,:text)", self.rows)
        self.r = SpeakerReview("fixture", [Turn(0, 4000, 1, 1, .8), Turn(4500, 6500, 1, 1, .8),
                                           Turn(7000, 9000, 2, 2, .9)], {1: "Pat", 2: "Ana"}, learning=False)
        self.parent = QMainWindow()
        self.parent.theme = theme_colours("dark")
        self.addCleanup(self.parent.close)
        for obj, attr in [(QMediaPlayer, "setSource"), (QMediaPlayer, "play"), (SpeakerDialog, "_start_job")]:
            mock = patch.object(obj, attr)
            mock.start()
            self.addCleanup(mock.stop)

    def dialog(self, r=None):
        r = r or self.r
        if not r.revision:
            save_review(self.conn, self.key, r)
        d = SpeakerDialog(self.parent, self.path, self.conn, self.key, r, self.rows)
        self.addCleanup(d.reject)
        d.show()
        d.activateWindow()
        QTest.qWait(30)
        return d

    def files(self):
        files = SubtitleFiles(self.conn, self.root, self.path, 1, self.root)
        self.assertFalse(files.errors)
        return {f.path.name: f.path for f in files.items}

    def test_right_click_assignment_and_keyboard_history_across_sessions(self):
        d = self.dialog()
        d._go(1)
        d.name.setText("Unsaved group name")
        d.name.setModified(True)
        menu = d._speaker_choices(1)
        next(action for action in menu.actions() if action.data() == 2).trigger()
        self.assertEqual(d._current(), 1)
        self.assertEqual(self.r.names, {1: "Pat", 2: "Ana"})
        self.assertEqual([t.speaker for t in self.r.turns], [1, 2, 2])
        self.assertTrue(self.r.turns[1].confirmed)
        self.assertTrue(d.undo.isEnabled())
        QTest.keyClick(d.listing, Qt.Key_Z, Qt.ControlModifier)
        self.assertEqual([t.speaker for t in self.r.turns], [1, 1, 2])
        self.assertFalse(self.r.turns[1].confirmed)
        self.assertTrue(d.redo.isEnabled())
        d.reject()
        reopened = self.dialog(load_review(self.conn, self.key))
        QTest.keyClick(reopened.listing, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier)
        self.assertEqual(reopened.review.turns[1].speaker, 2)
        reopened.undo.click()
        QTest.keyClick(reopened.listing, Qt.Key_Y, Qt.ControlModifier)
        self.assertEqual(reopened.review.turns[1].speaker, 2)
        reopened.undo.click()
        reopened.assignment.setCurrentIndex(reopened.assignment.findData(0))
        reopened.apply.click()
        self.assertFalse(reopened.redo.isEnabled())
        self.assertEqual(load_review(self.conn, self.key).turns[1].speaker, 0)

    def test_marked_middle_is_one_reversible_decision_and_keeps_other_turns(self):
        self.r.turns[0].confirmed = True
        self.r.turns.insert(1, Turn(500, 1300, 2, 2, .8))
        d = self.dialog()
        d._go(0)
        d.scrub.setValue(1400)
        d.mark_in.click()
        d.scrub.setValue(2800)
        d.mark_out.click()
        self.assertEqual(d.selection, (1400, 2800))
        with patch.object(d, "_start_clip") as play:
            d.replay.click()
            play.assert_called_with(1400, 2800, 1400)
            d.context.click()
            play.assert_called_with(0, 4300, 0)
        d.assignment.setCurrentIndex(d.assignment.findData(2))
        d.apply.click()
        self.assertEqual([(t.start, t.end, t.speaker, t.confirmed) for t in self.r.turns[:4]],
                         [(0, 1400, 1, True), (500, 1300, 2, False), (1400, 2800, 2, True), (2800, 4000, 1, True)])
        self.assertEqual(self.r.turns[4].speaker, 1)
        self.assertEqual(d._current(), 2)
        d.undo.click()
        self.assertEqual(len(self.r.turns), 4)
        self.assertEqual(self.r.turns[0].end, 4000)
        self.assertEqual(d._current(), 0)
        d.redo.click()
        self.assertEqual(d._current(), 2)
        self.assertEqual(len(self.r.turns), 6)

    def test_split_words_both_speakers_export_and_undo_as_one(self):
        d = self.dialog()
        d._go(0)
        d.scrub.setValue(1800)
        def accept(dialog):
            dialog.pickers[0].setCurrentIndex(dialog.pickers[0].findData(1))
            dialog.pickers[1].setCurrentIndex(dialog.pickers[1].findData(2))
            dialog.divide.setChecked(True)
            cursor = dialog.words.textCursor()
            cursor.setPosition(10)
            dialog.words.setTextCursor(cursor)
            dialog._accept()
            return dialog.result()
        with patch.object(SplitDialog, "exec", accept):
            d.split.click()
        self.assertEqual(d.snippets[0], ["Hello Ana."])
        self.assertEqual(d.snippets[1], ["Hello Pat."])
        srt = self.files()["Demo.srt"]
        self.assertEqual(CaptionTrack(srt).cues[:2], [(0, 1800, "[Pat · confirmed] Hello Ana."),
                                                       (1800, 4000, "[Ana · confirmed] Hello Pat.")])
        d.undo.click()
        self.assertFalse(self.r.corrections)
        self.assertEqual(len(self.r.turns), 3)
        self.assertEqual(d.snippets[0], ["Hello Ana. Hello Pat."])
        d.redo.click()
        self.assertEqual(d._current(), 1)
        with patch.object(QInputDialog, "getMultiLineText", return_value=("Hi Pat.", True)):
            d.edit.click()
        self.assertEqual(CaptionTrack(self.files()["Demo.srt"]).at(2100), "[Ana · confirmed] Hi Pat.")
        self.assertEqual(CaptionTrack(srt).at(2100), "[Ana · confirmed] Hello Pat.")
        d.undo.click()
        self.assertEqual(d.snippets[1], ["Hello Pat."])
        d.undo.click()
        self.assertFalse(self.r.turns[0].confirmed)
        self.assertFalse(self.r.corrections)
        self.assertEqual(self.conn.execute("SELECT text FROM transcript ORDER BY id").fetchone()[0], self.rows[0]["text"])

    def test_undo_merge_rename_confirm_and_reopen(self):
        d = self.dialog()
        d._go(0)
        d.name.setText("Patty")
        d.save_name.click()
        self.assertEqual(self.r.names[1], "Patty")
        d.undo.click()
        self.assertEqual(self.r.names[1], "Pat")
        d.redo.click()
        d.merge_target.setCurrentIndex(d.merge_target.findData(2))
        with patch.object(QMessageBox, "exec", return_value=QMessageBox.Yes):
            d.merge_button.click()
        self.assertEqual(self.r.groups, [2])
        d.undo.click()
        self.assertEqual(self.r.groups, [1, 2])
        self.assertEqual(self.r.colours, {1: 1, 2: 2})
        self.assertEqual(self.r.names, {1: "Patty", 2: "Ana"})
        d.confirm.click()
        self.assertTrue(self.r.turns[0].confirmed)
        d._go(0)
        d.reopen.click()
        self.assertFalse(self.r.turns[0].confirmed)
        d.undo.click()
        self.assertTrue(self.r.turns[0].confirmed)
        d.undo.click()
        self.assertFalse(self.r.turns[0].confirmed)
        self.assertEqual(load_review(self.conn, self.key), self.r)

    def test_named_memory_only_uses_current_confirmations_and_can_be_cleared(self):
        self.r.learning = True
        save_review(self.conn, self.key, self.r)
        spans = clean_spans(self.r.turns)
        cache_vectors(self.conn, self.key, self.r.revision, {s: vector(1) for s in spans.values()})
        d = self.dialog()
        d._go(0)
        with patch.object(QMessageBox, "exec", return_value=QMessageBox.Yes):
            d.remember.click()
        other = ("other", 0, 0)
        def refs():
            return references(self.conn, other, "", include_remembered=True)
        self.assertEqual(refs(), {})
        d.apply.click()
        self.assertEqual(refs(), {"Pat": [vector(1)]})
        self.assertEqual(references(self.conn, other, "unrelated"), {})
        self.assertEqual(d.matches[1].target, 1)
        d.undo.click()
        self.assertFalse(d.matches)
        self.assertEqual(refs(), {})
        d.redo.click()
        d._go(1)
        d.apply.click()
        self.assertEqual(len(refs()["Pat"]), 2)
        self.assertEqual(d.matches[2].examples, 2)
        self.assertTrue(load_review(self.conn, self.key).remembered)
        path = self.root / "another.m4a"
        path.touch()
        other_key = source_key(path)
        new = SpeakerReview("fixture", [Turn(0, 4000, 1, 1, .8)])
        save_review(self.conn, other_key, new)
        cache_vectors(self.conn, other_key, new.revision, {(0, 4000): vector(1)})
        other_dialog = SpeakerDialog(self.parent, path, self.conn, other_key, new, self.rows)
        self.addCleanup(other_dialog.reject)
        self.assertEqual(other_dialog.assignment.currentData(), "Pat")
        self.assertFalse(new.turns[0].confirmed)
        d.remember.click()
        self.assertEqual(refs(), {})
        self.assertTrue(load_vectors(self.conn, self.key))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            d.learn.click()
        d.undo.click()
        self.assertFalse(self.r.learning)
        self.assertFalse(self.r.remembered)
        self.assertFalse(load_vectors(self.conn, self.key))

    def test_undo_guard_and_limit(self):
        save_review(self.conn, self.key, self.r)
        history = ReviewHistory(self.conn, self.key, self.r)
        for i in range(105):
            self.r.name(1, f"Test {i}")
            history.commit("rename")
        self.assertEqual(history.cursor, 100)
        latest = load_review(self.conn, self.key)
        other = ReviewHistory(self.conn, self.key, latest)
        history.move()
        with self.assertRaises(ValueError):
            other.move()
        self.assertEqual(latest.names[1], "Test 104")
        self.assertEqual(load_review(self.conn, self.key).names[1], "Test 103")

    def test_compare_and_resume_keeps_the_current_passage(self):
        self.r.confirm(0, 1)
        d = self.dialog()
        self.assertEqual(d._current(), 1)
        self.assertTrue(d.compare.isEnabled())
        with patch.object(d, "_start_clip") as listen:
            d.compare.click()
            listen.assert_called_once_with(0, 4000, 0, True)
        d.comparing = True
        with patch.object(d, "_play") as play:
            d._finish_clip()
            play.assert_called_once()
        self.assertEqual(d._current(), 1)
        self.assertFalse(self.r.turns[1].confirmed)
        d.assignment.setCurrentIndex(d.assignment.findData(2))
        self.assertFalse(d.compare.isEnabled())

    def test_main_transcript_corrections_without_diarization(self):
        with self.conn:
            self.conn.execute("INSERT INTO transcript_words(media_id,segment_start,start,end,word) VALUES(1,0,0,1,'wrong')")
        prefs = QSettings(str(self.root / "settings.ini"), QSettings.IniFormat)
        with patch("player.QSettings", return_value=prefs):
            w = OphanimAVPlayer(self.root / "test.sqlite3")
        self.addCleanup(w.close)
        w.show()
        for _ in range(200):
            if w.catalog_ready:
                break
            QTest.qWait(10)
        with patch.object(w, "_start_media"):
            w.speaker_key = self.key
            w._open_media_id(1, None)
        w.word_seek.setChecked(True)
        w._reset_captions()
        self.assertIn("wrong", w.transcript_view.toPlainText())
        self.assertEqual(w.transcript_view.document().blockCount(), 3)
        with patch.object(QInputDialog, "getMultiLineText", return_value=("Corrected <word>.", True)):
            w.transcript_view.anchorClicked.emit(QUrl("edit:0"))
        self.assertIn("Corrected <word>.", w.transcript_view.toPlainText())
        self.assertNotIn("wrong", w.transcript_view.toPlainText())
        self.assertEqual(w.captions.at(50), "Corrected <word>.")
        self.assertEqual(CaptionTrack(self.files()["Demo.srt"]).at(50), "Corrected <word>.")
        self.assertNotIn("Demo.speaker-turns.json", self.files())
        w._edit_transcript(redo=False)
        self.assertEqual(w.captions.at(50), self.rows[0]["text"])
        self.assertNotIn("corrected", w.captions.choices)
        w._edit_transcript(redo=True)
        self.assertEqual(w.captions.at(50), "Corrected <word>.")
        with self.conn:
            self.conn.execute("UPDATE transcript SET text='Retranscribed' WHERE start=0")
        w._reload_review()
        self.assertEqual(w.captions.at(50), "Retranscribed")
        self.assertNotIn("corrected", w.captions.choices)

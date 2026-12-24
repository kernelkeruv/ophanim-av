"""Private catalog fixtures and synthetic vectors only. No user audio or model is required."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication, QInputDialog, QMainWindow, QMessageBox

from catalog_schema import init_review
from review_bookmarks import source_key
from review_speakers import SpeakerDialog
from review_theme import CUSTOM, PRESETS, contrast, theme_colours, voice_colour
from speaker_diarization import VECTOR_SIZE
from speaker_matching import cache_vectors, clean_spans, load_vectors, references, suggest, voice_sets
from speaker_review import SpeakerReview, decode_review, load_review, save_review


def vector(*coordinates):
    values = np.zeros(VECTOR_SIZE, dtype="<f4")
    values[:len(coordinates)] = coordinates
    return values.tobytes()


def fixture(*ids):
    turns = [[i * 2500, i * 2500 + 2000, n, .7] for i, n in enumerate(ids)]
    return SpeakerReview.from_analysis({"model": "test", "turns": turns})


class MatchingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.m4a"
        self.path.touch()
        self.key = source_key(self.path)
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        init_review(self.conn)

    def test_legacy_groups_keep_ids_names_and_estimates_during_renumber(self):
        r = fixture(1, 2, 3, 4, 1, 4)
        r.name(4, "Fourth")
        r.confirm(3, 4)
        save_review(self.conn, self.key, r)
        payload = json.loads(self.conn.execute("SELECT review_json FROM review_speakers").fetchone()[0])
        del payload["voice_set"], payload["learning"], payload["colours"]
        r = decode_review(json.dumps(payload), 1)
        self.assertTrue(r.learning)
        self.assertFalse(r.voice_set)
        r.merge(2, 4)
        self.assertEqual(r.labels, {1: "Speaker 1", 3: "Speaker 2", 4: "Speaker 3 · Fourth"})
        self.assertEqual(r.colours, {1: 1, 3: 3, 4: 4})
        self.assertEqual((r.turns[1].speaker, r.turns[1].suggested), (4, 2))
        self.assertFalse(r.turns[1].confirmed)
        self.assertTrue(r.turns[3].confirmed)
        r.merge(4, 1)
        self.assertEqual(r.labels, {1: "Speaker 1 · Fourth", 3: "Speaker 2"})
        r.confirm(2, 1)
        r.confirm(1, -1, "Another")
        self.assertEqual(r.label(r.turns[1].speaker), "Speaker 2 · Another")
        save_review(self.conn, self.key, r)
        self.assertEqual(r, load_review(self.conn, self.key))

    def test_only_isolated_speech_is_used_and_splits_discard_stale_samples(self):
        r = SpeakerReview.from_analysis({"model": "test", "turns": [
            [0, 5500, 1, .9], [300, 1800, 2, .8], [2000, 3200, 3, .2],
            [6000, 7000, 4, .2], [7000, 19000, 1, .8]]})
        self.assertEqual(clean_spans(r.turns), {0: (3200, 5500), 4: (9000, 17000)})
        r.confirm(0, 1)
        r.split(0, 4200)
        self.assertNotIn((3200, 5500), clean_spans(r.turns).values())

    def test_feedback_changes_suggestions_without_overwriting_decisions(self):
        r = fixture(1, 2, 3, 4, 1, 2)
        spans = clean_spans(r.turns)
        vectors = dict(zip(spans.values(), [vector(1), vector(0, 1), vector(.9, .1), vector(1, 1),
                                             vector(0), vector(float("nan"))]))
        self.assertEqual(suggest(r, spans, vectors, {}), ({}, 0))
        r.confirm(0, 1)
        r.confirm(1, 2)
        matches, count = suggest(r, spans, vectors, {})
        self.assertEqual(count, 2)
        self.assertEqual(set(matches), {2})  # no ambiguous, silent, invalid or confirmed passages
        self.assertEqual(matches[2].target, 1)
        self.assertEqual((r.turns[2].speaker, r.turns[2].suggested), (3, 3))
        r.confirm(0, 2)
        matches, count = suggest(r, spans, vectors, {})
        self.assertEqual(matches[2].target, 2)
        self.assertEqual(matches[2].examples, 2)
        r.confirm(0, 0)
        self.assertNotIn(2, suggest(r, spans, vectors, {})[0])
        r.confirm(0, 1)
        r.merge(1, 2)
        self.assertEqual(suggest(r, spans, vectors, {})[0][2].target, 2)

    def test_voice_set_requires_opt_in_confirmations_and_matching_file(self):
        r = fixture(1, 2, 3)
        r.voice_set = "Interview"
        r.name(1, "Example")
        r.name(2, "Not confirmed")
        r.confirm(0, 1)
        r.confirm(2, 3)  # unnamed
        save_review(self.conn, self.key, r)
        vectors = {span: vector(1) for span in clean_spans(r.turns).values()}
        cache_vectors(self.conn, self.key, r.revision, vectors)
        self.assertEqual(voice_sets(self.conn), ["Interview"])
        self.assertEqual(references(self.conn, self.key, "Interview"), {})
        other_key = ("different", 1, 2)
        for scope in ("", "Unrelated"):
            self.assertEqual(references(self.conn, other_key, scope), {})
        shared = references(self.conn, other_key, "Interview")
        self.assertEqual(shared, {"Example": [vector(1)]})
        other = fixture(1, 2)
        spans = clean_spans(other.turns)
        self.assertEqual(suggest(other, spans, vectors, shared), ({}, 0))
        other.voice_set = "Interview"
        self.assertEqual(suggest(other, spans, vectors, shared)[0][0].target, "Example")
        other.name(2, "example")
        self.assertEqual(suggest(other, spans, vectors, shared)[0][0].target, 2)
        other.name(1, "Example")
        self.assertEqual(suggest(other, spans, vectors, shared), ({}, 0))
        self.path.write_bytes(b"changed")
        self.assertEqual(references(self.conn, other_key, "Interview"), {})

    def test_cache_cannot_resurrect_after_learning_disabled(self):
        r = fixture(1)
        save_review(self.conn, self.key, r)
        vectors = {(0, 2000): vector(1)}
        cache_vectors(self.conn, self.key, 1, vectors)
        self.assertEqual(load_vectors(self.conn, self.key), vectors)
        r.learning = False
        save_review(self.conn, self.key, r)
        for revision in (1, 2):
            cache_vectors(self.conn, self.key, revision, vectors)
            self.assertEqual(load_vectors(self.conn, self.key), {})

    def test_speaker_colours_distinct_and_legible(self):
        for key in (*PRESETS, *CUSTOM):
            theme = theme_colours(key)
            colours = {voice_colour(n, theme) for n in range(1, 101)}
            self.assertEqual(len(colours), 100)
            for colour in colours:
                for bg in ("base", "alternate"):
                    self.assertGreaterEqual(contrast(colour, theme[bg]), 4.5)

    def dialog(self, review):
        parent = QMainWindow()
        parent.theme = theme_colours("dark")
        self.addCleanup(parent.close)
        for obj, attr in ((QMediaPlayer, "setSource"), (SpeakerDialog, "_play")):
            mock = patch.object(obj, attr)
            mock.start()
            self.addCleanup(mock.stop)
        d = SpeakerDialog(parent, self.path, self.conn, self.key, review, [])
        self.addCleanup(d.reject)
        d.show()
        self.app.processEvents()
        self.assertIsNone(d.job)
        return d

    def test_gui_merge_colours_and_filtered_passage_numbers(self):
        r = fixture(1, 2, 3, 4, 4)
        r.name(1, "First")
        r.confirm(3, 4)
        save_review(self.conn, self.key, r)
        cache_vectors(self.conn, self.key, 1, {s: vector(1) for s in clean_spans(r.turns).values()})
        d = self.dialog(r)
        d._go(3)
        d.merge_target.setCurrentIndex(d.merge_target.findData(1))
        with patch.object(QMessageBox, "exec", return_value=QMessageBox.Yes):
            d.merge_button.click()
        self.assertEqual(d.group.count(), 3)
        self.assertEqual(d.merge_target.count(), 2)
        self.assertEqual([d.group.itemText(i) for i in range(3)], ["Speaker 1 · First", "Speaker 2", "Speaker 3"])
        self.assertFalse(d.group.itemIcon(0).isNull())
        self.assertEqual(d.model.index(3, 2).data(Qt.ForegroundRole), d.model.index(0, 5).data(Qt.ForegroundRole))
        self.assertNotEqual(d.model.index(3, 2).data(Qt.ForegroundRole), d.model.index(2, 5).data(Qt.ForegroundRole))
        d.mode.setCurrentIndex(3)
        d._filter()
        self.assertEqual(d.model.rowCount(), 1)
        self.assertEqual(d.model.index(0, 0).data(), "4")
        with patch.object(QInputDialog, "getInt", return_value=(5, True)):
            d._jump()
        self.assertEqual(d.mode.currentIndex(), 0)
        self.assertEqual(d._current(), 4)
        d.mode.setCurrentIndex(4)
        d._filter()
        d._go(1)
        self.assertEqual(d.assignment.currentData(), 1)
        d.confirm.click()
        saved = load_review(self.conn, self.key)
        self.assertTrue(saved.turns[1].confirmed)
        self.assertEqual(saved.turns[1].speaker, 1)
        self.assertNotIn(1, d.model.indices)
        self.assertEqual(d._current(), 2)
        d.mode.setCurrentIndex(5)
        d._filter()
        self.assertEqual(d.model.indices, [2])
        d.mode.setCurrentIndex(3)
        d._filter()
        d._go(1)
        d.reopen.click()
        self.assertFalse(load_review(self.conn, self.key).turns[1].confirmed)
        self.assertEqual(d.matches[1].examples, 1)
        d._select_example(1)
        first = d._current()
        d._another()
        self.assertNotEqual(first, d._current())

    def test_join_voice_set_new_named_match_requires_a_confirmation(self):
        source = self.path.with_name("reference.m4a")
        source.touch()
        key = source_key(source)
        ref = fixture(1)
        ref.name(1, "Example")
        ref.confirm(0, 1)
        ref.voice_set = "Interview"
        save_review(self.conn, key, ref)
        cache_vectors(self.conn, key, 1, {(0, 2000): vector(1)})
        r = fixture(1, 1, 1)
        save_review(self.conn, self.key, r)
        cache_vectors(self.conn, self.key, 1, {s: vector(1) for s in clean_spans(r.turns).values()})
        d = self.dialog(r)
        self.assertFalse(d.matches)
        with patch.object(QInputDialog, "getItem", return_value=("Interview", True)):
            d.set_button.click()
        self.assertEqual(d.assignment.currentData(), "Example")
        self.assertEqual(r.groups, [1])
        self.assertFalse(r.names)
        d.confirm.click()
        self.assertEqual(r.names, {2: "Example"})
        self.assertEqual(d.assignment.currentData(), 2)
        self.assertEqual(d.matches[1].examples, 2)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            d.learn.click()
        self.assertFalse(d.matches)
        self.assertFalse(load_vectors(self.conn, self.key))
        self.assertTrue(load_vectors(self.conn, key))
        saved = load_review(self.conn, self.key)
        self.assertFalse(saved.voice_set)
        self.assertTrue(saved.turns[0].confirmed)
        self.assertFalse(saved.learning)

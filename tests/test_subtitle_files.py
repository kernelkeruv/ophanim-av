"""Offline subtitle export tests. Use a private temporary catalog for every recording."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from PySide6.QtCore import QSettings
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox

from catalog_schema import init_db, init_review
from ophanim_av import write_subtitles
from player import OphanimAVPlayer, OUTPUT_ROLE
from review_bookmarks import source_key
from review_captions import CaptionTrack
from review_speakers import SpeakerDialog
from speaker_review import SpeakerReview, Turn, save_review
from subtitle_files import SubtitleFiles, choose_destination, extract_embedded, open_local, write_new


class SubtitleFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.analysis = self.root / "analysis"
        self.analysis.mkdir()
        self.source = self.root / "Sample 'one'.mkv"
        self.source.write_bytes(b"test fixture")
        self.db = init_db(self.root / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        init_review(self.db)
        self.key = source_key(self.source)
        self.rows = [dict(start=.1, end=1.019, text="First.\nSecond."),
                     dict(start=1.1, end=3.5, text="Grüße!"), dict(start=3.5, end=4.0, text="[noise]")]
        with self.db:
            self.db.execute("""INSERT INTO media(id,source_path,sha256,size_bytes,mtime_ns,media_type,work_dir,indexed_at)
                               VALUES(1,?,'test',?,?,'video',?,'test')""", (*self.key, str(self.analysis)))
            self.db.executemany("INSERT INTO transcript(media_id,start,end,text) VALUES(1,:start,:end,:text)", self.rows)
        self.review = SpeakerReview("fixture", [Turn(100, 1019, 1, 1, .9), Turn(1100, 3500, 2, 2, .6),
                                              Turn(2100, 2911, 3, 3, .5)], learning=False)
        self.review.name(1, "Zoë & Lee")
        self.review.name(2, "Duplicate")
        self.review.merge(2, 1)
        self.review.confirm(0, 1)
        self.review.confirm(self.review.split(0, 710), 3)
        save_review(self.db, self.key, self.review)

    def files(self, **kwargs):
        files = SubtitleFiles(self.db, self.root, self.source, 1, self.analysis, **kwargs)
        self.assertEqual(files.errors, [])
        return files

    def test_reviewed_transcript_split_overlap_and_rename(self):
        write_subtitles(self.analysis, self.rows)
        originals = {p: p.read_bytes() for p in self.analysis.iterdir()}
        files = self.files()
        by_name = {item.path.name: item.path for item in files.items}
        self.assertEqual(files.items[0].title, "Speaker-labelled transcript")
        txt = by_name["Sample 'one'.txt"]
        self.assertEqual(files.items[0].suggested_name, txt.name)
        self.assertEqual(by_name["Sample 'one'.original.txt"].read_bytes(), originals[self.analysis / "transcript.txt"])
        self.assertEqual(by_name["Sample 'one'.json"].read_bytes(), originals[self.analysis / "transcript.json"])
        before = txt.read_text()
        self.assertIn("[00:00:00.100 – 00:00:01.019] [Zoë & Lee · confirmed / Speaker 2 · confirmed]", before)
        self.assertIn("Zoë & Lee · suggested / Speaker 2 · suggested", before)
        self.assertNotIn("Duplicate", before)
        self.assertEqual(before.count("First."), 1)
        self.assertIn("04.000] [noise]", before)
        for ext in ("srt", "vtt"):
            path = by_name["Sample 'one'." + ext]
            cues = CaptionTrack(path).cues
            self.assertEqual(path.parent, txt.parent)
            self.assertEqual(len(cues), 3)
            self.assertEqual(cues[0][:2], (100, 1019))
            self.assertIn("Zoë & Lee · confirmed", cues[0][2])
            self.assertEqual(cues[2][2], "[noise]")
        turns = json.loads(by_name["Sample 'one'.speaker-turns.json"].read_text())["turns"]
        self.assertEqual((turns[0]["end_ms"], turns[1]["start_ms"]), (710, 710))
        self.assertEqual(turns[1]["speaker"], "Speaker 2")
        self.assertFalse(turns[2]["confirmed"])
        self.assertEqual(self.files().items[0].path, txt)
        self.review.name(1, "Renamed")
        save_review(self.db, self.key, self.review)
        self.assertIn("Renamed · confirmed", self.files().items[0].path.read_text())
        self.assertEqual(txt.read_text(), before)
        self.assertEqual(originals, {p: p.read_bytes() for p in self.analysis.iterdir()})

    def test_catalog_only_export_reopens_and_cannot_replace_source(self):
        files = self.files()
        self.assertIn("Catalog captions · SRT", [f.title for f in files.items])
        out = files.items[0]
        destination = self.root / "Chosen file.txt"
        with (patch.object(QFileDialog, "getSaveFileName", side_effect=[(str(out.path), ""),
                                                                       (str(destination.with_suffix("")), "")]),
              patch.object(QMessageBox, "information") as info, patch.object(QMessageBox, "exec", return_value=0)):
            self.assertEqual(files.export(None, out), destination)
            info.assert_called_once()
        self.assertEqual(destination.read_bytes(), out.path.read_bytes())
        self.assertIn(destination, [f.path for f in self.files().items])
        with self.assertRaises(FileExistsError):
            write_new(destination, b"replaced")
        with patch.object(QFileDialog, "getSaveFileName", return_value=("", "")):
            self.assertIsNone(files.export(None, out))
        destination.write_bytes(b"unrelated file")
        self.assertNotIn(destination, [f.path for f in self.files().items])
        self.source.write_bytes(b"replacement")
        changed = SubtitleFiles(self.db, self.root, self.source, 1, self.analysis, expected_key=self.key)
        self.assertIsNone(changed.key)
        self.assertTrue(changed.errors)
        self.assertFalse(any("Speaker" in f.title for f in changed.items))

    def test_recording_names_keep_dots_and_old_snapshot_paths(self):
        other = self.root / "Interview.Été.02.m4a"
        other.touch()
        key = source_key(other)
        self.review.revision = 0
        save_review(self.db, key, self.review)
        self.source = other
        files = self.files()
        reviewed = [item for item in files.items if item.title.startswith("Speaker-labelled ")]
        self.assertEqual({item.path.name for item in reviewed},
                         {"Interview.Été.02.txt", "Interview.Été.02.srt", "Interview.Été.02.vtt"})
        # Simulate a folder from the previous version and confirm reopening it is additive.
        previous = {}
        digest = hashlib.sha256()
        for item in reviewed:
            self.assertEqual(item.suggested_name, item.path.name)
            old = item.path.with_name("transcript.speakers" + item.path.suffix)
            item.path.rename(old)
            previous[old] = old.read_bytes()
            digest.update(old.name.encode())
            digest.update(hashlib.sha256(previous[old]).digest())
        self.assertEqual(reviewed[0].path.parent.name, digest.hexdigest()[:24])
        self.assertEqual(self.files().items, files.items)
        for item, (old, data) in zip(reviewed, previous.items()):
            self.assertEqual(old.read_bytes(), data)
            self.assertEqual(item.path.read_bytes(), data)

    def test_plain_transcripts_and_repeat_export(self):
        with self.db:
            self.db.execute("DELETE FROM review_speakers")
        write_subtitles(self.analysis, self.rows)
        files = self.files()
        for ext in (".txt", ".srt", ".vtt"):
            item = next(f for f in files.items if f.path.suffix == ext)
            self.assertEqual(item.path.name, self.source.stem + ext)
            self.assertEqual(item.suggested_name, item.path.name)
            self.assertEqual(item.path.read_bytes(), (self.analysis / ("transcript" + ext)).read_bytes())
        files.destination.mkdir()
        name = "Sample 'one'.srt"
        (files.destination / name).write_text("keep")
        with patch.object(QFileDialog, "getSaveFileName", return_value=("", "")) as dialog:
            self.assertIsNone(choose_destination(None, files.destination, name))
            self.assertEqual(Path(dialog.call_args.args[2]).name, "Sample 'one' (2).srt")
        self.assertEqual((files.destination / name).read_text(), "keep")

    def test_long_unicode_stem_leaves_room_for_qualifiers(self):
        self.source = self.root / ("é" * 125 + ".m4a")
        self.source.touch()
        self.review.revision = 0
        save_review(self.db, source_key(self.source), self.review)
        write_subtitles(self.analysis, self.rows)
        files = self.files()
        self.assertTrue(all(len(f.path.name.encode("utf-8")) <= 255 for f in files.items))
        self.assertIn(self.source.with_suffix(".srt").name, {f.path.name for f in files.items})
        self.assertTrue(any(f.path.name.endswith(".original.srt") for f in files.items))

    def test_translated_bilingual_sidecar_loaded_and_stale_files(self):
        write_subtitles(self.analysis, self.rows)
        original = self.analysis / "transcript.srt"
        write_subtitles(self.analysis, [dict(start=.25, end=1.5, text="Zwei.")], "translation.de")
        (self.analysis / "translation.de.meta.json").write_text(json.dumps({
            "source_srt_sha256": hashlib.sha256(original.read_bytes()).hexdigest(), "target": "de"}))
        loaded = self.root / "Loaded.srt"
        loaded.write_bytes(original.read_bytes())
        sidecar = self.source.with_suffix(".vtt")
        sidecar.write_bytes((self.analysis / "transcript.vtt").read_bytes())
        paths = {f.path.name: f.path for f in self.files(external=[loaded]).items}
        self.assertIn(loaded, paths.values())
        self.assertIn(sidecar, paths.values())
        self.assertIn("Sample 'one'.translation.de.vtt", paths)
        self.assertIn("Zwei.", paths["Sample 'one'.translation.de.speakers.txt"].read_text())
        self.assertEqual(CaptionTrack(paths["Sample 'one'.both.de.srt"]).at(300), "First.\nSecond.\nZwei.")
        original.write_text("1\n00:00:00,000 --> 00:00:01,020\nEdited.\n")
        self.assertFalse(any("translation.de" in f.path.name or "both.de" in f.path.name for f in self.files().items))
        unindexed = SubtitleFiles(self.db, self.root, self.source, None, None, external=[loaded])
        self.assertIn(loaded, [f.path for f in unindexed.items])
        self.assertIn(sidecar, [f.path for f in unindexed.items])

    def test_original_machine_labels_are_suggestions(self):
        with self.db:
            self.db.execute("DELETE FROM review_speakers")
            self.db.execute("UPDATE transcript SET speaker='Voice A' WHERE start=0.1")
        text = self.files().items[0].path.read_text()
        self.assertIn("Voice A · suggested", text)
        self.assertIn("[Unassigned] Grüße!", text)
        self.assertNotIn("confirmed", text)

    def test_unreadable_cues_do_not_hide_the_saved_transcript(self):
        bad = self.analysis / "transcript.srt"
        bad.write_text("No timestamps")
        files = self.files()
        self.assertIn("First.", files.items[0].path.read_text())
        self.assertEqual(bad.read_text(), "No timestamps")
        reviewed = next(f for f in files.items if f.path.name == "Sample 'one'.srt")
        self.assertEqual(self.files(external=[reviewed.path]).items, files.items)

    def test_show_in_folder_and_open_use_the_selected_file(self):
        target = self.files().items[0].path
        with (patch("subtitle_files.sys.platform", "linux"), patch("subtitle_files.which", return_value="/bin/dolphin"),
              patch("subtitle_files.QProcess.startDetached", return_value=(True, 123)) as start,
              patch("subtitle_files.QDesktopServices.openUrl", return_value=True) as open_url):
            open_local(None, target, reveal=True)
            start.assert_called_once_with("dolphin", ["--new-window", "--select", str(target)])
            open_url.assert_not_called()
            open_local(None, target)
            self.assertEqual(open_url.call_args.args[0].toLocalFile(), str(target))
            start.return_value = (False, 0)
            open_local(None, target, reveal=True)
            self.assertEqual(open_url.call_args.args[0].toLocalFile(), str(target.parent))

    def test_player_files_review_dialog_and_right_clicked_recording(self):
        prefs = QSettings(str(self.root / "test.ini"), QSettings.IniFormat)
        with patch("player.QSettings", return_value=prefs):
            window = OphanimAVPlayer(self.root / "catalog.sqlite3")
        self.addCleanup(window.close)
        window.show()
        for _ in range(200):
            if window.catalog_ready:
                break
            QTest.qWait(10)
        self.assertTrue(window.catalog_ready)
        with patch.object(window.video_transport, "open"), patch.object(window.video_transport, "play"):
            window._open_media_id(1, None)
        window.details.setCurrentIndex(2)
        output = window.output_list.item(0).data(OUTPUT_ROLE)
        self.assertEqual(output.title, "Speaker-labelled transcript")
        self.assertIn("Sample 'one'.txt", window.output_list.item(0).text())
        self.assertEqual(window.output_path.text(), str(output.path))
        with patch("player.open_local") as open_file:
            window.reveal_button.click()
            open_file.assert_called_once_with(window, output.path, reveal=True)
        self.assertTrue(window.export_button.isEnabled())
        target = self.root / "Saved.txt"
        with (patch.object(QFileDialog, "getSaveFileName", return_value=(str(target), "")),
              patch.object(QMessageBox, "exec", return_value=0)):
            window.export_button.click()
        self.assertEqual(target.read_bytes(), output.path.read_bytes())
        self.assertTrue(any("Saved.txt" in window.output_list.item(i).text() for i in range(window.output_list.count())))
        files = window.captions.file_menu
        self.assertIn(files.menuAction(), window.captions.menu.actions())
        files.aboutToShow.emit()
        first = files.actions()[0]
        self.assertEqual(first.text(), output.title)
        with patch("subtitle_files.open_local") as open_file:
            first.menu().actions()[1].trigger()
            open_file.assert_called_once_with(window, output.path, reveal=True)
        with patch.object(QMediaPlayer, "setSource"), patch.object(SpeakerDialog, "_play"):
            dialog = SpeakerDialog(window, self.source, window.conn, self.key, self.review, self.rows)
            dialog.show()
            dialog.name.setText("Changed")
            with patch.object(QMessageBox, "information") as notice:
                dialog.files.click()
                notice.assert_called_once()
            dialog._name_next()
            with patch.object(window, "_caption_context_menu") as menu:
                dialog.files.click()
                menu.assert_called_once()
            dialog.reject()
        window.details.setCurrentIndex(0)
        window.details.setCurrentIndex(2)
        self.assertIn("Changed · confirmed", window.output_list.item(0).data(OUTPUT_ROLE).path.read_text())
        other = self.root / "Second.mkv"
        other.touch()
        sidecar = other.with_suffix(".srt")
        sidecar.write_text("1\n00:00:00,100 --> 00:00:00,900\nOther\n")
        menu = QMenu(window)
        window._subtitle_menu(menu, row=SimpleNamespace(path=str(other), media_id=None))
        self.assertEqual([a.text() for a in menu.actions()], ["Sidecar · SRT captions"])
        self.assertEqual(menu.actions()[0].toolTip(), str(sidecar))
        self.assertEqual(window.current_path, self.source)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required to create and extract subtitle tracks")
    def test_each_embedded_track(self):
        paths = []
        for i in range(2):
            path = self.root / f"sample{i}.srt"
            path.write_text(f"1\n00:00:00,100 --> 00:00:00,900\nTrack {i}\n")
            paths.append(str(path))
        video = self.root / "embedded.mkv"
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x64:d=1",
                        "-i", paths[0], "-i", paths[1], "-map", "0:v", "-map", "1:s", "-map", "2:s",
                        "-c:v", "ffv1", "-c:s", "srt", str(video)], check=True)
        for i in range(2):
            self.assertIn(f"Track {i}", extract_embedded(None, video, i).decode())

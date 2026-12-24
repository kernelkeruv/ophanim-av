"""Offline regression checks using only temporary catalogs and a mock recognizer."""
import hashlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from PySide6.QtWidgets import QApplication

from catalog_schema import init_db, init_review
from ophanim_av import index_one, transcribe, write_subtitles
from review_captions import CaptionControls, CaptionTrack
from review_languages import LanguageOptions, language_name
from speech_languages import WHISPER_CODES, language_metadata


class LanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "example.mp4"
        self.source.write_bytes(b"test fixture")
        self.db = init_db(self.root / "catalog.sqlite3")
        self.addCleanup(self.db.close)
        init_review(self.db)
        self.digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.segments = [{"text": "First.", "start": .4, "end": 1.8},
                         {"text": "Second.", "start": 2.1, "end": 3.2}]

    def existing(self):
        with self.db:
            self.db.execute("""INSERT INTO media(id,source_path,sha256,size_bytes,mtime_ns,
                media_type,work_dir,indexed_at,status) VALUES(1,?,?,12,0,'video',?,'test','complete')""",
                            (str(self.source), self.digest, str(self.root)))
            self.db.executemany("INSERT INTO transcript(media_id,start,end,text) VALUES (1,:start,:end,:text)",
                                self.segments)

    def test_auto_overrides_forced_english_and_mixed_rechecks(self):
        recognizer = MagicMock()
        info = SimpleNamespace(language="de", duration=3.2, language_probability=.92)
        cue = SimpleNamespace(text="Hallo", start=.5, end=1.7, words=[])
        recognizer.transcribe.return_value = ([cue], info)
        module = SimpleNamespace(WhisperModel=MagicMock(return_value=recognizer))
        with (patch.dict(os.environ, WHISPER_LANGUAGE="en"), patch.dict(sys.modules, faster_whisper=module),
              patch("ophanim_av._wav_metrics", return_value=(3.2, -22))):
            for mode in ("auto", "mixed", "de"):
                transcribe(self.source, self.root, "fixture", "cpu", "int8", language=mode)
                options = recognizer.transcribe.call_args.kwargs
                self.assertEqual(options["language"], "de" if mode == "de" else None)
                self.assertEqual(options["multilingual"], mode == "mixed")
                self.assertEqual(language_metadata(self.root)["requested_language"], mode)
            transcribe(self.source, self.root, "fixture", "cpu", "int8", language="de", task="translate")
            self.assertEqual(recognizer.transcribe.call_args.kwargs["task"], "translate")
            self.assertEqual(language_metadata(self.root)["task"], "transcribe")
            self.assertIsNone(language_metadata(self.root)["language_probability"])

    def test_language_choices_and_validation(self):
        options = LanguageOptions()
        self.assertEqual(options.source.count(), len(WHISPER_CODES) + 2)
        self.assertEqual(options.arguments(), ["--language", "auto"])
        self.assertEqual(language_name("de"), "German")
        options.target.setCurrentIndex(options.target.findData("de"))
        self.assertTrue(options.validate("de", False))
        self.assertTrue(options.validate("mixed", False))
        options.source.setCurrentIndex(options.source.findData("de"))
        options.target.setCurrentIndex(options.target.findData("en"))
        self.assertFalse(options.validate("de", False))
        self.assertEqual(options.arguments(), ["--language", "de", "--subtitle-language", "en"])
        options.close()

    def test_cc_uses_separate_times_and_rejects_stale_translation(self):
        write_subtitles(self.root, self.segments)
        srt = self.root / "transcript.srt"
        write_subtitles(self.root, [{"text": "Beide.", "start": .1, "end": 2.8}], "translation.de")
        (self.root / "translation.de.meta.json").write_text(json.dumps(
            {"source_srt_sha256": hashlib.sha256(srt.read_bytes()).hexdigest(), "target": "de"}))
        cc = CaptionControls(None)
        cc.reset(self.source, self.root, "de")
        self.assertEqual(cc.at(100), "Beide.")
        cc.select("both-de")
        self.assertEqual(cc.at(450), "First.\nBeide.")
        self.assertEqual(cc.at(1850), "Beide.")
        self.assertEqual(cc.at(2800), "Second.")
        cc.button.click()
        self.assertEqual(cc.at(2300), "")
        cc.button.click()
        self.assertEqual(cc.at(2300), "Second.\nBeide.")
        write_subtitles(self.root, self.segments[:1])
        cc.reset(self.source, self.root)
        self.assertNotIn("de", cc.choices)
        self.assertEqual(cc.at(700), "First.")
        cc.close()

    def test_translate_saved_only_without_srt_or_retranscription(self):
        self.existing()
        translation = [{**row, "text": "Beispiel."} for row in self.segments]
        with (patch("ophanim_av.translate_segments", return_value=translation),
              patch("ophanim_av.transcribe") as speech):
            index_one(self.db, self.source, self.root, "fixture", language="en",
                      translate_existing=True, subtitle_language="de")
            speech.assert_not_called()
        rows = self.db.execute("SELECT start,end,text FROM transcript ORDER BY start").fetchall()
        self.assertEqual([dict(r) for r in rows], self.segments)
        self.assertFalse((self.root / "transcript.srt").exists())
        cc = CaptionControls(None)
        cc.reset(self.source, self.root, "both-de", catalog=rows)
        self.assertEqual(cc.at(750), "First.\nBeispiel.")
        cc.reset(self.source, self.root, catalog=rows[1:])
        self.assertNotIn("de", cc.choices)
        cc.close()

    def test_sidecar_vtt_and_switch_recording(self):
        sidecar = self.source.with_suffix(".vtt")
        sidecar.write_text("WEBVTT\n\n00:01.000 --> 00:02.500 align:start\n<i>Grüße!</i>\n")
        track = CaptionTrack(sidecar)
        self.assertEqual(track.at(999), "")
        self.assertEqual(track.at(1000), "Grüße!")
        self.assertEqual(track.at(2500), "")
        cc = CaptionControls(None)
        cc.reset(self.source, None)
        self.assertEqual(cc.at(1650), "Grüße!")
        cc.reset(self.root / "other.mp4", None)
        self.assertEqual(cc.at(1650), "")
        cc.close()

    def test_failed_translation_does_not_replace_source_transcript(self):
        self.existing()
        write_subtitles(self.root, self.segments)
        before = (self.root / "transcript.srt").read_bytes()
        probe = {"streams": [{"codec_type": "audio"}], "format": {"duration": "3.2"}}
        with (patch("ophanim_av.ffprobe", return_value=probe),
              patch("ophanim_av.extract_audio", side_effect=lambda src, wav: wav.write_bytes(b"")),
              patch("ophanim_av.transcribe", return_value=(self.segments[:1], {"language":"en", "duration":3.2})),
              patch("ophanim_av.translate_segments", side_effect=ValueError("test failure")),
              self.assertRaises(ValueError)):
            index_one(self.db, self.source, self.root, "fixture", language="en", subtitle_language="de")
        self.assertEqual((self.root / "transcript.srt").read_bytes(), before)
        self.assertEqual(self.db.execute("SELECT count(*) FROM transcript").fetchone()[0], 2)

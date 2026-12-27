"""Use generated media, with no network access or model downloads."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "src")]
import analysis
from store import validate_result


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.preview = self.root / "preview.jpg"

    def analyze(self, path, stage="inspect"):
        result = analysis.analyze(path, stage)
        validate_result(result)
        self.assertNotIn(str(self.root), json.dumps(result, allow_nan=False))
        return result

    def test_oriented_photo_and_thumbnail_privacy(self):
        path = self.root / "Image.JPG"
        exif = Image.Exif()
        exif[274] = 6
        exif[306] = "2025:05:03 10:18:07"
        exif[270] = str(self.root)
        Image.new("RGB", (1200, 600), "orange").save(path, exif=exif)
        original = path.read_bytes()
        meta = self.analyze(path)["metadata"]
        self.assertEqual((meta["width"], meta["height"]), (600, 1200))
        self.assertEqual(meta["captured"], "2025-05-03T10:18:07")
        self.assertEqual(len(meta["Preview pHash"]), 16)
        analysis.make_preview(path, self.preview)
        with Image.open(self.preview) as image:
            self.assertEqual(image.size, (360, 720))
            self.assertFalse(image.getexif())
        with self.assertRaises(analysis.AnalysisError):
            analysis.make_preview(path, path)
        self.assertEqual(path.read_bytes(), original)

    def test_heic_photo(self):
        from pillow_heif import from_pillow, libheif_info
        if not libheif_info()["HEIF"]:
            self.skipTest("Generating a test HEIC requires an encoder")
        path = self.root / "phone.heic"
        from_pillow(Image.new("RGB", (160, 96), "green")).save(path)
        self.assertEqual(self.analyze(path)["metadata"]["codec"], "HEIF")
        analysis.make_preview(path, self.preview)
        with Image.open(self.preview) as photo:
            self.assertEqual(photo.format, "JPEG")
            self.assertEqual(photo.size, (160, 96))

    def sound(self):
        path = self.root / "audio.wav"
        signal = np.zeros(16000, dtype="<i2")
        signal[8000:12000] = 26000 * np.sin(np.arange(4000) * np.pi / 10)
        with wave.open(str(path), "wb") as output:
            output.setparams((1, 2, 8000, 0, "NONE", ""))
            output.writeframes(signal.tobytes())
        return path

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires FFmpeg")
    def test_audio_peak_and_mp3_playback_copy(self):
        path = self.sound()
        original = path.read_bytes()
        report = self.analyze(path)
        waveform = report["metadata"]["waveform"]
        self.assertEqual(len(waveform), 160)
        self.assertEqual(max(waveform[:80]), 0)
        self.assertEqual(max(waveform), 1)
        self.assertEqual(report["events"][0]["label"], "Loud sound")
        self.assertAlmostEqual(report["events"][0]["time"], 1, delta=.12)
        proxy = self.root / "play.mp3"
        analysis.browser_proxy(path, proxy)
        self.assertEqual(analysis._probe(proxy)[1]["codec_name"], "mp3")
        self.assertEqual(path.read_bytes(), original)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires FFmpeg")
    def test_scene_motion_and_video_playback_copy(self):
        path = self.root / "video.mov"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24:d=2",
            "-f", "lavfi", "-i", "color=white:size=320x180:rate=24:d=2",
            "-f", "lavfi", "-i", "sine=frequency=400:duration=4", "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0[v];[2:a]volume=6[a]", "-map", "[v]", "-map", "[a]",
            "-threads", "2", "-c:v", "mpeg4", "-c:a", "aac", "-metadata",
            "creation_time=2026-08-02T10:05:06Z", path], check=True, timeout=20)
        report = self.analyze(path)
        metadata = report["metadata"]
        self.assertEqual((metadata["width"], metadata["height"]), (320, 180))
        self.assertAlmostEqual(metadata["duration"], 4, delta=.1)
        self.assertIn("2026-08-02", metadata["captured"])
        self.assertEqual({e["label"] for e in report["events"]}, {"Loud sound", "Visual change"})
        context = self.analyze(path, "context")
        times = {e["label"]: e["time"] for e in context["events"]}
        self.assertIn("Motion", times)
        self.assertAlmostEqual(times["Scene change"], 2, delta=.1)
        analysis.make_preview(path, self.preview)
        with Image.open(self.preview) as image:
            self.assertEqual(image.size, (320, 180))
        proxy = self.root / "play.mp4"
        analysis.browser_proxy(path, proxy)
        video, audio, _, _ = analysis._probe(proxy)
        self.assertEqual((video["codec_name"], audio["codec_name"]), ("h264", "aac"))

    def test_reject_disguised_playlists_and_keep_previous_preview(self):
        self.sound()
        playlist = self.root / "secret.wav"
        playlist.write_text("ffconcat version 1.0\nfile 'audio.wav'\n")
        with self.assertRaises(analysis.AnalysisError) as caught:
            analysis.analyze(playlist)
        self.assertNotIn("secret", str(caught.exception))
        self.preview.write_bytes(b"unchanged")
        fake = self.root / "secret.mov"
        fake.write_text("#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\naudio.wav\n#EXT-X-ENDLIST\n")
        with self.assertRaises(analysis.AnalysisError):
            analysis.make_preview(fake, self.preview)
        self.assertEqual(self.preview.read_bytes(), b"unchanged")

    def test_missing_models_give_safe_setup_instructions(self):
        image = self.root / "photo.png"
        Image.new("RGB", (50, 50)).save(image)
        for stage, key, path in (("speech", "WHISPER_MODEL", self.sound()), ("objects", "YOLO_MODEL", image)):
            with self.subTest(stage=stage), patch.dict(os.environ, {key: str(self.root / "missing")}):
                with self.assertRaisesRegex(analysis.AnalysisError, key) as caught:
                    analysis.analyze(path, stage)
                self.assertNotIn(str(self.root), str(caught.exception))

import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import numpy as np
from PIL import Image
from pillow_heif import from_pillow, libheif_info
from PySide6.QtWidgets import QApplication

from catalog_schema import init_db
from image_fingerprint import _phash, _register_heif
from ophanim_av import object_frames, process_drop
from player import PhotoView
from studio_inspectors import image_command


class PhotoTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_missing_codec_only_affects_heif(self):
        _register_heif.cache_clear()
        with patch.dict(sys.modules, {"pillow_heif": None}):
            with self.assertRaisesRegex(ValueError, "install pillow-heif"):
                list(object_frames(self.root / "photo.heif", 1))
            png = self.root / "photo.png"
            Image.new("RGB", (30, 40)).save(png)
            self.assertEqual(next(object_frames(png, 1))[1].size, (30, 40))

    def test_phash_matches_opencv_contrib(self):
        gray = np.arange(131 * 273, dtype=np.uint8).reshape(131, 273)
        self.assertEqual(_phash(gray), "4338e2b9c3f9a229")

    @unittest.skipUnless(libheif_info()["HEIF"], "Test photo needs an HEVC encoder")
    def test_original_photo_in_player_inspector_and_object_analysis(self):
        app = QApplication.instance() or QApplication([])
        path = self.root / "photo.HEIC"
        exif = Image.Exif()
        exif[274] = 6  # The encoder sets a 90° container rotation.
        from_pillow(Image.new("RGB", (64, 96), "red")).save(path, exif=exif.tobytes())
        original = path.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        view = PhotoView()
        self.addCleanup(view.close)
        view.load(path)
        self.assertEqual(view.picture.size().toTuple(), (96, 64))
        report = subprocess.run(image_command(path), capture_output=True, text=True, check=True)
        self.assertIn(digest, report.stdout)
        self.assertIn("pHash", report.stdout)

        db = init_db(self.root / "catalog.sqlite3")
        self.addCleanup(db.close)
        model, result = Mock(), Mock()
        model.predict.return_value = [result]
        result.plot.return_value = np.zeros((64, 96, 3), dtype=np.uint8)
        result.boxes.data.tolist.return_value = []
        weights = self.root / "model"
        weights.write_bytes(b"test")
        args = SimpleNamespace(analysis=["objects", "speech"], object_model="test", object_stride=1)
        with patch("ophanim_av.local_detector", return_value=(model, weights)):
            self.assertEqual(process_drop(db, [path], self.root, args), 0)
        frame = model.predict.call_args.args[0]
        self.assertEqual((frame.mode, frame.size), ("RGB", (96, 64)))
        row = db.execute("SELECT media_type, sha256, work_dir FROM media").fetchone()
        self.assertEqual((row["media_type"], row["sha256"]), ("image", digest))
        self.assertTrue((Path(row["work_dir"]) / "detected-image.jpg").is_file())
        self.assertEqual(path.read_bytes(), original)

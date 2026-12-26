import io
import json
import stat
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from cloud_exports import archive_media, takeout_mtime_ns
from cloud_media import ImportCancelled


def metadata(stamp):
    return json.dumps({"photoTakenTime": {"timestamp": stamp}})


class CloudExportTests(unittest.TestCase):
    def archive(self, entries):
        data = io.BytesIO()
        with ZipFile(data, "w", ZIP_DEFLATED) as writer:
            for name, content in entries:
                writer.writestr(name, content)
        archive = ZipFile(data)
        self.addCleanup(archive.close)
        return archive

    def test_takeout_and_live_photo_streams_keep_their_own_times(self):
        photo = "Takeout/Google Photos/Album/IMG_001.HEIC"
        video = "iCloud Photos/Album\u202f1/IMG_001.MOV"
        archive = self.archive([(photo, b"photo"), (photo + ".supplemental-metadata.json", metadata("1650000000")),
                                (video, b"movie"), (video + ".json", metadata(0)), ("other.pdf", b"")])
        items = list(archive_media(archive, lambda: False))
        self.assertEqual([item.relative for item in items], [photo, video])
        self.assertEqual([item.mtime_ns for item in items], [1650000000 * 10**9, 0])
        for item, content in zip(items, (b"photo", b"movie")):
            self.assertEqual(item.size, len(content))
            with item.open_stream() as stream:
                self.assertEqual(stream.read(), content)

    def test_unsafe_or_unrelated_entries_are_never_opened(self):
        link = ZipInfo("link.jpg")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        names = [link, "/root.jpg", "../escape.wav", "dir/../escape.jpg", "C:/bad.mp4",
                 r"..\bad.jpg", "__MACOSX/album/photo.jpg", "album/._photo.jpg", "folder.jpg/",
                 "encrypted.mp4", "inside.zip", "recording.flac"]
        archive = self.archive([(name, b"example") for name in names])
        archive.getinfo("encrypted.mp4").flag_bits |= 1
        self.assertEqual([item.relative for item in archive_media(archive, lambda: False)], ["recording.flac"])
        with self.assertRaises(ImportCancelled):
            next(archive_media(archive, lambda: True))

    def test_invalid_sidecars_fall_back_to_local_zip_time(self):
        date = datetime(2020, 5, 3, 10, 20)
        for content in ("[", metadata(True), metadata(10**12), metadata(42) + " " * 300_000):
            with self.subTest(length=len(content)):
                archive = self.archive([(ZipInfo("clip.mp4", date.timetuple()[:6]), b"clip"),
                                        ("clip.mp4.json", content)])
                item = next(archive_media(archive, lambda: False))
                self.assertEqual(item.mtime_ns, int(date.timestamp()) * 10**9)
                archive.getinfo("clip.mp4").date_time = (2020, 0, 0, 0, 0, 0)
                self.assertIsNone(next(archive_media(archive, lambda: False)).mtime_ns)

    def test_extracted_sidecar_is_optional_and_bounded(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "photo.jpg"
            path.write_bytes(b"photo")
            self.assertIsNone(takeout_mtime_ns(path))
            legacy = path.with_suffix(".jpg.json")
            legacy.write_text(metadata("12"))
            self.assertEqual(takeout_mtime_ns(path), 12 * 10**9)
            modern = path.with_suffix(".jpg.supplemental-metadata.json")
            modern.write_text(metadata("34"))
            self.assertEqual(takeout_mtime_ns(path), 34 * 10**9)
            modern.write_text(metadata("34") + " " * 300_000)
            legacy.write_text("null")
            self.assertIsNone(takeout_mtime_ns(path))

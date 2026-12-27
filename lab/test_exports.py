"""Bounded archive imports against a temporary Lab, without provider credentials."""
import hashlib
import io
import stat
import struct
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "src")]
import exports
from cloud_media import MediaItem
from store import MAX_FILE, Problem, Store


def packed(entries, compression=ZIP_STORED):
    stream = io.BytesIO()
    with ZipFile(stream, "w", compression=compression) as archive:
        archive.comment = b"Cloud export"
        for name, data in entries:
            archive.writestr(name, data)
    return stream.getvalue()


class ZipTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name))
        self.case_id = self.store.create_case("Archive")

    def submit(self, data, size=None, opener=None):
        item = MediaItem("Exports/Takeout.ZIP", len(data) if size is None else size, None,
                         opener or (lambda: io.BytesIO(data)))
        return exports.import_zip(self.store, self.case_id, item, "Drive")

    def test_originals_only_and_provenance_for_duplicates(self):
        link = ZipInfo("shortcut.jpg")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        member = "Takeout/Google Photos/Album/phone.HEIC"
        data = packed([(member, b"photo"), (member + ".json", b"{}"), ("album/live.MOV", b"movie"),
                       ("other/copy.jpg", b"photo"), ("../outside.jpg", b"bad"), (link, b"link"),
                       ("package.photoslibrary/original.jpg", b"hidden"), ("nested.zip", b"ignored")], ZIP_DEFLATED)
        result = self.submit(data)
        self.assertEqual(result, dict(id=result["id"], added=2, duplicates=1, failed=0))
        self.assertEqual(self.store.get(result["id"])["name"], "phone.HEIC")
        state = self.store.snapshot(self.case_id, manifest=True)
        self.assertEqual(len(state["jobs"]), 2)
        photo = next(e for e in state["evidence"] if e["id"] == result["id"])
        self.assertEqual(photo["provenance"][0]["details"],
                         dict(archive="Exports/Takeout.ZIP", archive_sha256=hashlib.sha256(data).hexdigest(),
                              member=member))
        self.assertEqual(photo["provenance"][1]["details"]["member"], "other/copy.jpg")
        self.assertEqual(sorted(p.read_bytes() for p in self.store.originals.iterdir()), [b"movie", b"photo"])
        self.assertEqual(self.submit(data), dict(id=result["id"], added=0, duplicates=3, failed=0))

    def test_member_corruption_and_empty_files_do_not_publish(self):
        data = packed([("bad.mp4", b"broken"), ("empty.jpg", b""), ("safe.mp4", b"movie")])
        result = self.submit(data.replace(b"broken", b"damage"))
        self.assertEqual(result, dict(id=result["id"], added=1, duplicates=0, failed=2))
        self.assertEqual(self.store.get(result["id"])["name"], "safe.mp4")
        self.assertEqual([p.read_bytes() for p in self.store.originals.iterdir()], [b"movie"])

    def test_advertised_size_and_late_provider_failure(self):
        data = packed([("photo.jpg", b"safe")])
        opener = Mock()
        for size in (0, -1, True, MAX_FILE + 1):
            with self.assertRaises(Problem):
                self.submit(data, size, opener)
        opener.assert_not_called()
        for size in (len(data) - 1, len(data) + 1):
            with self.assertRaises(Problem):
                self.submit(data, size)

        @contextmanager
        def fail():
            yield io.BytesIO(data)
            raise OSError("sensitive detail")

        with self.assertRaises(Problem) as caught:
            self.submit(data, opener=fail)
        self.assertNotIn("sensitive", str(caught.exception))
        self.assertFalse(list(self.store.originals.iterdir()))

    def test_directory_preflight_runs_before_zipfile(self):
        data = packed([("a.jpg", b"a"), ("b.jpg", b"b")])
        forged = bytearray(data)
        struct.pack_into("<HH", forged, forged.rfind(b"PK\x05\x06") + 8, 1, 1)
        with patch("exports.ZipFile") as reader:
            with patch.object(exports, "MAX_ENTRIES", 1), self.assertRaises(Problem):
                self.submit(data)
            with patch.object(exports, "MAX_DIRECTORY", 50), self.assertRaises(Problem):
                self.submit(data)
            with self.assertRaises(Problem):
                self.submit(forged)
            reader.assert_not_called()

    def test_invalid_empty_and_over_budget_exports_are_rejected_atomically(self):
        for data in (b"garbage", packed([]), packed([("notes.json", b"{}")]), packed([("empty.wav", b"")]),
                     packed([("safe.mp4", b"good"), ("huge.mp4", b"0" * 100000)], ZIP_DEFLATED),
                     packed([(f"{i}.jpg", b"photo") for i in range(201)])):
            with self.assertRaises(Problem):
                self.submit(data)
        data = packed([("a.jpg", b"a" * 1500), ("b.jpg", b"b" * 1500)], ZIP_DEFLATED)
        with patch.object(exports, "MAX_FILE", 2048), self.assertRaises(Problem):
            self.submit(data)
        self.assertFalse(list(self.store.originals.iterdir()))

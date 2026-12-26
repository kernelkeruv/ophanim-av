"""Read-only import tests, with no provider accounts or network access."""
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from catalog_schema import init_db, init_review
from cloud_media import ImportCancelled, import_media
from cloud_remote import remote_media, remote_names


class RemoteTests(unittest.TestCase):
    def setUp(self):
        self.stop = threading.Event()

    def scan(self, path="", remote="fixture"):
        return list(remote_media(remote, path, self.stop.is_set))

    def test_no_prompt_or_provider_error_details(self):
        with patch("cloud_remote.shutil.which", return_value=None), self.assertRaisesRegex(OSError, "Install"):
            remote_names()
        with patch("cloud_remote.shutil.which", return_value="rclone"), patch("subprocess.run") as run:
            run.return_value.stdout = b"fixture:\nGoogle Drive:\n:local:\ndrive,key=config:\n--help:\n"
            self.assertEqual(remote_names(), ["fixture", "Google Drive"])
            self.assertIn("--ask-password=false", run.call_args.args[0])
            self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
            run.side_effect = subprocess.CalledProcessError(1, "sensitive details")
            with self.assertRaises(OSError) as error:
                remote_names()
            self.assertNotIn("sensitive", str(error.exception))

    @patch("cloud_remote.remote_names", return_value=["fixture"])
    @patch("cloud_remote._listing")
    def test_only_configured_relative_paths(self, listing, names):
        for remote in ("", "absent", "fixture:", ":local:", "fixture,opt=value", "--config"):
            with self.subTest(remote=remote), self.assertRaises(ValueError):
                self.scan(remote=remote)
        for path in ("/", "/absolute", "../parent", "a/./b", "a//b", "x:y", "a\\b", "a\nb"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.scan(path)
        listing.assert_not_called()
        listing.return_value = [
            {"Path": name, "Size": 12} for name in ("../bad.mp4", "a/x.png", "a/y.JPG", "notes.json")
        ]
        items = self.scan()
        self.assertEqual([item.relative for item in items], ["a/x.png", "a/y.JPG"])
        listing.return_value.append({"Path": "a/x.png", "Size": 99})
        with self.assertRaisesRegex(OSError, "duplicate"):
            self.scan()

    @patch("cloud_remote.remote_names", return_value=["fixture"])
    @patch("cloud_remote._listing", return_value=[{"Path": "file.mp4", "Size": 4}])
    def test_failures_and_cancellation_during_read(self, listing, names):
        item, = self.scan()
        command = [sys.executable, "-c", "import sys; sys.stdout.write('test'); sys.exit(3)"]
        with patch("cloud_remote._command", return_value=command):
            with self.assertRaisesRegex(OSError, "exit 3"), item.open_stream() as stream:
                self.assertEqual(stream.read(), b"test")
        command = [sys.executable, "-c", "import time; time.sleep(5)"]
        with patch("cloud_remote._command", return_value=command):
            with self.assertRaises(ImportCancelled), item.open_stream() as stream:
                self.stop.set()
                stream.read()
        with self.assertRaises(ImportCancelled):
            self.scan()
        listing.assert_called_once()

    @unittest.skipUnless(shutil.which("rclone"), "Optional rclone executable unavailable")
    def test_recursive_folder_and_single_file_with_real_local_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            photo = root / "Album" / "Trip" / "A & B.JPG"
            photo.parent.mkdir(parents=True)
            photo.write_bytes(b"sample")
            (root / "Album" / "log.txt").write_text("ignored")
            config = root / "rclone.conf"
            config.write_text(f"[fixture]\ntype = alias\nremote = {root.as_posix()}\n", encoding="utf-8")
            env = {key: value for key, value in os.environ.items() if not key.startswith("RCLONE_")}
            env["RCLONE_CONFIG"] = str(config)
            with patch.dict(os.environ, env, clear=True):
                item, = self.scan("Album/")
                self.assertEqual((item.relative, item.size), ("Trip/A & B.JPG", 6))
                self.assertEqual(item.mtime_ns, photo.stat().st_mtime_ns)
                one, = self.scan("Album/Trip/A & B.JPG")
                self.assertEqual(one.relative, photo.name)
                with one.open_stream() as stream:
                    self.assertEqual(stream.read(), b"sample")
                db = root / "library" / "catalog.sqlite3"
                with closing(init_db(db)) as conn:
                    init_review(conn)
                    result = import_media(db, "Drive", [item], self.stop.is_set, lambda *_: None)
                    self.assertEqual(result.added, 1, result.errors)
                    path, = conn.execute("SELECT path FROM review_sources").fetchone()
            self.assertNotEqual(Path(path), photo)
            self.assertEqual(Path(path).read_bytes(), b"sample")
            self.assertEqual(photo.read_bytes(), b"sample")

"""No external services or credentials are used."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "src")]
import sources
from cloud_media import MediaItem
from store import Store


class SourceTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, OPHANIM_LAB_REMOTES='{"Drive":"fixture:Intake"}')
        env.start()
        self.addCleanup(env.stop)

    def test_reject_unscoped_or_inline_configuration(self):
        for raw in ("", "[]", "{", '{"x":null}', '{"x":"remote:"}', '{"x":":local:/etc"}',
                    '{"x":"drive,opt=v:Intake"}', '{"x":"drive:folder/../other"}'):
            with self.subTest(raw=raw), patch.dict(os.environ, OPHANIM_LAB_REMOTES=raw):
                if not raw:
                    self.assertEqual(sources.names(), [])
                else:
                    with self.assertRaises(ValueError):
                        sources.names()

    @patch("sources.remote_media")
    def test_browser_paths_never_control_the_remote(self, scan):
        for alias, path in (("other", "a"), ("fixture", "a"), ("Drive", "folder/../other"),
                            ("Drive", "/"), ("Drive", "another:source"), ("Drive", None)):
            with self.subTest(alias=alias, path=path), self.assertRaises(ValueError):
                sources.list_files(alias, path)
        scan.assert_not_called()
        scan.return_value = [MediaItem("clip.jpg", 1, None, None)]
        with self.assertRaises(ValueError):
            sources.fetch("Drive", "absent.jpg")
        self.assertEqual(scan.call_args.args[:2], ("fixture", "Intake"))

    @patch("sources.remote_media")
    def test_folder_boundaries_size_and_listing_limits(self, scan):
        scan.return_value = [MediaItem("Trip 2/b.jpg", 1, None, None),
                             MediaItem("Trip/c.jpg", sources.MAX_FILE + 1, None, None),
                             MediaItem("Trip/d.jpg", 0, None, None),
                             MediaItem("Trip/Day 1/a.jpg", 2, None, None)]
        self.assertEqual(sources.list_files("Drive", "Trip/"), [{"path": "Trip/Day 1/a.jpg", "size": 2}])
        scan.return_value = [MediaItem(f"photo{i}.jpg", 1, None, None) for i in range(sources.LIST_LIMIT + 1)]
        self.assertEqual(len(sources.list_files("Drive", "")), sources.LIST_LIMIT)

    @unittest.skipUnless(shutil.which("rclone"), "Optional rclone unavailable")
    def test_offline_remote_to_lab_and_no_sibling_access(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            incoming = root / "Intake"
            incoming.mkdir()
            photo = incoming / "sample.jpg"
            photo.write_bytes(b"example")
            (incoming / "notes.txt").write_text("skip")
            (root / "private.jpg").write_bytes(b"private")
            config = root / "rclone.conf"
            config.write_text(f"[fixture]\ntype = alias\nremote = {root.as_posix()}\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("RCLONE_")}
            env["RCLONE_CONFIG"] = str(config)
            with patch.dict(os.environ, env, clear=True):
                self.assertEqual(sources.names(), ["Drive"])
                self.assertEqual(sources.list_files("Drive", ""), [{"path": "sample.jpg", "size": 7}])
                with self.assertRaises(ValueError):
                    sources.fetch("Drive", "private.jpg")
                item = sources.fetch("Drive", "sample.jpg")
                lab = Store(root / "data")
                result = lab.ingest(lab.create_case("Test"), item.relative, open_stream=item.open_stream,
                                    expected_size=item.size)
                self.assertTrue(lab.verify(result["id"]))
                self.assertEqual(lab.original(lab.get(result["id"])).read_bytes(), photo.read_bytes())

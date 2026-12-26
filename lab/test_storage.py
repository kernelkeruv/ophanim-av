"""Server-approved roots use synthetic rclone responses only."""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "src")]
from cloud_media import MediaItem
from store import Problem
import sources
import storage


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, OPHANIM_LAB_REMOTES='{"Fixed":"approved:Folder"}',
                                     OPHANIM_LAB_STORAGE_ROOTS='{"google":"Review/Intake","bucket":"media/2024"}'))
        self.types = b"""[
            {"name":"google","type":"drive","description":"Approved intake: region 1"},
            {"name":"bucket","type":"s3"},
            {"name":"private","type":"onedrive"},
            {"name":"shell","type":"sftp"}
        ]"""
        self.command = self.enterContext(patch("storage._run", side_effect=self.run_command))
        self.manager = storage.configure(self.root)

    def run_command(self, cmd, *args, output=None):
        if cmd == "listremotes":
            return self.types
        if cmd == "lsjson":
            return b'{"IsDir": true}'
        self.assertEqual(cmd, "lsf")
        output.write(b"123\n")

    def test_persist_narrow_and_remove(self):
        self.manager.add("Photos", "google", "Album A")
        other = storage.configure(self.root)
        self.assertEqual(other.state(), {
            "configured": [{"name":"Fixed","remote":"approved","folder":"Folder","managed":False},
                           {"name":"Photos","remote":"google","folder":"Album A","managed":True}],
            "available": ["google","bucket"]})
        self.assertIn(("lsjson", "--stat", "--no-mimetype", "--", "google:Review/Intake/Album A"),
                      [call.args for call in self.command.call_args_list])
        listed = MediaItem("Day 1/a.jpg", 3, None, None)
        with patch("sources.remote_media", return_value=[listed]) as scan:
            self.assertEqual(sources.list_files("Photos", "Day 1", other), [{"path":"Day 1/a.jpg","size":3}])
            self.assertIs(sources.fetch("Photos", "Day 1/a.jpg", other), listed)
            self.assertEqual(scan.call_args.args[:2], ("google", "Review/Intake/Album A"))
        other.remove("Photos")
        self.assertEqual(self.manager.names(), ["Fixed"])
        with self.assertRaises(Problem):
            sources.fetch("Photos", "Day 1/a.jpg", self.manager)
        self.manager.add("Bucket", "bucket", "")
        self.assertEqual(self.manager.resolve("Bucket"), ("bucket", "media/2024"))

    def test_reject_unapproved_backends_credentials_and_traversal(self):
        self.command.reset_mock()
        for remote in ("private","shell","local",":alias:","google,key=x","google:",None,[]):
            with self.subTest(remote=remote), self.assertRaises(Problem):
                self.manager.add("X", remote, "Album")
        for path in ("/etc", "..", "a/../b", "%2e%2e", " . /b", "a//b", "c:\\x", "a\nb", None):
            with self.subTest(path=path), self.assertRaises(Problem):
                self.manager.add("X", "google", path)
        self.command.assert_not_called()
        self.manager.add("Photos","google","")
        self.types = b'[{"name":"google","type":"alias","description":"drive"},{"name":"bucket","type":"local"}]'
        with self.assertRaises(Problem):
            self.manager.resolve("Photos")
        self.assertEqual(storage.configure(self.root).state()["available"], [])
        with self.assertRaises(Problem):
            self.manager.add("X", "google", "Album")

    def test_legacy_names_and_backend_types(self):
        legacy = b"google:   drive\nbucket:  google cloud storage\nprivate: alias\n"
        with patch("storage._run", side_effect=[Problem("unsupported"), legacy]) as command:
            self.assertEqual(storage.configure(self.root).state()["available"], ["google", "bucket"])
        self.assertEqual(command.call_args_list, [call("listremotes", "--json"), call("listremotes", "--long")])

    def test_invalid_and_ambiguous_accounts_are_unavailable(self):
        for response in (b"{}", b"not JSON", b'[{"type":"drive"}]', b'[{"name":"google","type":null}]'):
            with patch("storage._run", return_value=response) as command, self.assertRaises(Problem):
                storage.configure(self.root)
            command.assert_called_once_with("listremotes", "--json")
        self.types = b'[{"name":"google","type":"drive"},{"name":"google","type":"alias"}]'
        self.assertEqual(storage.configure(self.root).state()["available"], [])

    def test_changed_authorization_never_repoints_the_selection(self):
        self.manager.add("Clips", "google", "Review")
        for setting in ('{}','{"google":"OtherAccount"}'):
            with patch.dict(os.environ, OPHANIM_LAB_STORAGE_ROOTS=setting):
                self.assertEqual(storage.configure(self.root).names(), ["Fixed"])
        with self.assertRaises(Problem):
            self.manager.remove("Fixed")
        for name in ("fixed", "CLIPS", "", None):
            with self.assertRaises(Problem):
                self.manager.add(name,"google","Review")

    def test_invalid_roots_and_nonfolders(self):
        for setting in ("[", "[]", '{"google":""}', '{"google":"/"}', '{"x,key=foo":"y"}', '{"x":"../../folder"}'):
            with patch.dict(os.environ, OPHANIM_LAB_STORAGE_ROOTS=setting), self.assertRaises(Problem):
                storage.configure(self.root)
        with patch("storage._run", side_effect=[self.types, b'{"IsDir":false}']), self.assertRaises(Problem):
            self.manager.add("X","google","file.jpg")
        with patch("storage._run", side_effect=[self.types,b'{"IsDir":true}',None]), self.assertRaises(Problem):
            self.manager.add("X","bucket","empty-prefix")
        self.assertEqual(self.manager.names(), ["Fixed"])

    @unittest.skipUnless(shutil.which("rclone"), "Optional rclone unavailable")
    def test_actual_local_and_alias_accounts_never_available(self):
        config = self.root / "remote.conf"
        config.write_text("[google]\ntype = local\n[bucket]\ntype = alias\nremote = google:other\n", encoding="utf-8")
        env = {k:v for k,v in os.environ.items() if not k.startswith("RCLONE_")}
        env["RCLONE_CONFIG"] = str(config)
        with patch.dict(os.environ, env, clear=True):
            self.command.side_effect = ORIGINAL_RUN
            self.assertEqual(storage.configure(self.root).state()["available"], [])


ORIGINAL_RUN = storage._run

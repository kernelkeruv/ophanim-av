"""Exercise the CLI against the lab's actual routes without opening a network port."""
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout, redirect_stderr
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from PIL import Image

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "src")]
import device
from server import create_app

ORIGIN = "http://127.0.0.1:3000"


class DeviceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root / "config")))
        app = create_app(self.root / "data", owner_preview=True, run_worker=False)
        self.lab = app.extensions["store"]
        self.case = self.lab.create_case("Test")
        self.pairing = self.lab.pair("Desktop")

        class Connection:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, method, path, body, headers):
                if body and not isinstance(body, bytes):
                    body = b"".join(body)
                    if int(headers["Content-Length"]) != len(body):
                        raise AssertionError("Wrong multipart content length")
                with app.test_client().open(path, method=method, data=body, headers=headers) as response:
                    self.result = io.BytesIO(response.data)
                    self.result.status = response.status_code
                    self.result.headers = Message()
                    for key, value in response.headers.items():
                        self.result.headers[key] = value
                    self.result.getheader = self.result.headers.get

            def getresponse(self):
                return self.result

            def close(self):
                pass

        self.enterContext(patch("device.http.client.HTTPConnection", Connection))
        self.photo = self.root / "Québec 你好.png"
        Image.new("RGB", (32, 64), "red").save(self.photo)

    def cli(self, *args, code=0):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            actual = device.main(list(map(str, args)))
        self.assertNotIn(self.pairing["token"], output.getvalue() + errors.getvalue())
        self.assertEqual(actual, code, errors.getvalue())
        return errors.getvalue() if code else output.getvalue()

    def pair(self):
        with patch("getpass.getpass", return_value=self.pairing["token"]):
            self.cli("pair", "--url", ORIGIN)

    def upload(self):
        self.pair()
        self.cli("upload", "--case", self.case, self.photo)
        return self.lab.snapshot()["evidence"][0]

    def test_pairing_and_origin_confirmation(self):
        for url in ("http://lab.invalid", "https://a@lab.invalid", "https://lab.invalid/path", "https://lab.invalid?q"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                device.Device(url, self.pairing["token"])
        self.pair()
        self.assertEqual(json.loads(self.cli("cases", "--json")), {"cases": self.lab.cases(), "url": ORIGIN})
        with patch("getpass.getpass", return_value="expired"):
            self.cli("pair", "--url", ORIGIN, code=1)
        self.assertEqual(device.Device.paired().token, self.pairing["token"])
        self.cli("upload", "--case", self.case, "--expect-url", "https://other.invalid", self.photo, code=1)
        self.assertEqual(self.lab.snapshot()["evidence"], [])
        if os.name == "posix":
            self.assertEqual(device.config_file().stat().st_mode & 0o777, 0o600)
            device.config_file().chmod(0o644)
            self.cli("cases", code=1)

    def test_original_roundtrip_to_folder_and_review_catalog(self):
        item = self.upload()
        self.assertEqual(item["name"], self.photo.name)
        self.assertIn("Already in case", self.cli("upload", "--case", self.case, self.photo))
        folder = self.root / "downloads"
        self.cli("pull", item["id"], "--folder", folder)
        target = folder / self.photo.name
        self.assertEqual(target.read_bytes(), self.photo.read_bytes())
        target.write_bytes(b"local edit")
        self.cli("pull", item["id"], "--folder", folder, code=1)
        self.assertEqual(target.read_bytes(), b"local edit")
        library = self.root / "review"
        for _ in range(2):
            self.cli("pull", item["id"], "--derived", library)
        with closing(sqlite3.connect(library / "catalog.sqlite3")) as db:
            (path,), = db.execute("SELECT path FROM review_sources")
            self.assertEqual(Path(path).read_bytes(), self.photo.read_bytes())

    def test_digest_rejection_and_revocation(self):
        item = self.upload()
        self.lab.original(self.lab.get(item["id"])).write_bytes(b"changed")
        folder = self.root / "downloads"
        error = self.cli("pull", item["id"], "--folder", folder, code=1)
        self.assertIn("SHA-256", error)
        self.assertFalse(folder.exists())
        # Even a server that incorrectly reports success cannot make this
        # companion publish bytes that do not match the announced digest.
        with patch.object(self.lab, "verify", return_value=True):
            error = self.cli("pull", item["id"], "--folder", folder, code=1)
        self.assertIn("SHA-256", error)
        self.assertEqual(list(folder.iterdir()), [])
        self.lab.revoke(self.pairing["id"])
        self.assertIn("401", self.cli("cases", code=1))

    def test_worker_only_processes_assigned_jobs_with_temporary_access(self):
        item = self.upload()
        initial = self.lab.claim()
        self.lab.finish(initial["id"], None, result={"metadata": {}, "events": []})
        worker = self.lab.pair("Worker")
        self.lab.enqueue(item["id"], "inspect", worker["id"])
        self.assertIn("No assigned", self.cli("work", "--once"))
        with patch("getpass.getpass", return_value=worker["token"]):
            self.cli("pair", "--url", ORIGIN)
        for phase in ("before", "after"):
            self.assertIn("403", self.cli("pull", item["id"], "--folder", self.root, code=1))
            if phase == "before":
                self.cli("work", "--once")
        self.assertEqual(self.lab.get(item["id"])["status"], "ready")
        self.assertIn("Preview pHash", self.lab.snapshot()["evidence"][0]["metadata"])

    def test_no_arbitrary_stage_or_error_details_from_worker(self):
        client = device.Device(ORIGIN, self.pairing["token"])
        job = {"id": "a" * 24, "stage": "unexpected", "sha256": "b" * 64, "evidence_id": "c" * 24}
        with (patch.object(client, "api", side_effect=[{"job": job}, {}]) as api,
              patch.object(client, "pull") as download, redirect_stderr(io.StringIO())):
            self.assertFalse(client.work_once())
            download.assert_not_called()
            self.assertEqual(set(api.call_args.args[1]), {"error"})

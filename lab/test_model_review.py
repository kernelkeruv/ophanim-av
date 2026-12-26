"""Exercise signed-in review previews, explicit disclosure and case history entirely offline."""
import base64
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import providers
from server import create_app


ORIGIN = "https://lab.example.invalid"
HEADERS = {"Origin": ORIGIN, "X-Ophanim": "1"}


class ModelReviewTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.data, self.keys = root / "data", root / "keys"
        self.enterContext(patch.dict(os.environ, OPHANIM_LAB_REMOTES="", OPHANIM_LAB_STORAGE_ROOTS="",
                                     OPHANIM_LAB_MODEL_DIR=str(self.keys), OPHANIM_LAB_ORIGIN=ORIGIN))
        self.send = self.enterContext(patch("providers.review", return_value="Check the original."))
        self.secret = secrets.token_urlsafe(32)
        self.key = secrets.token_urlsafe(32)
        self.app = create_app(self.data, run_worker=False, password=self.secret)
        self.store = self.app.extensions["store"]
        self.client = self.app.test_client()
        self.login()
        self.descriptor = dict(provider="openai", resource="", model="test-model")
        self.cid = self.post("models", **self.descriptor, key=self.key).json["id"]
        self.key_path = self.keys / (self.cid + ".model-key")
        self.case = self.store.create_case("Private case")
        self.eid = self.store.ingest(self.case, "private-name.mov", BytesIO(b"synthetic recording"))["id"]
        self.store.add_note(self.eid, "Confidential note")
        self.store.finish(self.store.claim()["id"], None, result={
            "metadata": {"codec": "H264", "captured": "private-date", "waveform": [.8]},
            "events": [{"time": i, "label": "Motion", "detail": "d" * 250} for i in range(25)]})
        self.store.enqueue(self.eid, "speech")
        self.store.finish(self.store.claim()["id"], None, result={
            "metadata": {}, "events": [{"time": i, "label": "Speech", "detail": "s" * 300} for i in range(25)]})

    def post(self, path, **data):
        return self.client.post("/api/" + path, headers=HEADERS, json=data, base_url=ORIGIN)

    def login(self):
        self.assertEqual(self.post("login", password=self.secret).status_code, 200)

    def prepare(self, eid=None, **options):
        data = {"connection": self.cid, "question": "Summarize observations.", **options}
        return self.post(f"evidence/{eid or self.eid}/review-preview", **data)

    def submit(self, token, eid=None, consent=True, **extra):
        return self.post(f"evidence/{eid or self.eid}/reviews", token=token, consent=consent, **extra)

    def records(self):
        return self.store.snapshot(self.case)["evidence"][0]["reviews"]

    def assert_private(self, *more):
        for endpoint in ("state", f"cases/{self.case}/manifest"):
            response = self.client.get("/api/" + endpoint, base_url=ORIGIN)
            self.assertEqual(response.status_code, 200)
            for secret in (self.secret, self.key, str(self.keys), *more):
                self.assertNotIn(secret.encode(), response.data)
        for path in self.data.glob("lab.sqlite3*"):
            self.assertNotIn(self.key.encode(), path.read_bytes())

    def test_preview_discloses_selected_fields_only_and_freezes_request(self):
        draft = self.prepare(time=3.456789).json
        self.assertIsNone(draft["jpeg"])
        self.assertEqual(draft["connection"], {"id": self.cid, **self.descriptor})
        self.assertIn("H264", draft["prompt"])
        for private in ("private-name", "Private case", "private-date", "waveform", "Confidential note",
                        "first_20_detections", "first_20_speech_segments", self.store.get(self.eid)["sha256"]):
            self.assertNotIn(private, draft["prompt"])
        self.assertEqual(self.records(), [])
        self.send.assert_not_called()
        self.assert_private(draft["token"])

        def check_audit(*_args):
            pending, = self.records()
            self.assertIsNone(pending["completed"])
            self.assertEqual(pending["prompt"], draft["prompt"])
            return self.send.return_value

        self.send.side_effect = check_audit
        reply = self.submit(draft["token"], prompt="Changed", image=True, model="other")
        self.assertEqual(reply.status_code, 200)
        self.send.assert_called_once_with("openai", "test-model", "", self.key, draft["prompt"], None)
        record, = self.records()
        self.assertEqual(record["id"], reply.json["id"])
        self.assertEqual(record["time"], 3.457)
        self.assertEqual(record["prompt"], draft["prompt"])
        self.assertEqual(record["answer"], self.send.return_value)
        self.assertTrue(record["completed"])
        self.assertIsNone(record["jpeg_sha256"])
        self.assertEqual(self.submit(draft["token"]).status_code, 409)
        self.send.assert_called_once()
        self.assert_private(draft["token"])

    def test_optional_findings_and_transcript_are_bounded_and_separate(self):
        findings = self.prepare(findings=True).json["prompt"]
        speech = self.prepare(transcript=True).json["prompt"]
        self.assertEqual(findings.count("d" * 180), 20)
        self.assertNotIn("d" * 181, findings)
        self.assertNotIn("first_20_speech_segments", findings)
        self.assertEqual(speech.count("s" * 240), 20)
        self.assertNotIn("s" * 241, speech)
        self.assertNotIn("first_20_detections", speech)
        self.send.assert_not_called()

    def test_real_jpeg_preview_strips_metadata_and_export_keeps_digest(self):
        image = BytesIO()
        tags = Image.Exif()
        tags[270] = "Private camera metadata"
        Image.new("RGB", (840, 320), "orange").save(image, "JPEG", exif=tags)
        image.seek(0)
        eid = self.store.ingest(self.case, "camera.jpg", image)["id"]
        draft = self.prepare(eid, image=True, time=33).json
        jpeg = base64.b64decode(draft["jpeg"], validate=True)
        self.assertNotIn(tags[270].encode(), jpeg)
        with Image.open(BytesIO(jpeg)) as preview:
            self.assertFalse(preview.getexif())
            self.assertLess(preview.width, 840)
        self.send.assert_not_called()
        self.assertEqual(self.submit(draft["token"], eid).status_code, 200)
        self.send.assert_called_once_with("openai", "test-model", "", self.key, draft["prompt"], jpeg)
        record = self.store.snapshot(self.case, manifest=True)["evidence"][0]["reviews"][0]
        self.assertEqual(record["jpeg_sha256"], hashlib.sha256(jpeg).hexdigest())
        self.assertEqual(record["time"], 0)
        self.assert_private(draft["token"], draft["jpeg"])

    def test_explicit_consent_session_file_binding_and_expiry(self):
        token = self.prepare().json["token"]
        for value in (False, 1, "true", None):
            self.assertEqual(self.submit(token, consent=value).status_code, 403)
        other = self.store.ingest(self.case, "other.jpg", BytesIO(b"unrelated"))["id"]
        self.assertEqual(self.submit(token, other).status_code, 409)
        self.assertEqual(self.post("logout").status_code, 200)
        self.assertEqual(self.submit(token).status_code, 401)
        self.login()
        self.assertEqual(self.submit(token).status_code, 409)
        with patch("model_review.time") as clock:
            clock.monotonic.return_value = 100.
            expired = self.prepare().json["token"]
            clock.monotonic.return_value = 401.
            self.assertEqual(self.submit(expired).status_code, 409)
        self.send.assert_not_called()

    def test_changed_original_or_destination_refuses_transmission(self):
        token = self.prepare().json["token"]
        config = json.loads(self.key_path.read_text())
        self.key_path.write_text(json.dumps({**config, "model": "different-model"}))
        self.assertEqual(self.submit(token).status_code, 409)
        self.key_path.write_text(json.dumps(config))
        token = self.prepare().json["token"]
        self.key_path.write_text(json.dumps({**config, "key": secrets.token_urlsafe(32)}))
        self.assertEqual(self.submit(token).status_code, 409)
        token = self.prepare().json["token"]
        self.store.original(self.store.get(self.eid)).write_bytes(b"changed since preview")
        self.assertEqual(self.submit(token).status_code, 409)
        self.assertEqual(self.prepare(image=True).status_code, 409)
        self.assertEqual(self.records(), [])
        self.send.assert_not_called()

    def test_remove_saved_key_drops_pending_previews_and_keeps_history(self):
        if os.name == "posix":
            self.assertEqual(self.key_path.stat().st_mode & 0o077, 0)
        self.assertEqual(self.submit(self.prepare().json["token"]).status_code, 200)
        token = self.prepare().json["token"]
        deleted = self.client.delete("/api/models/" + self.cid, base_url=ORIGIN, headers=HEADERS)
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(self.key_path.exists())
        self.assertEqual(self.client.get("/api/state", base_url=ORIGIN).json["models"]["models"], [])
        self.assertEqual(self.submit(token).status_code, 409)
        self.assertEqual(len(self.records()), 1)
        self.send.assert_called_once()
        self.assert_private(token)

    def test_credential_and_device_guards(self):
        self.assertEqual(self.post("models", provider="openai", model=self.key, key=self.key).status_code, 400)
        auth = {"Authorization": "Bearer " + self.store.pair("Device")["token"]}
        reply = self.client.post("/api/models", headers=auth, json={**self.descriptor, "key": self.key},
                                 base_url=ORIGIN)
        self.assertEqual(reply.status_code, 403)
        self.assertEqual(self.prepare(question=self.key).status_code, 400)
        self.assert_private()
        self.send.assert_not_called()

    def test_key_directory_must_be_private_and_outside_the_library(self):
        with patch.dict(os.environ, OPHANIM_LAB_MODEL_DIR=str(self.data / "keys")):
            with self.assertRaises(RuntimeError):
                create_app(self.data, password=self.secret, run_worker=False)
        if os.name == "posix":
            self.keys.chmod(0o755)
            with self.assertRaises(RuntimeError):
                create_app(self.data, password=self.secret, run_worker=False)
            self.keys.chmod(0o700)
            self.key_path.chmod(0o644)
            self.assertEqual(self.prepare().status_code, 400)
        self.send.assert_not_called()

    def test_preview_gateway_cannot_save_keys_or_send_even_with_key_directory(self):
        self.client = create_app(self.data, owner_preview=True, run_worker=False).test_client()
        models = self.client.get("/api/state", base_url=ORIGIN).json["models"]
        self.assertFalse(models["enabled"])
        self.assertEqual(models["models"], [])
        self.assertEqual(self.post("models", **self.descriptor, key=self.key).status_code, 403)
        self.assertEqual(self.prepare().status_code, 403)
        offline = self.prepare(connection="")
        self.assertEqual(offline.status_code, 200)
        self.assertIsNone(offline.json["token"])
        self.assertEqual(self.submit("invalid").status_code, 403)
        self.send.assert_not_called()

    def test_errors_are_recorded_without_diagnostics_or_retries(self):
        self.send.side_effect = [RuntimeError("Private diagnostics " + self.key),
                                 providers.ProviderError(self.key), "Echoed " + self.key]
        for _ in range(3):
            token = self.prepare().json["token"]
            failed = self.submit(token)
            self.assertEqual(failed.status_code, 502)
            self.assertNotIn(self.key.encode(), failed.data)
            self.assertEqual(self.submit(token).status_code, 409)
            self.assert_private(token, "Private diagnostics")
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(len(self.records()), 3)
        for record in self.records():
            self.assertTrue(record["error"])
            self.assertIsNone(record["answer"])

    def test_interrupted_review_is_never_replayed_on_restart(self):
        rid = self.store.begin_review(self.eid, self.descriptor, 0, "Request in flight", None)
        self.assertIsNone(self.records()[0]["completed"])
        create_app(self.data, password=self.secret, run_worker=False)
        record, = self.records()
        self.assertEqual(record["id"], rid)
        self.assertTrue(record["completed"])
        self.assertIn("interrupted", record["error"].lower())
        self.assertIsNone(record["answer"])
        self.send.assert_not_called()

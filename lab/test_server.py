"""Exercise the lab API against isolated files, with no provider credentials."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
from io import BytesIO
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from server import create_app, service_password
from cloud_media import MediaItem
from store import Store


CSRF = {"X-Ophanim": "1"}


class LabTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        env = patch.dict(os.environ, OPHANIM_LAB_REMOTES="", OPHANIM_LAB_PASSWORD="", OPHANIM_LAB_ORIGIN="")
        env.start()
        self.addCleanup(env.stop)
        self.app = create_app(self.root, owner_preview=True, run_worker=False)
        self.store = self.app.extensions["store"]
        self.client = self.app.test_client()
        self.case = self.post("/api/cases", title="One", reference="001").json["id"]
        self.recording = b"synthetic test content"

    def post(self, endpoint, **params):
        return self.client.post(endpoint, headers=CSRF, json=params)

    def upload(self, case=None, *, name="take.MP4", content=None, headers=CSRF):
        stream = BytesIO(self.recording if content is None else content)
        return self.client.post(f"/api/cases/{case or self.case}/evidence", data={"file": (stream, name)},
                                headers=headers)

    def device(self, name="Desktop"):
        pair = self.post("/api/devices", name=name).json
        return pair["id"], {"Authorization": "Bearer " + pair["token"]}

    def test_login_csrf_session_and_logout(self):
        with self.assertRaises(RuntimeError):
            create_app(self.root, run_worker=False)
        secret = secrets.token_hex(24)
        app = create_app(self.root, password=secret, run_worker=False)
        client = app.test_client()
        self.assertEqual(client.get("/api/state").status_code, 401)
        login = "/api/login"
        data = {"password": secret}
        self.assertEqual(client.post(login, json=data).status_code, 403)
        external = {**CSRF, "Origin": "https://external.invalid"}
        self.assertEqual(client.post(login, json=data, headers=external).status_code, 403)
        self.assertEqual(client.post(login, json={"password": ""}, headers=CSRF).status_code, 401)
        response = client.post(login, json=data, headers=CSRF)
        self.assertEqual(response.status_code, 200)
        for flag in ("HttpOnly", "Secure", "SameSite=Strict"):
            self.assertIn(flag, response.headers["Set-Cookie"])
        self.assertEqual(client.get("/api/state").status_code, 200)
        self.assertEqual(client.post("/api/cases", json={"title": "Missing header"}).status_code, 403)
        self.assertEqual(client.post("/api/logout", headers=CSRF).status_code, 200)
        self.assertEqual(client.get("/api/state").status_code, 401)
        self.assertEqual(self.client.post("/api/cases", json={}).status_code, 403)
        self.assertEqual(self.client.post("/api/cases", headers={**CSRF, "Sec-Fetch-Site": "cross-site"},
                                          json={"title": "X"}).status_code, 403)

    def test_owner_gateway_matches_the_public_origin(self):
        with patch.dict(os.environ, CODEX_PREVIEW_HOST="private.example.invalid"):
            client = create_app(self.root, owner_preview=True, run_worker=False).test_client()
        for origin, expected in [("https://other.invalid", 403), ("https://private.example.invalid", 200)]:
            response = client.post("/api/cases", json={"title": "A"}, headers={**CSRF, "Origin": origin})
            self.assertEqual(response.status_code, expected)

    def test_password_file_is_read_once_and_fails_closed(self):
        secret = self.root / "owner"
        with patch.dict(os.environ, OPHANIM_LAB_PASSWORD_FILE=str(secret)):
            with self.assertRaisesRegex(RuntimeError, "only one"):
                service_password()
        os.environ.pop("OPHANIM_LAB_PASSWORD")
        for value in (None, "\n", secrets.token_urlsafe(32)):
            with patch.dict(os.environ, OPHANIM_LAB_PASSWORD_FILE=str(secret)):
                if value:
                    secret.write_text(value + "\r\n", encoding="utf-8")
                if value and value.strip():
                    self.assertEqual(service_password(), value)
                    self.assertNotIn("OPHANIM_LAB_PASSWORD_FILE", os.environ)
                else:
                    with self.assertRaises(RuntimeError):
                        service_password()

    def test_case_dedup_original_range_notes_and_export(self):
        eid = self.upload(name="../../take.MP4").json["id"]
        self.assertEqual(self.upload(name="another.mp4").json, {"id": eid, "duplicate": True})
        reference = self.post("/api/cases", title="Separate").json["id"]
        self.assertFalse(self.upload(reference).json["duplicate"])
        self.assertEqual(len(list(self.store.originals.iterdir())), 1)
        prefix = f"/api/evidence/{eid}"
        digest = hashlib.sha256(self.recording).hexdigest()
        with self.client.get(prefix + "/original") as response:
            self.assertIn("attachment", response.headers["Content-Disposition"])
            self.assertEqual(response.headers["X-Content-SHA256"], digest)
            self.assertEqual(response.data, self.recording)
        with self.client.get(prefix + "/media", headers={"Range": "bytes=0-3"}) as response:
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.data, self.recording[:4])
            self.assertEqual(response.mimetype, "video/mp4")
        self.assertTrue(self.post(prefix + "/verify").json["valid"])
        self.assertEqual(self.post(prefix + "/notes", time=-1, text="bad time").status_code, 400)
        self.assertEqual(self.post(prefix + "/notes", time=5.5, text="Check sound").status_code, 200)
        self.assertEqual(self.client.get("/api/state").json["evidence"][0]["notes"], [])
        exported = self.client.get(f"/api/cases/{self.case}/manifest")
        self.assertIn("attachment", exported.headers["Content-Disposition"])
        self.assertNotIn(b"Separate", exported.data)
        entry, = exported.json["evidence"]
        self.assertEqual(entry["name"], "take.MP4")
        self.assertEqual(entry["sha256"], digest)
        self.assertEqual(entry["notes"][0]["time"], 5.5)
        self.assertEqual(entry["notes"][0]["text"], "Check sound")
        saved = Store(self.root)
        saved.original(saved.get(eid)).write_bytes(b"changed")
        self.assertEqual(self.client.get(prefix + "/original").status_code, 409)
        self.assertFalse(self.post(prefix + "/verify").json["valid"])
        self.assertEqual(self.upload().status_code, 409)
        self.assertEqual(saved.snapshot(self.case)["audit"][0]["action"], "Verification failed")

    def test_invalid_uploads_and_late_transfer_error_never_publish(self):
        self.assertEqual(self.upload(name="page.html").status_code, 415)
        self.assertEqual(self.upload(content=b"").status_code, 400)
        self.assertEqual(self.upload(headers={**CSRF, "X-Content-SHA256": "0" * 64}).status_code, 422)
        self.assertEqual(self.upload(case="unknown").status_code, 404)

        @contextmanager
        def late_failure():
            yield BytesIO(self.recording)
            raise OSError("provider diagnostics")

        for size, opener in [(4, late_failure), (100, lambda: BytesIO(self.recording))]:
            item = MediaItem("dir/clip.mp4", size, None, opener)
            with patch("server.sources.fetch", return_value=item):
                response = self.post(f"/api/cases/{self.case}/remote", alias="My Drive", path=item.relative)
                self.assertGreaterEqual(response.status_code, 400)
                self.assertNotIn(b"provider diagnostics", response.data)
        self.assertEqual(list(self.store.originals.iterdir()), [])
        self.assertEqual(self.store.snapshot(self.case)["evidence"], [])

    def test_device_scopes_share_revoke_and_job_ownership(self):
        device_id, auth = self.device()
        _, other = self.device("Second")
        eid = self.upload().json["id"]
        prefix = f"/api/evidence/{eid}"
        self.assertEqual(self.client.get("/api/device/cases", headers=auth).json["cases"][0]["id"], self.case)
        self.assertEqual(self.client.get("/api/state", headers=auth).status_code, 403)
        self.assertNotIn(auth["Authorization"].split()[-1].encode(), self.client.get("/api/state").data)
        self.assertEqual(self.client.get(prefix + "/original", headers=auth).status_code, 403)
        self.post(prefix + "/share", device_id=device_id)
        with self.client.get(prefix + "/original", headers=auth) as response:
            self.assertEqual(response.data, self.recording)
        self.client.delete(prefix + "/share/" + device_id, headers=CSRF)
        self.assertEqual(self.client.get(prefix + "/original", headers=auth).status_code, 403)
        job_id = self.post(prefix + "/jobs", stage="speech", device_id=device_id).json["id"]
        claim = "/api/worker/claim"
        self.assertIsNone(self.client.post(claim, headers=other).json["job"])
        self.assertEqual(self.client.post(claim, headers=auth).json["job"]["id"], job_id)
        self.assertIsNone(self.client.post(claim, headers=auth).json["job"])
        with self.client.get(prefix + "/original", headers=auth) as response:
            self.assertEqual(response.data, self.recording)
        complete = "/api/worker/jobs/" + job_id
        result = {"result": {"metadata": {"Language": "en"},
                             "events": [{"label": "Speech", "time": 1.2, "detail": "test"}]}}
        self.assertEqual(self.client.post(complete, headers=other, json=result).status_code, 404)
        malformed = {"result": {"metadata": {"waveform": [1.5]}, "events": []}}
        self.assertEqual(self.client.post(complete, headers=auth, json=malformed).status_code, 400)
        wrong_stage = {"result": {"metadata": {"duration": 7}, "events": []}}
        self.assertEqual(self.client.post(complete, headers=auth, json=wrong_stage).status_code, 400)
        self.assertEqual(self.client.post(complete, headers=auth, json=result).status_code, 200)
        self.assertEqual(self.client.post(complete, headers=auth, json=result).status_code, 409)
        self.assertEqual(self.client.get(prefix + "/original", headers=auth).status_code, 403)
        self.assertEqual(self.store.snapshot()["evidence"][0]["events"][0]["stage"], "speech")
        self.assertEqual(self.upload(content=b"from device", headers=auth).status_code, 200)
        self.assertEqual(self.client.delete("/api/devices/" + device_id, headers=CSRF).status_code, 200)
        self.assertEqual(self.client.get("/api/worker/me", headers=auth).status_code, 401)

    def test_concurrent_import_claim_recovery_and_stage_merging(self):
        def ingest(_):
            return self.store.ingest(self.case, "recording.mp4", BytesIO(self.recording))
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(ingest, range(3)))
            claims = list(pool.map(lambda _: self.store.claim(), range(3)))
        self.assertEqual(sum(not result["duplicate"] for result in results), 1)
        self.assertEqual(sum(bool(claim) for claim in claims), 1)
        self.store.recover()
        job = self.store.claim()
        self.store.finish(job["id"], None, result={"metadata": {"duration": 5}, "events": [
            {"time": 3, "label": "Loud sound", "detail": "Synthetic"}]})
        for stamp in (4, 1):
            self.store.enqueue(job["evidence_id"], "context")
            self.store.finish(self.store.claim()["id"], None, result={"metadata": {"count": 1}, "events": [
                {"time": stamp, "label": "Motion", "detail": "Synthetic"}]})
        entry, = self.store.snapshot()["evidence"]
        self.assertEqual(entry["metadata"], {"duration": 5, "count": 1})
        self.assertEqual([event["time"] for event in entry["events"]], [1, 3])
        history = self.store.snapshot(self.case, manifest=True)["jobs"]
        self.assertEqual([job["result"]["events"][0]["time"] for job in history], [1, 4, 3])
        self.assertNotIn("result", self.store.snapshot()["jobs"][0])

    def test_remote_export_needs_confirmation_and_records_archive_digest(self):
        from zipfile import ZipFile
        data = BytesIO()
        with ZipFile(data, "w") as archive:
            archive.writestr("Takeout/Photos/test.jpg", self.recording)
        data = data.getvalue()
        item = MediaItem("albums/Takeout.ZIP", len(data), None, lambda: BytesIO(data))
        endpoint = f"/api/cases/{self.case}/remote"
        with patch("server.sources.fetch", return_value=item):
            response = self.post(endpoint, alias="Drive", path=item.relative)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.store.snapshot()["evidence"], [])
            response = self.post(endpoint, alias="Drive", path=item.relative, import_archive=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["added"], 1)
        entry, = self.store.snapshot(self.case, manifest=True)["evidence"]
        self.assertEqual(entry["provenance"][0]["details"], {
            "archive": item.relative, "member": "Takeout/Photos/test.jpg",
            "archive_sha256": hashlib.sha256(data).hexdigest()})

    def test_remote_source_paths_survive_deduplication(self):
        for path in ("A/file.jpg", "B/file.jpg"):
            item = MediaItem(path, len(self.recording), None, lambda: BytesIO(self.recording))
            with patch("server.sources.fetch", return_value=item):
                response = self.post(f"/api/cases/{self.case}/remote", alias="Drive", path=path)
                self.assertEqual(response.status_code, 200)
        entry, = self.store.snapshot(self.case, manifest=True)["evidence"]
        self.assertEqual([row["details"]["path"] for row in entry["provenance"]], ["A/file.jpg", "B/file.jpg"])
        self.assertEqual(entry["name"], "file.jpg")

    def test_abandoned_device_job_loses_access_and_can_be_retried(self):
        eid = self.upload().json["id"]
        worker, auth = self.device()
        job_id = self.store.enqueue(eid, "speech", worker)
        self.assertEqual(self.store.claim(worker)["id"], job_id)
        with self.store.db(write=True) as db:
            db.execute("UPDATE claims SET expires=0")
        self.assertEqual(self.client.get(f"/api/evidence/{eid}/original", headers=auth).status_code, 403)
        self.assertEqual(self.store.snapshot()["jobs"][0]["status"], "failed")
        self.assertNotEqual(self.store.enqueue(eid, "speech", worker), job_id)

    def test_real_analysis_queue_and_preview(self):
        from PIL import Image
        image = BytesIO()
        Image.new("RGB", (18, 27)).save(image, format="PNG")
        eid = self.upload(name="picture.png", content=image.getvalue()).json["id"]
        self.assertEqual(self.post(f"/api/evidence/{eid}/jobs", stage="speech").status_code, 400)
        app = create_app(self.root, owner_preview=True)
        self.addCleanup(app.extensions["stop"].set)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            entry, = self.store.snapshot()["evidence"]
            if entry["status"] in ("ready", "failed"):
                break
            time.sleep(.05)
        self.assertEqual(entry["status"], "ready", entry["error"])
        self.assertEqual(entry["metadata"]["height"], 27)
        with self.client.get(f"/api/evidence/{eid}/preview") as response:
            self.assertEqual(response.mimetype, "image/jpeg")
            self.assertEqual(Image.open(BytesIO(response.data)).size, (18, 27))

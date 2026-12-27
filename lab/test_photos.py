"""Exercise Google Photos Picker with synthetic HTTPS responses only."""
import io
import json
import os
import secrets
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "src")]
import photos
from store import MAX_FILE, Problem, Store


START = {"id": "remote-session", "pickerUri": "https://photos.google.com/photo_picker/p/pick",
         "pollingConfig": {"pollInterval": "2.1s", "timeoutIn": "120s"}}
READY = {"mediaItemsSet": True}
BASE = "https://lh3.googleusercontent.com/p/selected"


def entry(name="sample.JPG", kind="PHOTO", base=BASE):
    return {"id": "private-provider-id", "type": kind, "mediaFile": {"baseUrl": base, "filename": name}}


def response(content, status=200, mime="application/json", size=None):
    raw = content if isinstance(content, bytes) else json.dumps(content).encode()
    data = io.BytesIO(raw)
    data.status = status
    data.getheader = {"Content-Type": mime, "Content-Length": str(len(raw) if size is None else size)}.get
    return data


class PickerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(root / "lab")
        self.case = self.store.create_case("Photos")
        self.token = root / "token"
        self.token.write_text(secrets.token_urlsafe(24))
        self.enterContext(patch.dict(os.environ, OPHANIM_LAB_PHOTOS_TOKEN_FILE=str(self.token)))
        self.enterContext(patch.object(photos, "_sessions", {}))
        self.enterContext(patch.object(photos, "_cache", None))
        self.clock = self.enterContext(patch.object(photos, "time"))
        self.clock.monotonic.return_value = 0
        self.http = self.enterContext(patch.object(photos, "HTTPSConnection"))
        self.conn = self.http.return_value

    def send(self, *data):
        self.conn.getresponse.side_effect = [response(d) if isinstance(d, dict) else d for d in data]

    def credentials(self):
        config = {key: secrets.token_urlsafe(24) for key in ("client_id", "client_secret", "refresh_token")}
        self.token.write_text(json.dumps(config))
        self.token.chmod(0o600)
        return config

    def test_renewal_serializes_requests_and_expires_on_rotation_or_time(self):
        config = self.credentials()
        self.assertTrue(photos.enabled())
        self.http.assert_not_called()
        tokens = [secrets.token_urlsafe(24) for _ in range(3)]
        self.send(*[dict(access_token=t, expires_in=3600) for t in tokens], START)
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(lambda _: photos._token(), range(8))), [tokens[0]] * 8)
        self.http.assert_called_once_with("oauth2.googleapis.com", timeout=15)
        call = self.conn.request.call_args
        self.assertEqual(call.args, ("POST", "/token"))
        self.assertEqual(parse_qs(call.kwargs["body"].decode()),
                         {k: [v] for k, v in dict(config, grant_type="refresh_token").items()})
        self.assertNotIn("Authorization", call.kwargs["headers"])
        self.clock.monotonic.return_value = 3541
        self.assertEqual(photos._token(), tokens[1])
        self.credentials()
        self.assertEqual(photos._token(), tokens[2])
        self.assertNotIn(tokens[2], json.dumps(photos.start()))
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["Authorization"], "Bearer " + tokens[2])

    def test_renewal_rejects_untrusted_config_redirects_and_bad_responses(self):
        config = self.credentials()
        self.token.write_text(json.dumps(dict(config, token_uri="https://example.invalid")))
        self.assertFalse(photos.enabled())
        self.credentials()
        if os.name == "posix":
            self.token.chmod(0o644)
            self.assertFalse(photos.enabled())
            self.token.chmod(0o600)
        self.http.assert_not_called()
        for reply in (response({"error": "private detail"}, 302), response({"error": "private detail"}, 400),
                      response(b"x" * 16385), response(dict(access_token=secrets.token_urlsafe(24), expires_in=-1))):
            self.send(reply)
            with self.assertRaises(Problem) as caught:
                photos.start()
            self.assertNotIn("private detail", str(caught.exception))
        self.assertEqual(self.http.call_count, 4)

    def ready(self):
        self.send(START, READY, {"mediaItems": [entry()]})
        sid = photos.start()["id"]
        self.clock.monotonic.return_value += 3
        fid = photos.list_files(sid)["files"][0]["id"]
        return sid, fid

    def test_paginated_selection_import_rotation_and_close(self):
        self.send(START, {"pollingConfig": {"pollInterval": "4s"}}, READY,
                  {"mediaItems": [entry(), entry("../unsafe.jpg")], "nextPageToken": "next&part"},
                  {"mediaItems": [entry("movie.mov", "VIDEO")]},
                  response(b"photo", mime="image/jpeg"), response(b"video", mime="video/mp4"),
                  response(b"", 204))
        picker = photos.start()
        sid = picker["id"]
        self.assertNotEqual(sid, START["id"])
        self.assertEqual(picker["interval"], 3)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/v1/sessions"))
        self.assertEqual(json.loads(self.conn.request.call_args.kwargs["body"])["pickingConfig"]["maxItemCount"], "200")
        self.assertFalse(photos.list_files(sid)["ready"])
        self.assertEqual(self.http.call_count, 1)
        self.clock.monotonic.return_value = 3
        self.assertEqual(photos.list_files(sid), dict(ready=False, files=[], interval=4))
        self.clock.monotonic.return_value = 7
        results = photos.list_files(sid)
        self.assertEqual(results, photos.list_files(sid))
        self.assertTrue(results["ready"])
        self.assertIn("pageToken=next%26part", self.conn.request.call_args.args[1])
        photo, video = results["files"]
        self.assertEqual((photo["kind"], video["kind"]), ("image", "video"))
        self.token.write_text(secrets.token_urlsafe(24))
        for item, flag in ((photo, "=d"), (video, "=dv")):
            result = photos.import_file(self.store, self.case, sid, item["id"])
            self.assertFalse(result["duplicate"])
            self.assertEqual(self.http.call_args.args[0], "lh3.googleusercontent.com")
            self.assertEqual(self.conn.request.call_args.args, ("GET", "/p/selected" + flag))
            authorization = self.conn.request.call_args.kwargs["headers"]["Authorization"]
            self.assertEqual(authorization, "Bearer " + self.token.read_text())
        state = self.store.snapshot(self.case, manifest=True)
        self.assertEqual(len(state["jobs"]), 2)
        self.assertEqual(state["evidence"][0]["provenance"][0]["details"]["download"], "Transcoded video")
        for secret in (BASE, self.token.read_text(), "private-provider-id", START["id"]):
            self.assertNotIn(secret, json.dumps([state, results, picker]))
        photos.close(sid)
        self.assertEqual(self.conn.request.call_args.args, ("DELETE", "/v1/sessions/remote-session"))
        with self.assertRaises(Problem):
            photos.list_files(sid)

    def test_disabled_bad_token_and_provider_errors_are_private(self):
        self.token.unlink()
        self.assertFalse(photos.enabled())
        self.token.write_text("bad\r\ntoken")
        self.assertFalse(photos.enabled())
        with self.assertRaises(Problem):
            photos.start()
        self.http.assert_not_called()
        self.token.write_text(secrets.token_urlsafe(24))
        self.assertTrue(photos.enabled())
        for status in (301, 401, 403, 429, 500):
            self.send(response({"error": "sensitive details"}, status))
            with self.assertRaises(Problem) as error:
                photos.start()
            self.assertNotIn("sensitive", str(error.exception))
        self.assertEqual(self.http.call_count, 5)
        self.conn.getresponse.side_effect = TimeoutError("sensitive details")
        with self.assertRaises(Problem) as error:
            photos.start()
        self.assertNotIn("sensitive", str(error.exception))

    def test_untrusted_urls_never_receive_authorization(self):
        for url in ("https://photos.google.com.evil.invalid/p", "https://photos.google.com@evil.invalid/p"):
            self.send({**START, "pickerUri": url})
            with self.assertRaises(Problem):
                photos.start()
        for url in ("http://lh3.googleusercontent.com/p/item", "https://lh3.googleusercontent.com:90/p",
                    "https://lh3.googleusercontent.com.bad.invalid/p", "https://127.0.0.1/p"):
            self.send(START, READY, {"mediaItems": [entry(base=url)]})
            sid = photos.start()["id"]
            self.clock.monotonic.return_value += 3
            with self.assertRaises(Problem):
                photos.list_files(sid)
        self.assertTrue(all(call.args[0] == photos.API for call in self.http.call_args_list))

    def test_cross_session_unavailable_and_expired_selections(self):
        sid, fid = self.ready()
        other, _ = self.ready()
        count = self.http.call_count
        with self.assertRaises(Problem):
            photos.import_file(self.store, self.case, other, fid)
        self.clock.monotonic.return_value = 9999
        with self.assertRaises(Problem):
            photos.import_file(self.store, self.case, sid, fid)
        self.assertEqual(self.http.call_count, count)

    def test_incomplete_oversized_and_redirected_downloads_are_rejected(self):
        sid, fid = self.ready()
        for reply in (response(b"short", mime="image/jpeg", size=30),
                      response(b"large", mime="image/jpeg", size=MAX_FILE + 1),
                      response(b"login page", mime="text/html"), response(b"", 302)):
            self.send(reply)
            with self.assertRaises(Problem):
                photos.import_file(self.store, self.case, sid, fid)
        self.assertEqual(self.store.snapshot(self.case)["evidence"], [])

    def test_only_signed_in_standalone_owner_can_select_and_import(self):
        from server import create_app
        self.enterContext(patch.dict(os.environ, OPHANIM_LAB_MODEL_DIR="", OPHANIM_LAB_REMOTES="",
                                     OPHANIM_LAB_STORAGE_ROOTS="", OPHANIM_LAB_ORIGIN=""))
        headers = {"X-Ophanim": "1"}
        preview = create_app(self.store.data, owner_preview=True, run_worker=False).test_client()
        self.assertFalse(preview.get("/api/state").json["photos"])
        self.assertEqual(preview.post("/api/photos", headers=headers).status_code, 403)
        secret = secrets.token_urlsafe(25)
        client = create_app(self.store.data, password=secret, run_worker=False).test_client()
        self.assertEqual(client.post("/api/photos", headers=headers).status_code, 401)
        self.http.assert_not_called()
        self.assertEqual(client.post("/api/login", json={"password": secret}, headers=headers).status_code, 200)
        self.assertTrue(client.get("/api/state").json["photos"])
        pending = entry("clip.mp4", "VIDEO")
        pending["mediaFile"]["mediaFileMetadata"] = {"videoMetadata": {"processingStatus": "PROCESSING"}}
        self.send(START, READY, {"mediaItems": [entry(), pending]}, response(b"photo", mime="image/jpeg"), {})
        sid = client.post("/api/photos", headers=headers).json["id"]
        self.clock.monotonic.return_value = 3
        files = client.post("/api/photos/selection", headers=headers, json={"session": sid}).json["files"]
        self.assertEqual([f["name"] for f in files], ["sample.JPG"])
        saved = client.post(f"/api/cases/{self.case}/photos", headers=headers,
                            json={"session": sid, "file": files[0]["id"]})
        self.assertEqual(saved.status_code, 200)
        self.assertTrue(self.store.verify(saved.json["id"]))
        self.assertEqual(client.delete("/api/photos", headers=headers, json={"session": sid}).status_code, 200)

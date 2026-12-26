#!/usr/bin/env python3
"""Single-owner network API for the OphanimAV lab. Run one server per data directory."""
from __future__ import annotations

import argparse
import hmac
import importlib.util
import os
import secrets
import sqlite3
import sys
import threading
import time
from collections import deque
from datetime import timedelta
from pathlib import Path

from flask import Flask, g, jsonify, request, send_file, session
from werkzeug.exceptions import HTTPException

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

import photos
import sources
import storage
from model_review import Reviews
from store import MAX_FILE, Problem, Store, text

PLAYABLE = {".mp4": "video/mp4", ".webm": "video/webm", ".mp3": "audio/mpeg", ".wav": "audio/wav"}
DEVICE_API = {"me", "claim", "complete", "device_cases"}


def playback(store, item):
    if item["kind"] == "image":
        return store.preview(item), "image/jpeg"
    if item["ext"] in PLAYABLE:
        return store.original(item), PLAYABLE[item["ext"]]
    ext = ".mp3" if item["kind"] == "audio" else ".mp4"
    return store.previews / (item["id"] + ext), PLAYABLE[ext]


def process_job(store, job):
    """Only the lab generates previews. A device may submit structured analysis data."""
    import analysis

    eid = job["evidence_id"]
    item = store.get(eid)
    path = store.original(item)
    if not store.verify(eid):
        raise Problem("The original failed SHA-256 verification.")
    try:
        result = analysis.analyze(path, job["stage"])
    except analysis.AnalysisError as error:
        raise Problem(str(error)) from error
    if job["stage"] == "inspect":
        try:
            if item["kind"] != "audio":
                analysis.make_preview(path, store.preview(item))
            if item["kind"] != "image" and item["ext"] not in PLAYABLE:
                analysis.browser_proxy(path, playback(store, item)[0])
        except analysis.AnalysisError as error:
            # Missing playback codecs must not discard a successful inspection.
            result["metadata"]["Preview unavailable"] = str(error)
    store.finish(job["id"], None, result=result)


def run_queue(store, stop):
    while not stop.is_set():
        try:
            job = store.claim()
        except sqlite3.OperationalError:
            stop.wait(2)
            continue
        if job is None:
            stop.wait(1)
            continue
        try:
            process_job(store, job)
        except Exception as exc:
            # Never expose raw library exceptions, paths, command lines or credentials.
            message = str(exc) if isinstance(exc, Problem) else "Analysis failed. Check media and models."
            store.finish(job["id"], None, error=message[:900] or "Analysis failed.")


def body():
    data = request.get_json()
    if not isinstance(data, dict):
        raise Problem("Expected a JSON object.")
    return data


def create_app(data: Path, owner_preview=False, demo=False, *, run_worker=True, password=None):
    if password is None:
        password = os.environ.get("OPHANIM_LAB_PASSWORD", "")
    if not owner_preview and not password.strip():
        raise RuntimeError("Set OPHANIM_LAB_PASSWORD or OPHANIM_LAB_PASSWORD_FILE before starting the lab.")
    origin = os.getenv("OPHANIM_LAB_ORIGIN", "").rstrip("/")
    if owner_preview and not origin and os.getenv("CODEX_PREVIEW_HOST"):
        origin = "https://" + os.environ["CODEX_PREVIEW_HOST"]
    app = Flask(__name__, static_folder=str(HERE / "static"))
    app.config.update(SECRET_KEY=secrets.token_bytes(32), SESSION_COOKIE_NAME="__Host-ophanim",
                      SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
                      PERMANENT_SESSION_LIFETIME=timedelta(hours=12), SESSION_REFRESH_EACH_REQUEST=False,
                      MAX_CONTENT_LENGTH=2 * 1024**2, MAX_FORM_PARTS=4)
    store = Store(data)
    app.extensions["store"] = store
    if demo:
        import demo as fixtures
        fixtures.configure(store)
        if not store.cases():
            fixtures.seed(store)
    try:
        folders = storage.configure(store.data)
        reviews = Reviews(store, preview=owner_preview)
    except (Problem, ValueError) as error:
        raise RuntimeError(str(error)) from error
    if run_worker:
        store.recover()
        stop = app.extensions["stop"] = threading.Event()
        threading.Thread(target=run_queue, args=(store, stop), name="lab-analysis", daemon=True).start()

    model_stages = []
    if importlib.util.find_spec("faster_whisper") and (not owner_preview or os.getenv("WHISPER_MODEL")):
        model_stages.append("speech")
    if importlib.util.find_spec("ultralytics") and (not owner_preview or os.getenv("YOLO_MODEL")):
        model_stages.append("objects")
    login_attempts = deque()
    login_lock = threading.Lock()

    @app.errorhandler(Problem)
    def problem(error):
        return jsonify(error=str(error)), error.status

    @app.errorhandler(HTTPException)
    def http_error(error):
        response = error.get_response()
        response.set_data(app.json.dumps({"error": error.description}))
        response.content_type = "application/json"
        return response

    @app.errorhandler(Exception)
    def internal_error(error):
        app.logger.error("Lab operation failed (%s)", type(error).__name__)
        return jsonify(error="Lab operation failed. Check the server and its storage."), 500

    @app.before_request
    def authorize():
        if request.endpoint in {"static", "index"} or not request.endpoint:
            return
        if request.endpoint == "upload":
            request.max_content_length = MAX_FILE + 65536
        g.device = None
        authorization = request.headers.get("Authorization")
        if authorization is not None:
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() != "bearer" or not token:
                raise Problem("Invalid device credentials.", 401)
            if request.endpoint not in DEVICE_API | {"upload", "original"}:
                raise Problem("Owner access required.", 403)
            g.device = store.authenticate(token)
            return
        if request.endpoint in DEVICE_API:
            raise Problem("Device credentials required.", 401)
        if request.method not in {"GET", "HEAD"}:
            # No CORS permission is ever granted. Even login and multipart uploads
            # require a same-origin script to add this non-simple header.
            if request.headers.get("X-Ophanim") != "1" or request.headers.get("Sec-Fetch-Site") == "cross-site":
                raise Problem("Use the lab page to perform this action.", 403)
            if request.origin and (origin or not owner_preview):
                allowed = {origin} if origin else {request.host_url.rstrip("/"), f"https://{request.host}"}
                if request.origin not in allowed:
                    raise Problem("Unexpected request origin.", 403)
        if not owner_preview and request.endpoint != "login" and not session.get("owner"):
            raise Problem("Sign in to the lab.", 401)

    @app.after_request
    def protect(response):
        headers = response.headers
        headers["Cache-Control"] = "private, no-store"
        headers["X-Content-Type-Options"] = "nosniff"
        headers["Referrer-Policy"] = "no-referrer"
        headers["Cross-Origin-Resource-Policy"] = "same-origin"
        headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'; "
            "img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'"
            if request.endpoint in {"index", "static"} else "sandbox; default-src 'none'; frame-ancestors 'none'"
        )
        return response

    @app.get("/")
    def index():
        return app.send_static_file("index.html")

    @app.post("/api/login")
    def login():
        if not owner_preview:
            supplied = body().get("password")
            with login_lock:
                stamp = time.monotonic()
                while login_attempts and login_attempts[0] < stamp - 60:
                    login_attempts.popleft()
                if len(login_attempts) >= 10:
                    raise Problem("Too many login attempts. Try again in a minute.", 429)
                if not isinstance(supplied, str) or not hmac.compare_digest(
                        supplied.encode(errors="replace"), password.encode()):
                    login_attempts.append(stamp)
                    raise Problem("Incorrect password.", 401)
                login_attempts.clear()
            session.clear()
            session.permanent = True
            session["owner"] = True
            session["reviewer"] = secrets.token_hex(16)
        return jsonify(ok=True)

    @app.post("/api/logout")
    def logout():
        session.clear()
        return jsonify(ok=True)

    @app.get("/api/state")
    def state():
        snapshot = store.snapshot(request.args.get("case_id") or None)
        return jsonify(**snapshot, preview=owner_preview, remotes=folders.names(), model_stages=model_stages,
                       models=reviews.state(), photos=not owner_preview and photos.enabled())

    @app.get("/api/providers/guide/<topic>")
    def provider_guide(topic):
        guides = {"models": "PROVIDERS.md", "storage": "STORAGE.md", "photos": "GOOGLE_PHOTOS.md"}
        if topic not in guides:
            raise Problem("Unknown guide.", 404)
        return send_file(HERE / guides[topic], mimetype="text/plain", as_attachment=True)

    @app.post("/api/models")
    def add_model():
        if not (request.is_secure or origin.startswith("https://") or
                request.host.split(":")[0] in {"127.0.0.1", "localhost"}):
            raise Problem("Use a private HTTPS connection to add a model.", 403)
        return jsonify(id=reviews.add(body()))

    @app.delete("/api/models/<cid>")
    def remove_model(cid):
        reviews.remove(cid)
        return jsonify(ok=True)

    @app.post("/api/evidence/<eid>/review-preview")
    def review_preview(eid):
        return jsonify(reviews.prepare(eid, body(), session.get("reviewer")))

    @app.post("/api/evidence/<eid>/reviews")
    def review(eid):
        if owner_preview or not session.get("reviewer"):
            raise Problem("Sign in to the standalone lab to send a request.", 403)
        return jsonify(id=reviews.submit(eid, body(), session["reviewer"]))

    @app.get("/api/storage")
    def storage_settings():
        return jsonify(folders.state())

    @app.post("/api/storage")
    def add_storage():
        if owner_preview:
            raise Problem("Connect storage on a standalone lab.", 403)
        data = body()
        folders.add(data.get("name"), data.get("remote"), data.get("folder", ""))
        return jsonify(ok=True)

    @app.delete("/api/storage")
    def remove_storage():
        if owner_preview:
            raise Problem("Manage storage on a standalone lab.", 403)
        folders.remove(body().get("name"))
        return jsonify(ok=True)

    def require_photos():
        if owner_preview or not photos.enabled():
            raise Problem("Configure Google Photos on a standalone lab first.", 403)

    @app.post("/api/photos")
    def start_photos():
        require_photos()
        return jsonify(photos.start())

    @app.post("/api/photos/selection")
    def selected_photos():
        require_photos()
        return jsonify(photos.list_files(text(body().get("session"), "picker session", 256)))

    @app.post("/api/cases/<case_id>/photos")
    def import_photo(case_id):
        require_photos()
        data = body()
        return jsonify(photos.import_file(store, case_id, text(data.get("session"), "picker session", 256),
                                         text(data.get("file"), "file ID", 1024)))

    @app.delete("/api/photos")
    def close_photos():
        require_photos()
        photos.close(text(body().get("session"), "picker session", 256))
        return jsonify(ok=True)

    @app.get("/api/hosting-guide")
    def hosting_guide():
        return send_file(HERE / "DEPLOY.md", mimetype="text/plain", download_name="OphanimAV-Hosting.md",
                         as_attachment=True)

    @app.post("/api/cases")
    def new_case():
        data = body()
        return jsonify(id=store.create_case(data.get("title"), data.get("reference", "")))

    @app.get("/api/cases/<case_id>/manifest")
    def manifest(case_id):
        response = jsonify(store.snapshot(case_id, manifest=True))
        response.headers["Content-Disposition"] = f'attachment; filename="ophanim-{case_id}.json"'
        return response

    @app.post("/api/cases/<case_id>/evidence")
    def upload(case_id):
        files = request.files.getlist("file")
        if len(files) != 1:
            raise Problem("Select one media file per upload.")
        file = files[0]
        return jsonify(store.ingest(case_id, file.filename, file.stream,
                                    source=f"Device · {g.device['name']}" if g.device else "Upload",
                                    device_id=g.device["id"] if g.device else None,
                                    expected_sha=request.headers.get("X-Content-SHA256")))

    @app.get("/api/sources")
    def list_sources():
        try:
            return jsonify(files=sources.list_files(request.args.get("alias"), request.args.get("path", ""), folders))
        except (OSError, ValueError) as error:
            raise Problem("Check the selected cloud folder and server connection.") from error

    @app.post("/api/cases/<case_id>/remote")
    def remote(case_id):
        data = body()
        alias, path = data.get("alias"), data.get("path")
        try:
            item = sources.fetch(alias, path, folders)
            if item.relative.lower().endswith(".zip"):
                if data.get("import_archive") is not True:
                    raise Problem("Confirm importing media from this archive.")
                from exports import import_zip
                return jsonify(import_zip(store, case_id, item, alias))
            return jsonify(store.ingest(case_id, item.relative, source=alias, open_stream=item.open_stream,
                                        expected_size=item.size, provenance={"path": item.relative}))
        except (OSError, ValueError) as error:
            raise Problem("Could not import that remote file. Check the source and available space.") from error

    @app.get("/api/evidence/<eid>/original")
    def original(eid):
        item = store.download(eid, g.device["id"] if g.device else None)
        path = store.original(item)
        if path.is_symlink() or not path.is_file():
            raise Problem("The stored original is unavailable.", 404)
        if not store.verify(eid):
            raise Problem("The original failed SHA-256 verification. Check the library.", 409)
        response = send_file(path, as_attachment=True, download_name=item["name"],
                             mimetype="application/octet-stream", etag=item["sha256"])
        response.headers["X-Content-SHA256"] = item["sha256"]
        return response

    @app.get("/api/evidence/<eid>/preview")
    def thumbnail(eid):
        path = store.preview(store.get(eid))
        if path.is_symlink() or not path.is_file():
            raise Problem("No preview available.", 404)
        return send_file(path, mimetype="image/jpeg")

    @app.get("/api/evidence/<eid>/media")
    def media(eid):
        path, mime = playback(store, store.get(eid))
        if path.is_symlink() or not path.is_file():
            raise Problem("Playback is not available yet.", 404)
        return send_file(path, mimetype=mime, conditional=True)

    @app.post("/api/evidence/<eid>/verify")
    def verify(eid):
        return jsonify(valid=store.verify(eid))

    @app.post("/api/evidence/<eid>/notes")
    def add_note(eid):
        data = body()
        return jsonify(id=store.add_note(eid, data.get("text"), data.get("time", 0)))

    @app.post("/api/evidence/<eid>/jobs")
    def enqueue(eid):
        data = body()
        return jsonify(id=store.enqueue(eid, data.get("stage"), data.get("device_id")))

    @app.post("/api/devices")
    def pair():
        return jsonify(store.pair(body().get("name")))

    @app.delete("/api/devices/<device_id>")
    def revoke(device_id):
        store.revoke(device_id)
        return jsonify(ok=True)

    @app.post("/api/evidence/<eid>/share")
    def share(eid):
        store.share(eid, text(body().get("device_id"), "device ID", 24))
        return jsonify(ok=True)

    @app.delete("/api/evidence/<eid>/share/<device_id>")
    def unshare(eid, device_id):
        store.share(eid, device_id, grant=False)
        return jsonify(ok=True)

    @app.get("/api/worker/me")
    def me():
        return jsonify(g.device)

    @app.get("/api/device/cases")
    def device_cases():
        return jsonify(cases=store.cases())

    @app.post("/api/worker/claim")
    def claim():
        return jsonify(job=store.claim(g.device["id"]))

    @app.post("/api/worker/jobs/<job_id>")
    def complete(job_id):
        data = body()
        store.finish(job_id, g.device["id"], result=data.get("result"), error=data.get("error"))
        return jsonify(ok=True)

    return app


def service_password():
    """Read a deployment secret once. Keep credentials out of subprocess environments."""
    password = os.environ.pop("OPHANIM_LAB_PASSWORD", None)
    secret = os.environ.pop("OPHANIM_LAB_PASSWORD_FILE", None)
    if secret is None:
        return password or ""
    if password is not None:
        raise RuntimeError("Set only one of OPHANIM_LAB_PASSWORD and OPHANIM_LAB_PASSWORD_FILE.")
    try:
        value = Path(secret).read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, ValueError):
        raise RuntimeError("Cannot read the lab password file.") from None
    if not value.strip():
        raise RuntimeError("The lab password file is empty.")
    return value


def main():
    from waitress import serve

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--data", type=Path, required=True, help="Private directory outside the repository")
    parser.add_argument("--owner-preview", action="store_true",
                        help="Disable password checks ONLY behind an authenticated, owner-only preview gateway")
    parser.add_argument("--demo", action="store_true", help="Add synthetic examples to a new lab")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        app = create_app(args.data, args.owner_preview, args.demo, password=service_password())
    except RuntimeError as error:
        parser.error(str(error))
    serve(app, host=args.host, port=args.port, threads=6, max_request_body_size=MAX_FILE + 65536)


if __name__ == "__main__":
    main()

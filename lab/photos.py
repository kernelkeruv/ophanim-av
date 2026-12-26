"""Owner-only Google Photos Picker. Tokens and media URLs stay on the server."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from threading import Lock
from urllib.parse import quote, urlencode, urlsplit

from cloud_media import safe_export_path
from store import KINDS, MAX_FILE, Problem, new_id


API = "photospicker.googleapis.com"
MAX_ITEMS = 200
MAX_SESSIONS = 8
MAX_JSON = 2 * 1024**2
INVALID = "Google Photos returned an unexpected response. Start a new selection."
EXPIRED = "This Google Photos selection has expired. Start a new selection."


@dataclass
class _Session:
    remote: str
    expires: float
    interval: int = 3
    poll_until: float = math.inf
    next_poll: float = 0
    files: dict | None = None
    lock: Lock = field(default_factory=Lock)


_sessions = {}
_guard = Lock()
_refresh_guard = Lock()
_cache = None
_fields = {"client_id", "client_secret", "refresh_token"}
_bearer = re.compile(r"[a-zA-Z0-9._~+/-]+=*")


def _credentials():
    filename = os.getenv("OPHANIM_LAB_PHOTOS_TOKEN_FILE")
    if filename:
        try:
            path = Path(filename).expanduser()
            if path.is_file() and not path.is_symlink():
                with path.open("rb") as stream:
                    raw = stream.read(8193)
                    mode = os.fstat(stream.fileno()).st_mode
                if len(raw) <= 8192:
                    text = raw.decode("ascii").strip()
                    if _bearer.fullmatch(text):
                        return text
                    if os.name == "posix" and mode & 0o077:
                        raise Problem("Restrict the Google Photos credential file to the server account.", 503)
                    config = json.loads(text)
                    if (isinstance(config, dict) and set(config) == _fields
                            and all(isinstance(v, str) and re.fullmatch(r"[!-~]{1,4096}", v)
                                    for v in config.values())):
                        return config
        except (OSError, RuntimeError, ValueError):
            pass
    raise Problem("Configure Google Photos Picker credentials on the server.", 503)


def _renew(config):
    body = urlencode(dict(config, grant_type="refresh_token")).encode()
    try:
        connection = HTTPSConnection("oauth2.googleapis.com", timeout=15)
        try:
            connection.request("POST", "/token", body=body,
                               headers={"Content-Type": "application/x-www-form-urlencoded"})
            with connection.getresponse() as response:
                if response.status == 200:
                    raw = response.read(16385)
                    if len(raw) <= 16384:
                        data = json.loads(raw)
                        token, ttl = data["access_token"], data["expires_in"]
                        if (isinstance(token, str) and len(token) <= 8192 and _bearer.fullmatch(token)
                                and type(ttl) is int and ttl > 0
                                and str(data.get("token_type", "Bearer")).lower() == "bearer"):
                            return token, min(ttl, 3600) - min(60, ttl / 5)
        finally:
            connection.close()
    except (OSError, HTTPException, KeyError, TypeError, ValueError, RecursionError):
        pass
    raise Problem("Could not renew Google Photos access. Check the server credentials or authorize again.", 503)


def _token():
    global _cache
    with _refresh_guard:
        config = _credentials()
        if isinstance(config, str):
            _cache = None
            return config
        # One cache entry. Rotating credentials invalidates it immediately.
        key = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).digest()
        now = time.monotonic()
        if _cache and _cache[0] == key and now < _cache[1]:
            return _cache[2]
        _cache = None
        token, lifetime = _renew(config)
        _cache = key, now + lifetime, token
        return token


def enabled() -> bool:
    try:
        _credentials()
        return True
    except Problem:
        return False


@contextmanager
def _request(host, path, method="GET", body=None):
    # Use a direct TLS connection. Never forward authorization across a redirect.
    global _cache
    token = _token()
    headers = {"Authorization": "Bearer " + token}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        connection = HTTPSConnection(host, timeout=20)
        try:
            connection.request(method, path, body=body, headers=headers)
            with connection.getresponse() as response:
                if response.status in (401, 403):
                    if response.status == 401:
                        with _refresh_guard:
                            if _cache and _cache[2] == token:
                                _cache = None
                    raise Problem("Check the Picker permission and retry. Renew expired credentials if needed.", 503)
                if response.status in (404, 410):
                    raise Problem(EXPIRED, 410)
                if response.status == 429:
                    raise Problem("Google Photos is busy. Try again later.", 429)
                if response.status != 200 and not (method == "DELETE" and response.status == 204):
                    raise Problem("Google Photos could not complete this request. Try again.", 502)
                yield response
        finally:
            connection.close()
    except (OSError, HTTPException, ValueError):
        raise Problem("The Google Photos transfer failed. Check your connection and try again.", 502) from None


def _api(path, method="GET", payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    with _request(API, "/v1/" + path, method, body) as response:
        if method == "DELETE":
            return
        data = response.read(MAX_JSON + 1)
    if len(data) <= MAX_JSON:
        try:
            result = json.loads(data)
            if isinstance(result, dict):
                return result
        except (ValueError, RecursionError):
            pass
    raise Problem(INVALID, 502)


def _url(value, *, picker=False):
    if (not isinstance(value, str) or len(value) > 8192 or not value.isascii()
            or not value.isprintable() or " " in value or "\\" in value):
        raise Problem(INVALID, 502)
    try:
        parts = urlsplit(value)
    except ValueError:
        raise Problem(INVALID, 502) from None
    host = r"photos\.google\.com" if picker else r"lh[1-6]\.googleusercontent\.com"
    if (parts.scheme != "https" or not re.fullmatch(host, parts.netloc) or parts.fragment
            or not parts.path.startswith("/") or parts.path.startswith("//") or (parts.query and not picker)):
        raise Problem(INVALID, 502)
    return parts


def _seconds(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,10}(?:\.\d{1,9})?s", value):
        raise Problem(INVALID, 502)
    return float(value[:-1])


def _timing(session, data):
    config = data.get("pollingConfig", {})
    if not isinstance(config, dict):
        raise Problem(INVALID, 502)
    if "expireTime" in data:
        try:
            lifetime = datetime.fromisoformat(data["expireTime"]).timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            raise Problem(INVALID, 502) from None
        session.expires = min(session.expires, time.monotonic() + lifetime)
    if "pollInterval" in config:
        session.interval = max(1, math.ceil(_seconds(config["pollInterval"])))
    if "timeoutIn" in config:
        session.poll_until = min(session.poll_until, time.monotonic() + _seconds(config["timeoutIn"]))
    if time.monotonic() >= min(session.expires, session.poll_until):
        raise Problem(EXPIRED, 410)
    session.next_poll = time.monotonic() + session.interval


def _session(session_id, *, remove=False):
    with _guard:
        session = _sessions.get(session_id) if isinstance(session_id, str) else None
        if session is None or time.monotonic() >= session.expires:
            raise Problem(EXPIRED, 410)
        if remove:
            del _sessions[session_id]
        return session


def start() -> dict:
    with _guard:
        for key, session in list(_sessions.items()):
            if time.monotonic() >= session.expires:
                del _sessions[key]
        if len(_sessions) >= MAX_SESSIONS:
            raise Problem("Close a previous Google Photos selection before starting another.", 429)
    data = _api("sessions", "POST", {"pickingConfig": {"maxItemCount": str(MAX_ITEMS)}})
    remote = data.get("id")
    if (not isinstance(remote, str) or not remote.isascii() or remote in ("", ".", "..")
            or "/" in remote or len(remote) > 2048):
        raise Problem(INVALID, 502)
    picker = _url(data.get("pickerUri"), picker=True)
    session = _Session(remote, time.monotonic() + 45 * 60)
    _timing(session, data)
    key = new_id()
    with _guard:
        if len(_sessions) >= MAX_SESSIONS:
            raise Problem("Too many Google Photos selections. Try again later.", 429)
        _sessions[key] = session
    return {"id": key, "url": picker.geturl(), "interval": session.interval}


def _selected(session):
    files = {}
    count = 0
    params = {"sessionId": session.remote, "pageSize": 100}
    for _ in range(8):
        page = _api("mediaItems?" + urlencode(params))
        rows = page.get("mediaItems", [])
        if not isinstance(rows, list) or len(rows) > 100:
            raise Problem(INVALID, 502)
        count += len(rows)
        if count > MAX_ITEMS:
            raise Problem("Choose at most 200 photos and videos.", 413)
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("mediaFile"), dict):
                raise Problem(INVALID, 502)
            media = row["mediaFile"]
            name = media.get("filename")
            kind = {"PHOTO": "image", "VIDEO": "video"}.get(str(row.get("type")))
            if (not kind or not safe_export_path(name) or "/" in name or len(name) > 255 or not name.isprintable()
                    or KINDS.get(Path(name).suffix.lower()) != kind):
                continue
            if kind == "video":
                info = media.get("mediaFileMetadata", {})
                status = info.get("videoMetadata", {}) if isinstance(info, dict) else None
                if not isinstance(status, dict) or status.get("processingStatus", "READY") != "READY":
                    continue
            base = _url(media.get("baseUrl"))
            files[new_id()] = (name, kind, base)
        token = page.get("nextPageToken")
        if not token:
            return files
        if not isinstance(token, str) or len(token) > 4096 or not token.isascii():
            raise Problem(INVALID, 502)
        params["pageToken"] = token
    raise Problem("Choose fewer photos and videos at a time.", 413)


def list_files(session_id) -> dict:
    session = _session(session_id)
    with session.lock:
        if session.files is None:
            if time.monotonic() >= session.poll_until:
                raise Problem(EXPIRED, 410)
            if time.monotonic() >= session.next_poll:
                data = _api("sessions/" + quote(session.remote, safe=""))
                if data.get("mediaItemsSet") is True:
                    session.files = _selected(session)
                else:
                    _timing(session, data)
        files = [{"id": key, "name": name, "kind": kind}
                 for key, (name, kind, _) in (session.files or {}).items()]
        return {"ready": session.files is not None, "files": files, "interval": session.interval}


def import_file(store, case_id, session_id, file_id) -> dict:
    session = _session(session_id)
    if not isinstance(file_id, str) or not session.files or file_id not in session.files:
        raise Problem("Choose an item from the current Google Photos selection.", 404)
    name, kind, base = session.files[file_id]
    suffix = "=dv" if kind == "video" else "=d"
    delivery = "Transcoded video" if kind == "video" else "Photo without location metadata"
    with _request(base.netloc, base.path + suffix) as response:
        content = response.getheader("Content-Type", "").split(";")[0].strip().lower()
        if content != "application/octet-stream" and not content.startswith(kind + "/"):
            raise Problem("Google Photos did not return the selected media. Try again later.", 502)
        size = response.getheader("Content-Length")
        if size is not None:
            if not re.fullmatch(r"[0-9]{1,19}", size) or not 0 < int(size) <= MAX_FILE:
                raise Problem("Choose a nonempty Google Photos item up to 2 GiB.", 413)
            size = int(size)
        return store.ingest(case_id, name, stream=response, source="Google Photos", expected_size=size,
                            provenance={"path": name, "download": delivery})


def close(session_id) -> None:
    session = _session(session_id, remove=True)
    _api("sessions/" + quote(session.remote, safe=""), "DELETE")

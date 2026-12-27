"""Outbound-only companion for a paired OphanimAV lab. See device.py --help."""
from __future__ import annotations

import argparse
import getpass
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from email.utils import collapse_rfc2231_value
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" if (ROOT / "src").is_dir() else ROOT))
from catalog_schema import LIBRARY_EXTENSIONS, init_db, init_review
from cloud_media import MediaItem, import_media, safe_export_path
from store import MAX_FILE


def config_file():
    return Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config") / "ophanim-av" / "lab-device.json"


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{24}", value):
        raise ValueError("Use the full ID shown in the lab.")
    return value


def media_name(name):
    if not safe_export_path(name) or "/" in name or Path(name).suffix.lower() not in LIBRARY_EXTENSIONS:
        raise ValueError("Choose a supported media file with a plain filename.")
    return name


class Device:
    def __init__(self, url, token):
        parsed = urlsplit(url)
        local = parsed.hostname in ("127.0.0.1", "localhost", "::1")
        if (not parsed.hostname or parsed.port == 0 or parsed.username is not None or parsed.query or parsed.fragment
                or parsed.path not in ("", "/") or "\\" in url or any(c.isspace() for c in url)
                or not (parsed.scheme == "https" or local and parsed.scheme == "http")):
            raise ValueError("Enter the lab's HTTPS origin. Plain HTTP is only permitted on loopback.")
        if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,256}", token):
            raise ValueError("Enter the token shown when adding the device.")
        self.host, self.port = parsed.hostname, parsed.port
        host = f"[{self.host}]" if ":" in self.host else self.host.encode("idna").decode("ascii")
        self.origin = f"{parsed.scheme}://{host}" + (f":{self.port}" if self.port else "")
        self.connection = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        self.token = token

    @classmethod
    def paired(cls):
        config = config_file()
        if not config.is_file() or config.is_symlink():
            raise ValueError("Run the pair command first.")
        with config.open(encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise ValueError("Restrict lab-device.json to its owner or pair this device again.")
            data = json.load(stream)
        return cls(data["url"], data["token"])

    @contextmanager
    def request(self, method, path, body=None, headers=None):
        # http.client verifies TLS by default and never forwards credentials to redirects.
        with closing(self.connection(self.host, self.port, timeout=90)) as connection:
            auth = {"Authorization": f"Bearer {self.token}", **(headers or {})}
            connection.request(method, path, body=body, headers=auth)
            with connection.getresponse() as response:
                if not 200 <= response.status < 300:
                    detail = {401: "Pair the device again.", 403: "Check sharing with this device.",
                              404: "Check the lab URL and ID.", 413: "Select a file up to 2 GiB.",
                              422: "The file failed verification. Check the original and try again."}
                    if response.status == 409 and path.endswith("/original"):
                        detail[409] = "The stored original failed SHA-256 verification."
                    raise OSError(f"Lab request failed (HTTP {response.status}). " +
                                  detail.get(response.status, "Check the lab and try again."))
                yield response

    def api(self, path, payload=None):
        data = json.dumps(payload, allow_nan=False).encode() if payload is not None else None
        with self.request("GET" if data is None else "POST", path, data, {"Content-Type": "application/json"}) as response:
            return json.loads(response.read(4 * 1024**2) or b"{}")

    def upload(self, case, path):
        endpoint = f"/api/cases/{identifier(case)}/evidence"
        path = Path(path).expanduser()
        name = media_name(path.name)
        if not path.is_file():
            raise ValueError("Select a local file to upload.")
        boundary = secrets.token_hex(24)
        quoted = name.replace('"', '\\"')
        head = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{quoted}"\r\n'
                'Content-Type: application/octet-stream\r\n\r\n').encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_FILE:
                raise ValueError("Choose a nonempty file of up to 2 GiB.")
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)

            def parts():
                yield head
                remaining = info.st_size
                while remaining:
                    chunk = stream.read(min(1024**2, remaining))
                    if not chunk:
                        raise OSError("The file changed during upload.")
                    remaining -= len(chunk)
                    yield chunk
                yield tail

            headers = {"Content-Type": f"multipart/form-data; boundary={boundary}",
                       "Content-Length": str(len(head) + info.st_size + len(tail)),
                       "X-Content-SHA256": digest}
            with self.request("POST", endpoint, parts(), headers) as response:
                return json.loads(response.read(65536))

    @contextmanager
    def original(self, evidence, expected=None):
        with self.request("GET", f"/api/evidence/{identifier(evidence)}/original") as response:
            size = int(response.getheader("Content-Length", "0"))
            sha = response.getheader("X-Content-SHA256", "")
            if (not 0 < size <= MAX_FILE or not re.fullmatch("[a-f0-9]{64}", sha)
                    or (expected is not None and expected != sha)):
                raise ValueError("The original size or digest is missing or inconsistent.")
            # Prefer the UTF-8 filename* over an ASCII fallback when both are present.
            params = response.headers.get_params([], header="content-disposition")
            name = next((collapse_rfc2231_value(v) for k, v in reversed(params) if k == "filename"), None)

            class Reader:
                received = 0

                def read(self, count):
                    chunk = response.read(count)
                    self.received += len(chunk)
                    if self.received > size:
                        raise OSError("The download exceeds the advertised size.")
                    digest.update(chunk)
                    return chunk

            @contextmanager
            def verified():
                yield Reader()
                if digest.hexdigest() != sha:
                    raise OSError("SHA-256 verification failed. The original was not saved.")

            digest = hashlib.sha256()
            yield MediaItem(media_name(name), size, None, verified)

    def pull(self, evidence, derived, folder=None, expected=None):
        with self.original(evidence, expected) as item:
            if folder is not None:
                folder.mkdir(parents=True, exist_ok=True, mode=0o700)
                target = folder / item.relative
                with tempfile.NamedTemporaryFile(dir=folder, delete_on_close=False) as temp:
                    with item.open_stream() as source:
                        shutil.copyfileobj(source, temp, length=1024**2)
                    if temp.tell() != item.size:
                        raise OSError("The original is incomplete.")
                    temp.close()
                    os.link(temp.name, target)
                return target
            db = derived.expanduser().resolve() / "catalog.sqlite3"
            db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with closing(init_db(db)) as conn:
                init_review(conn)
            result = import_media(db, "OphanimAV Lab", [item], lambda: False, lambda *_: None)
            if result.errors:
                raise OSError(result.errors[0])
            return result.paths[0]

    def work_once(self):
        from analysis import AnalysisError, analyze

        job = self.api("/api/worker/claim", {})["job"]
        if job is None:
            return None
        endpoint = f"/api/worker/jobs/{identifier(job['id'])}"
        try:
            if job["stage"] not in ("inspect", "context", "objects", "speech") or not job["sha256"]:
                raise ValueError("Invalid job.")
            with tempfile.TemporaryDirectory(prefix="ophanim-job-") as folder:
                path = self.pull(job["evidence_id"], None, Path(folder), job["sha256"])
                result = analyze(path, job["stage"])
        except KeyboardInterrupt:
            self.api(endpoint, {"error": "Stopped on the device."})
            raise
        except Exception as exc:
            # Decoder failures and OS errors may contain private local paths.
            message = str(exc) if isinstance(exc, AnalysisError) else "Could not download, verify or process this job."
            self.api(endpoint, {"error": message})
            print(message, file=sys.stderr)
            return False
        self.api(endpoint, {"result": result})
        print(f"Finished {job['stage']} for {job['evidence_id']}.")
        return True


def pair(url):
    token = getpass.getpass("Device token from the lab: ").strip()
    device = Device(url, token)
    account = device.api("/api/worker/me")
    identifier(account["id"])
    target = config_file()
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=target.parent, delete_on_close=False) as temp:
        json.dump({"url": url, "token": token}, temp)
        temp.close()
        os.replace(temp.name, target)
    print(f"Paired device {account['id']}.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("pair", help="Save the token issued in the lab").add_argument("--url", required=True)
    commands.add_parser("cases", help="Show available case IDs").add_argument("--json", action="store_true")
    push = commands.add_parser("upload", help="Send selected originals to one case")
    push.add_argument("--case", required=True)
    push.add_argument("--expect-url", help="Require the lab origin confirmed in the player")
    push.add_argument("files", nargs="+", type=Path)
    pull = commands.add_parser("pull", help="Download a shared original by its evidence ID")
    pull.add_argument("id")
    destination = pull.add_mutually_exclusive_group()
    destination.add_argument("--folder", type=Path, help="Save outside the player library")
    destination.add_argument("--derived", type=Path, default=os.getenv("OPHANIM_AV_DERIVED") or "./derived",
                             help="OphanimAV library directory")
    commands.add_parser("work", help="Process jobs assigned to this device").add_argument(
        "--once", action="store_true", help="Check for one job, then exit")
    args = parser.parse_args(argv)
    try:
        if args.action == "pair":
            pair(args.url)
            return 0
        device = Device.paired()
        if args.action == "cases":
            rows = device.api("/api/device/cases")["cases"]
            if args.json:
                print(json.dumps({"url": device.origin, "cases": rows}))
            else:
                for row in rows:
                    print(identifier(row["id"]), row["title"], row["reference"])
        elif args.action == "upload":
            if args.expect_url is not None and args.expect_url != device.origin:
                raise ValueError("The paired lab changed. Review the upload destination again.")
            for path in args.files:
                result = device.upload(args.case, path)
                status = "Already in case" if result["duplicate"] else "Uploaded"
                print(f"{status} {path.name} (evidence {identifier(result['id'])})")
        elif args.action == "pull":
            print(device.pull(args.id, args.derived, args.folder))
        elif args.action == "work":
            while True:
                result = device.work_once()
                if args.once:
                    if result is None:
                        print("No assigned jobs.")
                    return int(result is False)
                if result is None:
                    time.sleep(5)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, sqlite3.Error, http.client.HTTPException, EOFError, ImportError) as error:
        print(str(error), file=sys.stderr)
        return 1
    except (KeyError, TypeError):
        print("Invalid lab response or configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

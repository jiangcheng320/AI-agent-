"""Loopback-only authenticated viewer for saved management snapshots."""
import argparse
import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import secrets
import sys

from .management_html import MAX_BYTES, _invalid, _unique, render
from .runtime_health import runtime_snapshot


class Viewer(HTTPServer):
    def __init__(self, snapshot, scheduler_db=None, *, port=8765, password, stale_seconds=180):
        if type(port) is not int or not 0 <= port <= 65535:
            raise ValueError("invalid port")
        if not isinstance(password, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", password):
            raise ValueError("a strong local session password is required")
        if type(stale_seconds) is not int or not 1 <= stale_seconds <= 86400:
            raise ValueError("invalid heartbeat threshold")
        self.snapshot_path = Path(snapshot).absolute()
        self.scheduler_db = None if scheduler_db is None else Path(scheduler_db).absolute()
        self.stale_seconds = stale_seconds
        self.credential = "Basic " + base64.b64encode(("admin:" + password).encode("ascii")).decode("ascii")
        super().__init__(("127.0.0.1", port), Handler)
        self.authority = f"127.0.0.1:{self.server_port}"

    def get_request(self):
        conn, address = super().get_request()
        conn.settimeout(3)
        return conn, address

    def page(self):
        path = self.snapshot_path
        if path.is_symlink() or not path.is_file():
            raise ValueError("snapshot unavailable")
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("snapshot too large")
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid)
        runtime = None if self.scheduler_db is None else runtime_snapshot(self.scheduler_db, stale_seconds=self.stale_seconds)
        return render(doc, runtime).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "LocalManagement"
    sys_version = ""

    def log_message(self, *args):
        pass  # Never log credentials, paths or arbitrary request content.

    def reply(self, status, body=b"", *, html=False, challenge=False):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8" if html else "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.send_header("Connection", "close")
        if challenge:
            self.send_header("WWW-Authenticate", 'Basic realm="Local management", charset="UTF-8"')
        self.end_headers()
        if getattr(self, "command", None) != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        self.reply(code, b"Request refused")

    def do_GET(self):
        authority = self.server.authority
        if (self.headers.get_all("Host") != [authority]
                or self.headers.get_all("Origin") not in (None, ["http://" + authority])
                or self.headers.get_all("Sec-Fetch-Site") not in (None, ["same-origin"], ["none"])
                or self.headers.get_all("Content-Length") not in (None, ["0"])
                or self.headers.get_all("Transfer-Encoding") is not None):
            self.reply(403, b"Request refused")
            return
        auth = self.headers.get_all("Authorization")
        if (not auth or len(auth) != 1 or not auth[0].isascii() or len(auth[0]) > 256
                or not secrets.compare_digest(auth[0], self.server.credential)):
            self.reply(401, b"Authentication required", challenge=True)
            return
        if self.path != "/":
            self.reply(404, b"Not found")
            return
        try:
            page = self.server.page()
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            self.reply(503, b"Snapshot unavailable or invalid")
            return
        self.reply(200, page, html=True)

    def do_POST(self):
        self.reply(405, b"Read only")

    do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = do_POST


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--scheduler-db", type=Path)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--stale-seconds", type=int, default=180)
    args = parser.parse_args(argv)
    password = secrets.token_urlsafe(32)
    try:
        with Viewer(args.snapshot, args.scheduler_db, port=args.port, password=password,
                    stale_seconds=args.stale_seconds) as server:
            print(f"Local only: http://{server.authority}/\nUsername: admin\nSession password: {password}", file=sys.stderr, flush=True)
            print("Saved snapshot re-read on each request; no remote access or control.", file=sys.stderr, flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError):
        print("Local viewer could not start", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Serve Models in the Codex desktop browser panel on a private loopback URL."""

import argparse
import json
import os
import secrets
import sqlite3
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from uuid import UUID

from models_data import get_snapshot
from journal import read_snapshot


HERE = Path(__file__).resolve().parent
STATIC = {
    "": ("index.html", "text/html; charset=utf-8"),
    "app.js": ("app.js", "text/javascript; charset=utf-8"),
    "insights.js": ("insights.js", "text/javascript; charset=utf-8"),
    "history.js": ("history.js", "text/javascript; charset=utf-8"),
    "styles.css": ("styles.css", "text/css; charset=utf-8"),
}


class ModelsServer(ThreadingHTTPServer):
    def __init__(self, session_root, thread_id):
        super().__init__(("127.0.0.1", 0), ModelsHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.prefix = f"/{secrets.token_urlsafe(24)}/"
        self.last_request = time.monotonic()
        self.session_root = session_root
        self.thread_id = thread_id
        self.initial_host = "codex"
        self.snapshot = None
        self.snapshot_at = 0
        self.snapshot_lock = threading.Lock()

    def models(self, host="codex"):
        with self.snapshot_lock:
            if time.monotonic() - self.snapshot_at > 3 or self.snapshot is None or self.snapshot["host"]!=host:
                self.snapshot = get_snapshot(self.session_root, self.thread_id if host==self.initial_host else None,host)
                self.snapshot_at = time.monotonic()
            return json.dumps(self.snapshot, ensure_ascii=False).encode()


class ModelsHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            self.handle_panel()
        except (BrokenPipeError, ConnectionResetError):
            return
        except (OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, ValueError):
            self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)

    def handle_panel(self):
        path = urlsplit(self.path).path
        if self.headers.get("Host") != self.server.host or not path.startswith(self.server.prefix):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        self.server.last_request = time.monotonic()
        route = path[len(self.server.prefix):]
        if route == "api/models":
            host=parse_qs(urlsplit(self.path).query).get("host",[self.server.initial_host])[0]
            if host not in ("codex","agy","claude"):
                return self.send_error(400)
            self.write_response(self.server.models(host), "application/json; charset=utf-8")
        elif route in ("api/simulate", "api/trends"):
            try:
                params = dict(parse_qs(urlsplit(self.path).query, max_num_fields=12))
                if any(len(v) != 1 or len(v[0]) > 80 for v in params.values()):
                    return self.send_error(400)
                args = {k: v[0] for k, v in params.items()}
                if route == "api/simulate":
                    from simulation import simulate
                    result = simulate(self.server.session_root.parent, args)
                else:
                    from trends import report
                    if set(args) != {"host", "task", "days"} or args["days"] not in ("7","30"):
                        return self.send_error(400)
                    result = report(args["host"], args["task"], int(args["days"]))
            except ValueError:
                return self.send_error(400)
            self.write_response(json.dumps(result, ensure_ascii=False, allow_nan=False).encode(), "application/json; charset=utf-8")
        elif route.startswith("api/decision/"):
            from urllib.parse import unquote
            snap = read_snapshot(unquote(route[13:]))
            self.write_response(json.dumps(snap, ensure_ascii=False).encode(), "application/json; charset=utf-8")
        elif route in STATIC:
            file, mime = STATIC[route]
            self.write_response((HERE / file).read_bytes(), mime)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def write_response(self, content, content_type):
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thread", type=UUID, help="Codex conversation ID. Auto-select recent when omitted.")
    parser.add_argument("--host", choices=("codex","agy","claude"), default="codex")
    args = parser.parse_args()
    codex_home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    # Codex replaces its versioned plugin cache during reinstall. Keep subprocesses in a stable directory.
    os.chdir(Path.home())
    with ModelsServer(codex_home / "sessions", str(args.thread) if args.thread else None) as server:
        server.initial_host=args.host
        print(f"http://{server.host}{server.prefix}?host={args.host}", flush=True)
        server.timeout = 2
        try:
            while time.monotonic() - server.last_request < 900:
                server.handle_request()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()

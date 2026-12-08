#!/usr/bin/env python3
"""Lightweight HTTP server exposing AI usage JSON, dashboard, and APK download."""

from __future__ import annotations

import json
import os
import signal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from usage_aggregator import SPEC_VERSION, SnapshotStore, UsageAggregator


HERE = Path(__file__).resolve().parent
DASHBOARD_HTML = HERE / "dashboard.html"
DEFAULT_APK_PATH = HERE.parent / "android" / "dist" / "ai-usage-widget.apk"


def make_handler(store: SnapshotStore, apk_path: Path):
    class UsageHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            if os.environ.get("AI_USAGE_QUIET") == "1":
                return
            super().log_message(fmt, *args)

        def _send_bytes(
            self,
            status: int,
            content_type: str,
            body: bytes,
            extra_headers: dict[str, str] | None = None,
            send_body: bool = True,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if send_body:
                self.wfile.write(body)

        def _send_json(self, status: int, payload: dict, send_body: bool = True) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, "application/json; charset=utf-8", body, send_body=send_body)

        def do_HEAD(self) -> None:
            self._handle(send_body=False)

        def do_GET(self) -> None:
            self._handle(send_body=True)

        def _handle(self, send_body: bool) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "spec_version": SPEC_VERSION,
                        "host": os.uname().nodename,
                        "apk_available": apk_path.exists(),
                    },
                    send_body=send_body,
                )
                return

            if path == "/api/usage":
                range_key = (qs.get("range") or ["7d"])[0]
                force = (qs.get("force") or ["0"])[0] in ("1", "true", "yes")
                try:
                    snap = store.get(range_key=range_key, force=force)
                    self._send_json(HTTPStatus.OK, snap, send_body=send_body)
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)}, send_body=send_body)
                return

            if path in ("/", "/index.html"):
                if not DASHBOARD_HTML.exists():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "dashboard.html not found"}, send_body=send_body)
                    return
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", DASHBOARD_HTML.read_bytes(), send_body=send_body)
                return

            if path == "/download/ai-usage-widget.apk":
                if not apk_path.exists():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "APK not built yet"}, send_body=send_body)
                    return
                self._send_bytes(
                    HTTPStatus.OK,
                    "application/vnd.android.package-archive",
                    apk_path.read_bytes(),
                    {"Content-Disposition": 'attachment; filename="ai-usage-widget.apk"'},
                    send_body=send_body,
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"}, send_body=send_body)

    return UsageHandler


def run_server(
    host: str = "0.0.0.0",
    port: int = 8787,
    apk_path: Path = DEFAULT_APK_PATH,
    refresh_interval_sec: float = 60.0,
) -> None:
    aggregator = UsageAggregator()
    store = SnapshotStore(aggregator, refresh_interval_sec=refresh_interval_sec)
    store.start()
    server = ThreadingHTTPServer((host, port), make_handler(store, apk_path))

    def _shutdown(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(f"AI Usage server (spec v{SPEC_VERSION}) listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except SystemExit:
        pass
    finally:
        store.stop()
        server.server_close()


if __name__ == "__main__":
    host = os.environ.get("AI_USAGE_HOST", "0.0.0.0")
    port = int(os.environ.get("AI_USAGE_PORT", "8787"))
    apk = Path(os.environ.get("AI_USAGE_APK_PATH", str(DEFAULT_APK_PATH)))
    interval = float(os.environ.get("AI_USAGE_REFRESH_SEC", "60"))
    run_server(host=host, port=port, apk_path=apk, refresh_interval_sec=interval)

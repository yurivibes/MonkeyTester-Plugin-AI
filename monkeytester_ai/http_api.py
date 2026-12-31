"""The HTTP layer: routing, pairing-token auth, body limits and response shapes.
It only calls Gateway methods; the logic lives in gateway.py and its mixins. Split out
of gateway.py, which re-exports make_handler, COPILOT_ROUTES, DOCS_HEADERS,
MAX_BODY_BYTES and CLIENT_TIMEOUT_SECS (patch the limits here, where they are read)."""
from __future__ import annotations

import hmac
import json
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler

from .common import BadRequest, _internal_error, contract_error, error_body

MAX_BODY_BYTES = 20 * 1024 * 1024
CLIENT_TIMEOUT_SECS = 60                # socket timeout per read/write with the HTTP client
DOCS_HEADERS = {
    "Content-Type": "text/html; charset=utf-8",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                               "form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


COPILOT_ROUTES = {
    "/copilot/device/start": "copilot_device_start",
    "/copilot/device/poll": "copilot_device_poll",
    "/copilot/remove": "copilot_remove",
}


def make_handler(gateway):
    class Handler(BaseHTTPRequestHandler):
        server_version = "MonkeyTesterAI"
        timeout = CLIENT_TIMEOUT_SECS  # a stalled client shouldn't hold a thread for long

        def _send(self, status, payload):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_docs(self):
            body = gateway.docs()
            if body is None:
                self._send_error(404, "not_found", "documentation unavailable: README.md not found")
                return
            self.send_response(200)
            for name, value in DOCS_HEADERS.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_error(self, status, code, message, contract=False):
            if contract:
                self._send(status, {"error": message, "code": code})
            else:
                self._send(status, error_body(code, message))

        def _authorized(self, contract=False):
            token = gateway.cfg.token
            if not token:
                return True
            ok = hmac.compare_digest(self.headers.get("Authorization", "").encode(),
                                     f"Bearer {token}".encode())
            if not ok:
                ok = hmac.compare_digest(self.headers.get("X-Plugin-Token", "").encode(),
                                         token.encode())
            if ok:
                return True
            self._send_error(401, "unauthorized", "invalid or missing token", contract)
            return False

        def _read_body(self):
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self.close_connection = True
                self._send_error(411, "invalid_request", "Content-Length required")
                return None
            if length < 0 or length > MAX_BODY_BYTES:
                self.close_connection = True
                self._send_error(413, "body_too_large", f"body exceeds {MAX_BODY_BYTES} bytes")
                return None
            return self.rfile.read(length)

        def do_GET(self):
            try:
                self._get()
            except (BrokenPipeError, ConnectionResetError):
                raise
            except Exception as exc:  # the client always gets an answer it can parse
                self._send(500, _internal_error(exc))

        def _get(self):
            path, _, query = self.path.partition("?")
            if path == "/health":
                self._send(200, gateway.health())
            elif path == "/v1/models":
                if self._authorized():
                    self._send(200, gateway.models())
            elif path == "/models":
                if self._authorized():
                    self._send(200, gateway.models_list())
            elif path == "/config":
                if self._authorized():
                    self._send(200, gateway.config_get())
            elif path == "/docs":
                if self._authorized():
                    self._send_docs()
            elif path in ("/devices", "/actions"):
                if not self._authorized(contract=True):
                    return
                payload = gateway.devices() if path == "/devices" else gateway.actions()
                self._send(200, payload)
            elif path.startswith("/jobs/"):
                if not self._authorized(contract=True):
                    return
                parts = path.split("/")
                if len(parts) != 3:
                    self._send_error(404, "not_found", "not found", contract=True)
                    return
                try:
                    wait = float(urllib.parse.parse_qs(query).get("wait", ["0"])[0])
                except ValueError:
                    self._send_error(400, "bad_request", "wait must be a number of seconds",
                                     contract=True)
                    return
                status, payload = gateway.get_job(parts[2], wait)
                self._send(status, payload)
            else:
                self._send_error(404, "not_found", "not found")

        def do_POST(self):
            path = self.path.split("?")[0]
            if path in COPILOT_ROUTES:
                if not self._authorized():
                    return
                # These routes take no body; a POST without Content-Length is fine.
                if "Content-Length" in self.headers and self._read_body() is None:
                    return
                try:
                    status, reply = getattr(gateway, COPILOT_ROUTES[path])()
                except Exception as exc:  # the client always gets an answer it can parse
                    status, reply = 500, _internal_error(exc)
                self._send(status, reply)
            elif path in ("/v1/chat/completions", "/jobs", "/config"):
                contract = path == "/jobs"
                if not self._authorized(contract=contract):
                    return
                body = self._read_body()
                if body is None:
                    return
                try:
                    if path == "/jobs":
                        status, reply = gateway.start_job(body)
                    elif path == "/config":
                        status, reply = gateway.config_set(body)
                    else:
                        status, reply = gateway.chat(body)
                except BadRequest as exc:
                    status, reply = exc.status, error_body(exc.code, str(exc))
                except (BrokenPipeError, ConnectionResetError):
                    raise
                except Exception as exc:  # the client always gets an answer it can parse
                    status, reply = 500, _internal_error(exc)
                    if contract:
                        status, reply = contract_error(500, "internal_error", reply["error"]["message"])
                self._send(status, reply)
            elif path.startswith("/jobs/") and path.endswith("/cancel"):
                if not self._authorized(contract=True):
                    return
                status, payload = gateway.cancel_job(path.split("/")[2])
                self._send(status, payload)
            else:
                self._send_error(404, "not_found", "not found")

        def _not_allowed(self):
            self._send_error(404, "not_found", "not found")

        do_PUT = do_DELETE = do_HEAD = do_PATCH = do_OPTIONS = _not_allowed

        def log_message(self, fmt, *args):
            print(f"{self.address_string()} {fmt % args}", file=sys.stderr, flush=True)

    return Handler

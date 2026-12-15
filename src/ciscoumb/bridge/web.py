"""HTTP endpoints: health, the CUNI callback and the Stalwart MTA hook."""

from __future__ import annotations

import hmac
import json
import logging
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ciscoumb import __version__
from ciscoumb.bridge.config import Config
from ciscoumb.bridge.cuni import CuniError, parse_event
from ciscoumb.bridge.hook import MtaHook
from ciscoumb.bridge.sync import Bridge

log = logging.getLogger(__name__)

# A 30 MB WAV, the limit in hook.py, is a 42 MB request once in JSON.
MAX_HOOK_BYTES = 45 * 1024 * 1024
LARGE_HOOK_BYTES = 8 * 1024 * 1024
MAX_CUNI_BYTES = 1 << 20
# Longer than Stalwart waits for the hook. Per connection, not per read.
CONNECTION_SECONDS = 180
TOO_LARGE = {
    "action": "reject",
    "response": {"status": 552, "message": "This message is too large for a voice message"},
}


BUSY = {
    "action": "reject",
    "response": {"status": 451, "message": "Another voice message is being processed, try again"},
}
# Parsing a large message takes hundreds of MB, so they take turns. Waiting is not an
# option: the time would come out of Stalwart's timeout.
_large_request = threading.Lock()


def _same(given: str, expected: str) -> bool:
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


class Handler(BaseHTTPRequestHandler):
    server_version = "cisco-umb"
    sys_version = ""
    timeout = 60  # Socket timeout: an idle or stalled client cannot pin a thread.
    config: Config
    bridge: Bridge
    hook: MtaHook

    def setup(self):
        super().setup()
        # The timeout restarts on every byte, so a client trickling data needs this.
        self._cutoff = threading.Timer(CONNECTION_SECONDS, self._cut)
        self._cutoff.daemon = True
        self._cutoff.start()

    def finish(self):
        self._cutoff.cancel()
        super().finish()

    def _cut(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def log_message(self, format, *args):
        # A malformed request gets here before these are set. Only the first path
        # segment is logged, because the CUNI secret is the second.
        path = getattr(self, "path", "")
        log.debug("%s %s", getattr(self, "command", ""), path.split("/")[1] if "/" in path else "")

    def _reply(self, status: int, payload: dict | None = None) -> None:
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _length(self) -> int | None:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return None
        return length if length >= 0 else None

    def _drain(self, length: int) -> None:
        while length > 0:
            chunk = self.rfile.read(min(length, 1 << 20))
            if not chunk:
                return
            length -= len(chunk)

    def do_GET(self):
        if self.path != "/health":
            self._reply(404)
            return
        bridge = self.bridge
        healthy = bridge.last_pass > 0 and bridge.pass_failures == 0 and bridge.directory_ok
        self._reply(
            200 if healthy else 503,
            {
                "status": "ok" if healthy else "degraded",
                "version": __version__,
                "mailboxes": len(bridge.mailboxes),
                "lastPass": bridge.last_pass,
                "failures": bridge.pass_failures,
            },
        )

    def do_POST(self):
        if self.path.startswith("/cuni/"):
            self._cuni(self.path[len("/cuni/") :])
        elif self.path == "/hook":
            self._hook()
        else:
            self._reply(404)

    def _cuni(self, secret: str) -> None:
        if not _same(secret, self.config.cuni_secret):
            self._reply(404)
            return
        length = self._length()
        if length is None or length > MAX_CUNI_BYTES:
            self._reply(413)
            return
        try:
            event = parse_event(self.rfile.read(length))
        except CuniError as err:
            log.warning("ignored CUNI document: %s", err)
            self._reply(200)
            return
        if event.mailbox_id:
            self.bridge.wake(event.mailbox_id)
        self._reply(200)

    def _hook(self) -> None:
        if not _same(self.headers.get("X-Bridge-Token", ""), self.config.hook_token):
            self._reply(403)
            return
        length = self._length()
        if length is None:
            self._reply(400)
            return
        if length > MAX_HOOK_BYTES:
            # Read it all first: Stalwart would see a reply it never finished sending
            # for as a failed request, and tell the sender to try again.
            self._drain(length)
            self._reply(200, TOO_LARGE)
            return
        large = length > LARGE_HOOK_BYTES
        if large and not _large_request.acquire(blocking=False):
            self._drain(length)
            self._reply(200, BUSY)
            return
        try:
            try:
                payload = json.loads(self.rfile.read(length))
            except ValueError:
                self._reply(400)
                return
            if not isinstance(payload, dict):
                self._reply(400)
                return
            self._reply(200, self.hook.handle(payload))
        finally:
            if large:
                _large_request.release()


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # A client hanging up is routine.
            super().handle_error(request, client_address)


def build_server(config: Config, bridge: Bridge, hook: MtaHook) -> ThreadingHTTPServer:
    handler = type(
        "BoundHandler", (Handler,), {"config": config, "bridge": bridge, "hook": hook}
    )
    return Server((config.listen_host, config.listen_port), handler)

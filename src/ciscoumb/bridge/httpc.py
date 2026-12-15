"""Small HTTP client on the standard library, shared by both API clients."""

from __future__ import annotations

import http.client
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass


class HttpError(Exception):
    """An HTTP error status, or a failure to reach the server (status 0)."""

    def __init__(self, status: int, method: str, url: str, body: bytes = b"", reason=""):
        path = url.split("?", 1)[0]
        detail = f": {reason}" if reason else ""
        super().__init__(f"{method} {path} failed with status {status}{detail}")
        self.status = status
        self.body = body


@dataclass
class Response:
    status: int
    headers: dict
    body: bytes


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A followed redirect turns a POST into a GET without its body, which then
    looks like success, and carries the credentials to wherever it points."""

    def redirect_request(self, *args, **kwargs):
        return None


def tls_context(verify: bool, ca_file: str = "") -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=ca_file or None)
    if ca_file:
        # Python 3.13 turned on strict checks that many private CAs do not pass.
        context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


class HttpClient:
    def __init__(self, verify: bool = True, ca_file: str = "", timeout: float = 30):
        self.timeout = timeout
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
            urllib.request.HTTPSHandler(context=tls_context(verify, ca_file)),
        )

    def request(
        self,
        method: str,
        url: str,
        headers: dict | None = None,
        data: bytes | None = None,
        ok: tuple[int, ...] = (200, 201, 202, 204),
    ) -> Response:
        request = urllib.request.Request(
            url, data=data, headers=headers or {}, method=method
        )
        try:
            try:
                with self._opener.open(request, timeout=self.timeout) as reply:
                    response = Response(reply.status, dict(reply.headers), reply.read())
            except urllib.error.HTTPError as err:
                with err:
                    response = Response(err.code, dict(err.headers or {}), err.read())
        except (urllib.error.URLError, OSError, http.client.HTTPException) as err:
            raise HttpError(0, method, url, reason=getattr(err, "reason", err)) from err
        if response.status not in ok:
            raise HttpError(response.status, method, url, response.body)
        return response

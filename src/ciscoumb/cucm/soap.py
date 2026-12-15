"""Minimal SOAP 1.1 helpers shared by the AXL and RisPort70 clients.

We only need a handful of operations, so requests are written by hand instead of
loading Cisco's WSDL files (which are large and must be downloaded from CUCM).
Responses are parsed with defusedxml.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import ssl
import time
from collections.abc import Callable
from xml.etree.ElementTree import Element

import httpx
from defusedxml import ElementTree as ET

from ciscoumb.secrets import SecretRefused

SOAP_ENV = "http://schemas.xmlsoap.org/soap/envelope/"
# After CUCM refuses the API password: longer than CUCM's 30-minute lockout (see AuthGuard).
AUTH_RETRY_SECONDS = 35 * 60

log = logging.getLogger(__name__)


class CucmError(Exception):
    """CUCM returned an error or an unexpected response."""


class CucmAuthError(CucmError, SecretRefused):
    """CUCM refused the API user's password, or the user does not exist (HTTP 401).
    `retry_in`: seconds before AuthGuard lets one request try again."""

    def __init__(self, message: str, *, retry_in: float | None = None) -> None:
        super().__init__(message)
        self.retry_in = retry_in


class CucmForbidden(CucmError):
    """CUCM accepted the password but the API user lacks a role (HTTP 403).
    Not a failed logon, so it is retried like other errors."""


class AuthGuard:
    """Shared by the AXL and RisPort70 clients (same API user). Each refused
    attempt counts toward the account's lockout, in CUCM or, for a user synced
    from LDAP, in AD. So once CUCM has refused the password, nothing is sent for
    AUTH_RETRY_SECONDS; then ONE request tries again (requests go one at a time,
    so requests running together cannot all be refused at once).

    The pause is longer than CUCM's lockout (30 minutes in the Default Credential
    Policy). Cisco UMB therefore adds at most one failure per 35 minutes, which
    cannot lock the account by itself, and it recovers on its own when the lock
    ends (e.g. after someone mistyped the account's password elsewhere: the
    account may also be an admin's login). A changed password is another matter:
    the secret is read at startup, so it needs the secret updated and a restart."""

    def __init__(self, retry_seconds: float = AUTH_RETRY_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self.refused: str | None = None
        self._refused_at = 0.0
        self._retry_seconds = retry_seconds
        self._clock = clock
        self._lock = asyncio.Lock()

    def retry_in(self) -> float | None:
        """Seconds before a request may be sent again; None if the password was not refused."""
        if self.refused is None:
            return None
        return max(0.0, self._refused_at + self._retry_seconds - self._clock())

    def _accepted(self) -> None:
        if self.refused is not None:
            log.warning("CUCM accepts the API user's password again")
            self.refused = None

    async def post(self, client: httpx.AsyncClient, url: str, action: str, body: bytes) -> Element:
        async with self._lock:
            wait = self.retry_in()
            if wait:
                raise CucmAuthError(
                    f"{self.refused} (not sent again for {math.ceil(wait / 60)} minute(s), so that CUCM does not "
                    "lock the account; then one request tries again)",
                    retry_in=wait,
                )
            try:
                element = await post(client, url, action, body)
            except CucmAuthError as exc:
                self.refused, self._refused_at = str(exc), self._clock()
                next_try = time.time() + self._retry_seconds
                log.error(
                    "CUCM refused the API user's password (account locked, or password changed?): nothing is sent "
                    "before %s, then one request tries again",
                    time.strftime("%H:%M", time.localtime(next_try)),
                )
                raise CucmAuthError(str(exc), retry_in=self._retry_seconds) from None
            except CucmForbidden:  # 403: CUCM authenticated the user (a role is missing)
                self._accepted()
                raise
            self._accepted()
            return element


class CucmRateLimited(CucmError):
    """CUCM throttled the request (HTTP 503 or RisPort 'RateControl' fault)."""


class CucmSessionExpired(CucmError):
    """AXL answers 404 when its session cookie has expired; retry without cookies."""


class CucmFault(CucmError):
    """CUCM answered with a SOAP fault (bad query, unknown column, invalid request, ...)."""


class CucmQueryTooLarge(CucmError):
    """AXL refused a result over its size limit (about 8 MB); fetch fewer rows per page."""

    def __init__(self, message: str, suggested_rows: int | None) -> None:
        super().__init__(message)
        self.suggested_rows = suggested_rows


# Faults that mean "try again a bit later".
_RETRYABLE_FAULTS = ("Exceeded allowed rate", "Maximum AXL Memory Allocation Consumed")


def tls_context(ca_pem: str = "") -> ssl.SSLContext:
    """TLS settings for talking to CUCM: the CA set on the config page (`ca_pem`, PEM text),
    else the system's CAs.

    Certificates and host names are always verified. CUCM's self-signed Tomcat
    certificates often lack extensions that Python 3.13+ requires in strict mode,
    so strict mode is turned off; the chain and host name checks stay on.
    """
    try:
        if ca_pem:
            ctx = ssl.create_default_context(cadata=ca_pem)
            # CUCM's own certificate, trusted as such (not a CA's): a partial chain is enough.
            ctx.verify_flags |= getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)
        else:
            ctx = ssl.create_default_context()
    except (OSError, ssl.SSLError, ValueError) as exc:
        where = "the CA certificate set on the config page" if ca_pem else "the system's certificate authorities"
        raise CucmError(f"cannot load {where}: {exc}") from None
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    return ctx


def url_host(host: str) -> str:
    """Host as written in a URL: IPv6 addresses go in brackets."""
    return f"[{host}]" if ":" in host else host


def local(tag: str) -> str:
    """Tag name without its {namespace}."""
    return tag.rsplit("}", 1)[-1]


def children(el: Element, name: str) -> list[Element]:
    return [c for c in el if local(c.tag) == name]


def child(el: Element, name: str) -> Element | None:
    for c in el:
        if local(c.tag) == name:
            return c
    return None


def child_text(el: Element, name: str) -> str | None:
    c = child(el, name)
    if c is None or c.text is None:
        return None
    return c.text.strip()


def find(el: Element, name: str) -> Element | None:
    """First descendant (any depth) with this local name."""
    for d in el.iter():
        if d is not el and local(d.tag) == name:
            return d
    return None


def envelope(body: str, namespaces: dict[str, str]) -> bytes:
    """Wrap an already-escaped XML body in a SOAP 1.1 envelope."""
    ns = "".join(f' xmlns:{prefix}="{uri}"' for prefix, uri in namespaces.items())
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<soapenv:Envelope xmlns:soapenv="{SOAP_ENV}"{ns}>'
        f"<soapenv:Header/><soapenv:Body>{body}</soapenv:Body></soapenv:Envelope>"
    )
    return xml.encode("utf-8")


async def post(client: httpx.AsyncClient, url: str, action: str, body: bytes) -> Element:
    """POST a SOAP request and return the response's <Body> element."""
    response = await client.post(
        url,
        content=body,
        headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": action},
    )
    status = response.status_code
    if status == 401:
        raise CucmAuthError("HTTP 401: CUCM refused the API user (wrong password or unknown user)")
    if status == 403:
        raise CucmForbidden("HTTP 403: CUCM accepted the API user but it lacks a role (see README, CUCM setup)")
    if status == 404:
        raise CucmSessionExpired("HTTP 404 from CUCM")
    if status == 503:
        raise CucmRateLimited("HTTP 503: CUCM is throttling requests")

    try:
        root = ET.fromstring(response.content)
    except ET.ParseError:
        raise CucmError(f"HTTP {status}: the response is not XML") from None

    fault = find(root, "Fault")
    if fault is not None:
        code = child_text(fault, "faultcode") or ""
        message = child_text(fault, "faultstring") or ""
        if "RateControl" in code or any(text in message for text in _RETRYABLE_FAULTS):
            raise CucmRateLimited(f"{code}: {message}")
        if "Query request too large" in message:
            hint = re.search(r"less than\s+(\d+)", message)
            raise CucmQueryTooLarge(message, int(hint.group(1)) if hint else None)
        raise CucmFault(f"SOAP fault {code}: {message}")
    if status >= 400:
        raise CucmError(f"HTTP {status} from CUCM")

    body_el = child(root, "Body")
    if body_el is None:
        raise CucmError("the response has no SOAP Body")
    return body_el

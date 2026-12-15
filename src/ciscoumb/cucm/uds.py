"""Check an end user's password with CUCM's User Data Services (UDS).

GET https://<node>:8443/cucm-uds/user/<user ID> with the user's own HTTP Basic
credentials answers 200 when CUCM accepts them, the same check Jabber does at
login. CUCM verifies the password itself, against AD when LDAP authentication
is enabled, so Cisco UMB never talks to AD with users' passwords.

Each check uses a new HTTP client: no cookie (JSESSIONID) from one user's
login can ever be sent with another user's request.

Details that matter:
- the user ID goes in the path with its "@" as is (CUCM is not known to decode %40);
- CUCM's Tomcat reads Basic credentials as ISO-8859-1, so they are sent in that
  encoding when possible ("é" must arrive as "é"), UTF-8 otherwise;
- HTTP 403 means CUCM accepted the password but the user lacks the "Standard CCM
  End Users" role, which UDS requires.
"""

from __future__ import annotations

import base64
import ssl
from dataclasses import dataclass
from urllib.parse import quote

import httpx
from defusedxml import ElementTree as ET

from ciscoumb.cucm import soap

MAX_FIELD = 256  # longer user IDs or passwords are refused without asking CUCM


class UdsError(soap.CucmError):
    """CUCM could not check the password (unreachable, unexpected answer).
    `delivered` is False only when the password certainly never reached CUCM
    (no connection); otherwise CUCM may have tried it against AD."""

    def __init__(self, message: str, *, delivered: bool = True) -> None:
        super().__init__(message)
        self.delivered = delivered


class UdsNoAccess(Exception):
    """CUCM accepted the password, but the user may not use UDS (HTTP 403: no
    "Standard CCM End Users" role)."""


def basic_auth_header(userid: str, password: str) -> str:
    raw = f"{userid}:{password}"
    try:
        data = raw.encode("iso-8859-1")
    except UnicodeEncodeError:
        data = raw.encode("utf-8")
    return "Basic " + base64.b64encode(data).decode("ascii")


def valid_userid(userid: str) -> bool:
    """A user ID UDS can be asked about: no "/" (unsupported by UDS), no ":" (it
    would split the Basic credentials), no control characters, not too long."""
    return (
        0 < len(userid) <= MAX_FIELD
        and not any(c in "/:\\" or ord(c) < 32 or ord(c) == 127 for c in userid)
    )


@dataclass(frozen=True)
class UdsUser:
    userid: str  # CUCM's spelling of the user ID
    display_name: str


class UdsClient:
    def __init__(
        self,
        host: str,
        *,
        verify: ssl.SSLContext | bool = True,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base = f"https://{soap.url_host(host)}:8443/cucm-uds"
        self._verify = verify
        self._timeout = timeout
        self._transport = transport

    async def authenticate(self, userid: str, password: str) -> UdsUser | None:
        """The user if CUCM accepts this user ID and password, None if it refuses
        them. Raises UdsNoAccess if the password is right but UDS is not allowed."""
        if not valid_userid(userid) or not password or len(password) > MAX_FIELD:
            return None
        if any(ord(c) < 32 or ord(c) == 127 for c in password):
            return None
        url = f"{self.base}/user/{quote(userid, safe='@')}"
        async with httpx.AsyncClient(
            verify=self._verify, timeout=self._timeout, transport=self._transport, follow_redirects=False
        ) as client:
            try:
                response = await client.get(url, headers={"Authorization": basic_auth_header(userid, password)})
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                raise UdsError(f"CUCM UDS unreachable: {exc}", delivered=False) from None
            except httpx.HTTPError as exc:  # sent, but no answer: CUCM may still check it
                raise UdsError(f"CUCM UDS did not answer: {exc!r}") from None
        if response.status_code in (401, 404):
            return None  # wrong password or unknown user
        if response.status_code == 403:
            raise UdsNoAccess(userid)
        if response.status_code != 200:
            raise UdsError(f"CUCM UDS answered HTTP {response.status_code}")
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError:
            raise UdsError("CUCM UDS answered something that is not XML") from None
        name = _text(root, "userName")
        if not name or name.casefold() != userid.casefold():
            # 200 for another user than the one asked for: never accept it.
            raise UdsError("CUCM UDS answered for a different user")
        display = _text(root, "displayName") or " ".join(
            p for p in (_text(root, "firstName"), _text(root, "lastName")) if p
        )
        return UdsUser(name, display or name)

    async def version(self) -> str:
        """UDS version (no credentials needed), for "cisco-umb check"."""
        async with httpx.AsyncClient(verify=self._verify, timeout=self._timeout, transport=self._transport) as client:
            try:
                response = await client.get(f"{self.base}/version")
            except httpx.HTTPError as exc:
                raise UdsError(f"CUCM UDS unreachable: {exc}") from None
        if response.status_code != 200:
            raise UdsError(f"CUCM UDS answered HTTP {response.status_code}")
        try:
            return _text(ET.fromstring(response.content), "version") or "?"
        except ET.ParseError:
            raise UdsError("CUCM UDS answered something that is not XML") from None


def _text(root, name: str) -> str:
    """Text of the first element with this local name, anywhere in the document."""
    for el in root.iter():
        if soap.local(el.tag) == name:
            return (el.text or "").strip()
    return ""

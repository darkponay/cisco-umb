"""Check an application user's password: one AXL request made as that account.

UDS (uds.py) knows end users only. For an application user, such as the
administrator account created when CUCM was installed, Cisco UMB sends ONE AXL
getCCMVersion request with the typed user ID and password. CUCM answers 200
only when it accepts them and the account has an AXL role ("Standard CCM Super
Users" has "Standard AXL API Access").

Why this is not done with AxlClient (Cisco UMB's own AXL client):
- AxlClient retries after a 404 or a 503: here the password leaves Cisco UMB at
  most once, whatever CUCM answers;
- AxlClient's AuthGuard pauses every Cisco UMB job for 35 minutes after a 401:
  an admin's typo must not;
- a new HTTP client for every check, without cookies: no AXL session cookie
  (JSESSIONID) from one person's check is ever sent with another's;
- an invalid user ID or password is refused before anything is sent.

What CUCM's answers mean:
- 200 with a <version>: accepted;
- 401: refused (wrong password, unknown, locked or expired account); CUCM counts
  a wrong password as a failed logon of the account (Credential Policy);
- 403: the password was right but the account has no AXL role; refused too.
  (Whether CUCM 15 answers 401 or 403 for a missing role is still to be seen with
  a real CUCM: both are refusals here, so either is safe.)
- anything else once the request has left: LoginError(delivered=True), since
  CUCM may have checked the password;
- no connection at all: LoginError(delivered=False), the password never left.
The caller decides what to count (see web/sessions.py: LoginThrottle).
"""

from __future__ import annotations

import ssl
from dataclasses import dataclass

import httpx
from defusedxml import ElementTree as ET

from ciscoumb.cucm import soap
from ciscoumb.cucm.uds import MAX_FIELD, basic_auth_header, valid_userid

ACCEPTED = "accepted"
REFUSED = "refused"  # HTTP 401
NO_ROLE = "no_role"  # HTTP 403: password right, no AXL role
INVALID = "invalid"  # not sent: the user ID or password cannot be a CUCM one


class LoginError(soap.CucmError):
    """CUCM could not give a clear answer. `delivered` is False only when the
    password certainly never reached CUCM (no connection)."""

    def __init__(self, message: str, *, delivered: bool = True) -> None:
        super().__init__(message)
        self.delivered = delivered


@dataclass(frozen=True)
class LoginResult:
    outcome: str  # ACCEPTED, REFUSED, NO_ROLE or INVALID
    cucm_version: str | None = None

    @property
    def accepted(self) -> bool:
        return self.outcome == ACCEPTED

    @property
    def sent(self) -> bool:
        """Whether the password reached CUCM (and may count toward its lockout)."""
        return self.outcome != INVALID


def valid_password(password: str) -> bool:
    return 0 < len(password) <= MAX_FIELD and not any(ord(c) < 32 or ord(c) == 127 for c in password)


class AxlLogin:
    """Checks application users' passwords against CUCM's AXL service."""

    def __init__(
        self,
        host: str,
        *,
        version: str = "15.0",
        verify: ssl.SSLContext | bool = True,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = f"https://{soap.url_host(host)}:8443/axl/"
        self._ns = f"http://www.cisco.com/AXL/API/{version}"
        self._action = f'"CUCM:DB ver={version} getCCMVersion"'
        self._verify = verify
        self._timeout = timeout
        self._transport = transport

    async def check(self, userid: str, password: str) -> LoginResult:
        """Send the user ID and password to CUCM once and say what CUCM answered."""
        if not valid_userid(userid) or not valid_password(password):
            return LoginResult(INVALID)
        body = soap.envelope("<ns:getCCMVersion><processNodeName></processNodeName></ns:getCCMVersion>", {"ns": self._ns})
        headers = {
            "Authorization": basic_auth_header(userid, password),
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": self._action,
        }
        async with httpx.AsyncClient(
            verify=self._verify, timeout=self._timeout, transport=self._transport, follow_redirects=False
        ) as client:
            try:
                response = await client.post(self.url, content=body, headers=headers)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                raise LoginError(f"CUCM AXL unreachable: {exc}", delivered=False) from None
            except httpx.HTTPError as exc:  # sent, but no answer: CUCM may still have checked it
                raise LoginError(f"CUCM AXL did not answer: {exc!r}") from None
        if response.status_code == 401:
            return LoginResult(REFUSED)
        if response.status_code == 403:
            return LoginResult(NO_ROLE)
        if response.status_code != 200:
            raise LoginError(f"CUCM AXL answered HTTP {response.status_code}")
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError:
            raise LoginError("CUCM AXL answered HTTP 200 with something that is not XML") from None
        version = soap.find(root, "version")
        if version is None or not (version.text or "").strip():
            raise LoginError("CUCM AXL answered HTTP 200 without a version")  # never accept an unclear answer
        return LoginResult(ACCEPTED, version.text.strip())

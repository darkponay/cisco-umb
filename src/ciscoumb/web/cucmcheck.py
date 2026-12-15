"""CUCM settings tested LIVE before they are kept (the setup wizard, “CUCM Settings”,
“Configuration Site Access”): a value that cannot work is never saved, so nobody is
locked out by a typo.

A test builds a fresh AXL client from the values typed, with its own AuthGuard (once CUCM
refuses the password, nothing more is sent), and runs getCCMVersion and, when asked, the
admin list (cucm/admins.load_admins). Every failure is said (the texts below), with the
field to correct.

The account tested is Cisco UMB's API account, which is also an admin login (see
web/sessions.py): a test goes through the same LoginThrottle as the login page, so that
Cisco UMB never adds more than API_USER_FAILURES refusals in 30 minutes to the account's
count (CUCM locks it after 5). The password is never logged, shown or kept by these
functions.
"""

from __future__ import annotations

import logging
import math
import re
import ssl
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from ciscoumb.config import Config
from ciscoumb.cucm import soap
from ciscoumb.cucm.admins import Admin, Admins, load_admins
from ciscoumb.cucm.axl import AxlClient
from ciscoumb.cucm.logins import valid_password
from ciscoumb.plural import plural
from ciscoumb.web import certs
from ciscoumb.web.sessions import API_USER_FAILURES

if TYPE_CHECKING:
    from ciscoumb.web.certs import CertInfo
    from ciscoumb.web.sessions import Session

log = logging.getLogger(__name__)

TEST_TIMEOUT = 8.0  # per request: a test (several requests) stays under the proxy's 30 seconds

# What a test says.
CHECK_BUSY = "A check with this account is already in progress. Try again in a few seconds."
CHECK_SLOW = "CUCM is not answering yet: the test goes on. Try again in a moment."
PASSWORD_UNUSABLE = "This password contains characters that CUCM does not accept (or it is too long)."
REFUSED = ("CUCM refuses the account {user} or its password (HTTP 401). Check the user ID and the password: after "
           "{failures} refusals in 30 minutes, Cisco UMB no longer tries this account for 30 minutes, so that CUCM "
           "does not lock it.")
NO_AXL_ROLE = ("CUCM accepts the account {user} and its password, but refuses AXL (HTTP 403): give the account the "
               "roles “Standard AXL API Users” and “Standard AXL Read Only API Access” (see the README).")
NO_SQL_ROLE = ("CUCM accepts the account {user}, but refuses its reading of the groups ({reason}): give it "
               "“Standard AXL API Access” instead of “Standard AXL Read Only API Access” (see the README).")
UNTRUSTED = ("The certificate presented by {host} is not recognized ({reason}): paste CUCM's certificate (or the "
             "one of the authority that signed it) into “CUCM Certificate”, or use “Use the Certificate Presented "
             "by CUCM” after comparing its fingerprint.")
NAME_MISMATCH = ("The certificate of {host} is not issued for this name ({reason}): type the exact name of CUCM's "
                 "Tomcat certificate (its FQDN), rather than an IP address or a short name.")
EXPIRED = "The certificate presented by {host} has expired ({reason}): renew CUCM's Tomcat certificate."
UNREACHABLE = "Cisco UMB cannot reach {host} on port 8443 ({reason}): check the name or the address."
NO_ANSWER = "{host} does not answer on port 8443 (timeout): check the name, the address and the firewall."
AXL_INACTIVE = ("{host} does not answer AXL (HTTP 404): activate “Cisco AXL Web Service” on the publisher (Cisco "
                "Unified Serviceability > Tools > Service Activation).")
AXL_FAULT = ("CUCM refuses the AXL request ({reason}): is the AXL version {version} CUCM's (15.0 for CUCM 15) or an "
             "older one?")
RATE_LIMITED = "CUCM is limiting requests right now ({reason}): try again in a minute."
CERT_FAILED = "Cisco UMB cannot read the certificate of {host} (port 8443): {reason}."
CERT_BUSY = "CUCM is not answering yet: try “Use the Certificate Presented by CUCM” again in a moment."
CA_UNREADABLE = "The CUCM certificate typed cannot be loaded ({reason})."
UNEXPECTED = "CUCM answered in an unexpected way ({reason})."


def check_throttled(user: str, minutes: int) -> str:
    """A test refused without sending anything: too many refused passwords for the account."""
    return plural("Too many refused passwords for the account {user}: Cisco UMB no longer tries it for {minutes} "
                  "minute, so that CUCM does not lock it (CUCM locks an account after 5 failures in 30 minutes, "
                  "and it is also a login account).",
                  "Too many refused passwords for the account {user}: Cisco UMB no longer tries it for {minutes} "
                  "minutes, so that CUCM does not lock it (CUCM locks an account after 5 failures in 30 minutes, "
                  "and it is also a login account).", minutes).format(user=user, minutes=minutes)


# The admin list's notes (cucm/admins.py, in English for the logs), as the pages say them.
_NOTES = (
    (re.compile(r"^web\.admin_groups: CUCM has no access control group '(.*)': nobody can log in through it$"),
     "CUCM has no access control group “{name}”: nobody can log in through it."),
    (re.compile(r"^web\.admin_users: '(.*)' is not an active CUCM user$"),
     "“{name}” is not an active CUCM user."),
    (re.compile(r"^(.*): exists as both an application user and an end user in CUCM; left out$"),
     "“{name}” exists in CUCM as both an application user and an end user: it is left out."),
)


def admin_note(note: str) -> str:
    """One of the admin list's notes, as the page words it."""
    for pattern, text in _NOTES:
        match = pattern.match(note)
        if match:
            return text.format(name=match.group(1))
    return note


@dataclass(frozen=True)
class CucmParams:
    """What a test connects with (and the host that would receive the password)."""

    publisher: str
    api_user: str
    axl_version: str
    ca_pem: str = ""

    @property
    def binding(self) -> tuple[str, str]:
        """Where a password would go: a stored (or kept) password is only ever sent to the
        account and the host it was typed for (another, perhaps mistyped, host would get it)."""
        return self.publisher.casefold(), self.api_user.casefold()


SENT_PREFIX = "sent to CUCM: "


def sent_key(user: str) -> str:
    """The throttle's count of an account's refused passwords that CUCM saw (not those only
    typed on the login page)."""
    return SENT_PREFIX + user.casefold()


def params_of(cfg: Config) -> CucmParams:
    c = cfg.cucm
    return CucmParams(c.publisher, c.api_user, c.axl_version, c.ca_pem)


@dataclass
class CheckResult:
    ok: bool
    text: str  # what the page says
    field: str | None = None  # the setting to correct ("password": the password field)
    version: str | None = None  # CUCM's, when AXL answered
    admins: Admins | None = None
    refused: bool = False  # CUCM refused the password (counted by the throttle)
    authenticated: bool = False  # CUCM accepted the password (even if a role is missing)
    busy: bool = False
    detail: str = ""  # English, for the log

    @property
    def admin_list(self) -> list[Admin]:
        return list(self.admins) if self.admins is not None else []

    @property
    def notes(self) -> list[str]:
        return [admin_note(n) for n in (self.admins.notes if self.admins is not None else ())]


def _verify_failure(exc: BaseException) -> str | None:
    """The certificate check's reason, when that is why the connection failed."""
    seen: BaseException | None = exc
    for _hop in range(6):
        if seen is None:
            break
        if isinstance(seen, ssl.SSLCertVerificationError):
            return str(seen.verify_message or seen.reason or seen)
        seen = seen.__cause__ or seen.__context__
    text = str(exc)
    if "CERTIFICATE_VERIFY_FAILED" in text:
        return text.split("certificate verify failed:", 1)[-1].split("(_ssl.c", 1)[0].strip(" :") or text
    return None


def explain(exc: BaseException, stage: str, params: CucmParams) -> CheckResult:
    """What a failed test says: `stage` is "axl" (getCCMVersion) or "admins"."""
    host = params.publisher
    reason = (str(exc) or type(exc).__name__)[:300]
    user = params.api_user
    fix_host = "cucm.publisher"
    if isinstance(exc, soap.CucmAuthError):
        return CheckResult(False, REFUSED.format(user=user, failures=API_USER_FAILURES), field="password",
                           refused=True, detail="password refused")
    if isinstance(exc, soap.CucmForbidden):
        if stage == "admins":
            text = NO_SQL_ROLE.format(user=user, reason="HTTP 403")
        else:
            text = NO_AXL_ROLE.format(user=user)
        return CheckResult(False, text, field="cucm.api_user", authenticated=True, detail=f"{stage}: HTTP 403")
    verify = _verify_failure(exc)
    if verify is not None:
        lowered = verify.lower()
        if "mismatch" in lowered or "not valid for" in lowered:
            return CheckResult(False, NAME_MISMATCH.format(host=host, reason=verify), field=fix_host,
                               detail=f"{stage}: {verify}")
        if "expired" in lowered:
            return CheckResult(False, EXPIRED.format(host=host, reason=verify), field="cucm.ca_pem",
                               detail=f"{stage}: {verify}")
        return CheckResult(False, UNTRUSTED.format(host=host, reason=verify), field="cucm.ca_pem",
                           detail=f"{stage}: {verify}")
    if isinstance(exc, httpx.TimeoutException):
        return CheckResult(False, NO_ANSWER.format(host=host), field=fix_host, detail=f"{stage}: timeout")
    if isinstance(exc, httpx.TransportError):
        return CheckResult(False, UNREACHABLE.format(host=host, reason=reason), field=fix_host,
                           detail=f"{stage}: {reason}")
    if isinstance(exc, soap.CucmRateLimited):
        return CheckResult(False, RATE_LIMITED.format(reason=reason), detail=f"{stage}: {reason}")
    if stage == "axl" and isinstance(exc, soap.CucmError) and "404" in reason:
        return CheckResult(False, AXL_INACTIVE.format(host=host), field="cucm.publisher", detail=f"axl: {reason}")
    if stage == "axl" and isinstance(exc, soap.CucmFault):
        return CheckResult(False, AXL_FAULT.format(reason=reason, version=params.axl_version),
                           field="cucm.axl_version", detail=f"axl: {reason}")
    if stage == "admins" and isinstance(exc, soap.CucmFault):
        return CheckResult(False, NO_SQL_ROLE.format(user=user, reason=reason), field="cucm.api_user",
                           authenticated=True, detail=f"admins: {reason}")
    return CheckResult(False, UNEXPECTED.format(reason=reason), detail=f"{stage}: {reason}")


async def run_check(
    params: CucmParams, password: str, *, groups: tuple[str, ...] | None = None, users: tuple[str, ...] = (),
) -> CheckResult:
    """Test `params` with `password` now: AXL, then the admin list when `groups` is given.
    Never raises: a failure is a CheckResult that says why."""
    try:
        tls = soap.tls_context(params.ca_pem)
    except soap.CucmError as exc:
        return CheckResult(False, CA_UNREADABLE.format(reason=exc), field="cucm.ca_pem", detail=str(exc))
    guard = soap.AuthGuard()  # its own: once CUCM refuses the password, it is not sent again
    axl = AxlClient(params.publisher, params.api_user, password, version=params.axl_version, verify=tls,
                    timeout=TEST_TIMEOUT, guard=guard)
    stage, version = "axl", None
    try:
        version = await axl.ccm_version()
        admins = None
        if groups is not None:
            stage = "admins"
            admins = await load_admins(axl, tuple(groups), tuple(users))
    except Exception as exc:  # said on the page (and logged by the caller, without the password)
        result = explain(exc, stage, params)
        result.version = version
        result.authenticated = result.authenticated or version is not None
        return result
    finally:
        await axl.aclose()
    text = "Connection to CUCM successful: {host} answers AXL (CUCM {version})."
    return CheckResult(True, text.format(host=params.publisher, version=version), version=version,
                       admins=admins, authenticated=True, detail=f"ok (CUCM {version})")


class CucmChecks:
    """The live test, with the login page's throttle (a mixin of AdminViews: self.throttle,
    self._logging_in, self._remember_failures, self._bounded)."""

    async def _live_check(
        self, session: Session, ip: str, params: CucmParams, password: str, *, who: str,
        groups: tuple[str, ...] | None = None, users: tuple[str, ...] = (), wait: float | None = None,
    ) -> CheckResult:
        """run_check, counted as a login of the API account: refused without sending while the
        account (or the client address) has too many recent refusals, one at a time per
        account, and a refused password counts (and is stored, as the login page's)."""
        user = params.api_user
        throttle = self.throttle
        # Its own count: the API account's refused passwords CUCM saw (these tests', and the login
        # page's when it really sent this account's). A name only typed on the login page (nothing
        # sent) counts against that name there, and must not block these tests.
        sent = sent_key(user)
        left = throttle.wait(sent, ip, limit=API_USER_FAILURES)
        if left > 0:
            log.warning("CUCM test of %s by %s from %s refused: too many refused passwords (nothing sent)", user, who,
                        ip)
            return CheckResult(False, check_throttled(user, math.ceil(left / 60)), field="password",
                               detail="throttled")
        if not valid_password(password):
            return CheckResult(False, PASSWORD_UNUSABLE, field="password", detail="unusable password (not sent)")
        flight = user.casefold()
        if flight in self._logging_in or throttle.busy(ip):
            return CheckResult(False, CHECK_BUSY, busy=True, detail="busy")
        self._logging_in.add(flight)
        throttle.start(ip)

        async def work() -> CheckResult:
            started = throttle.now()
            try:
                result = await run_check(params, password, groups=groups, users=users)
            finally:
                throttle.finish(ip)
                self._logging_in.discard(flight)
            # Counted once the test no longer counts as in progress (as the login page does): in
            # the account's own count (kept across a restart) and in the tests' count.
            if result.refused:
                throttle.failed(user, ip, started=started)
                throttle.failed_user(sent, started=started)
                await self._remember_failures(user)
            elif result.authenticated:
                throttle.succeeded(user)
                throttle.succeeded(sent)
                await self._remember_failures(user, cleared=True)
            log.info("CUCM test by %s from %s: %s, account %s: %s", who, ip, params.publisher, user, result.detail)
            return result

        # _bounded waits REFRESH_WAIT_SECONDS at most (under the proxy's timeout).
        result = await self._bounded(session, work(), busy=None, wait=math.inf if wait is None else wait)
        if result is None:
            return CheckResult(False, CHECK_SLOW, busy=True, detail="still running")
        return result

    async def _fetch_chain(self, session: Session, host: str) -> tuple[list[CertInfo] | None, str | None]:
        """The chain `host` presents on 8443 (not trusted), or (None, why not)."""
        async def fetch():
            try:
                return await certs.presented_chain(host)
            except certs.CertError as exc:
                return exc

        found = await self._bounded(session, fetch(), busy=None)
        if found is None:
            return None, CERT_BUSY
        if isinstance(found, certs.CertError):
            log.info("reading the certificate of %s:8443 failed: %s", host, found)
            return None, CERT_FAILED.format(host=host, reason=found)
        log.info("certificate chain read from %s:8443 (not trusted yet): %s", host,
                 ", ".join(c.sha256 for c in found))
        return found, None

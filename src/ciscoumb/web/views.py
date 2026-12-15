"""The config page (HTTPS, behind Apache), for Cisco UMB's admins only.

    GET  /ui/, /ui                Cisco UMB's own address (web.admin_base_url): to the login page, then
                                  About (in setup mode: to the setup wizard)
    GET  /ui/login, POST          log in with a CUCM admin account
    POST /ui/logout
    GET  /ui/admins               who may log in (read from CUCM), read-only
    GET  /ui/settings/cucm, /access, POST .../save   “CUCM Settings”, “Configuration Site Access”
                                  (web/settings.py)
    POST /ui/settings/restart     “Restart Cisco UMB to Apply”
    GET  /ui/setup, POST, /ui/setup/...   the setup wizard, opened by a one-time code (web/setup.py);
                                  in setup mode every other page sends there
    GET  /ui/about                “About” (Help menu, header): the page after login, as CUCM's home
    GET  /ui/help/, /ui/help/<topic>   the online help: Contents, and one topic (“This Page”)
                                  (web/onlinehelp.py)
    GET  /ui/go?to=...            the "Navigation" and "Related Links" menus (fixed targets)
    GET  /ui/session              the inactivity box: seconds left before the session ends (not a use of it)
    POST /ui/session/keepalive    the box's “Continue”: the session counts as used now
    GET  /ui/static/cisco-umb.css
    GET  /ui/static/idle.js       the inactivity box's script, the pages' only one

CUCM's images, <web.admin_base_url>/static/cucm/<file>, are not served here: Apache serves them from
cisco-apps' folder (deploy/apache/cisco-umb-ssl.conf; web/theme.py lists the ones the pages use). The
host's root page, https://<host>/, is cisco-apps' too: it lists Cisco UMB.

The pages copy the look and the navigation of CUCM's administration pages
(header, menu bar, title bar, toolbar, Status box, Find and List, configuration
fieldsets): the menus open with CSS only. The one script, static/idle.js, is CUCM's
inactivity box (“Your Session is about to expire.”), allowed by its exact address.

Apache maps web.admin_base_url (e.g. https://host/umb/) to /ui/ and adds
"X-Cisco-Umb-Https: 1"; requests without it are refused, so these pages are
never served over plain HTTP.

Who may log in is CUCM's decision (cucm/admins.py): the members of the access
control groups in web.admin_groups and the accounts in web.admin_users. Every
admin manages every Unified Messaging service and account, and every setting.
The login (see login()) sends the password to CUCM only for an admin, exactly
once: by AXL for an application user (cucm/logins.py), by UDS for an end user.
Every request checks the session's account against the admin list again, so an
account removed from the group in CUCM loses access within a minute, and nobody
gets in while the list is too old to decide.

Every form posts a per-session CSRF token, and the browser's Origin must be
this site (Sec-Fetch-Site, when sent, must say same-origin). Admins' passwords
are never stored or logged. CUCM's AXL password is kept in the database
(“CUCM Settings”, the setup wizard), and never shown back on a page (not even
in a form refused for another field), logged or put in a URL.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import logging
import math
import sqlite3
import time
from collections.abc import Awaitable
from datetime import UTC, datetime
from importlib import resources
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import jinja2
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import Route

from ciscoumb.clean import clean_text
from ciscoumb.cucm import soap
from ciscoumb.cucm.admins import APPLICATION, STALE, Admin
from ciscoumb.cucm.logins import ACCEPTED, NO_ROLE, REFUSED, AxlLogin, LoginError, valid_password
from ciscoumb.cucm.uds import UdsClient, UdsError, UdsNoAccess, valid_userid
from ciscoumb.net import parse_ip
from ciscoumb.plural import plural
from ciscoumb.proxy import client_ip
from ciscoumb.web import fields as setting_fields
from ciscoumb.web import findlist
from ciscoumb.web.cucmcheck import CucmChecks, sent_key
from ciscoumb.web.findlist import SEARCH_OPS, matches, text_key
from ciscoumb.web.onlinehelp import HELP_PATH, HelpPages, long_date, topic_for
from ciscoumb.web.sessions import (
    API_USER_FAILURES,
    MIN_REFUSAL_SECONDS,
    QUIET_SECONDS,
    USER_FAILURES,
    LoginThrottle,
    Session,
    SessionStore,
)
from ciscoumb.web.settings import PAGES as SETTINGS_PAGES
from ciscoumb.web.settings import CUCM_PASSWORD, SETTINGS_BODY, SettingsPages
from ciscoumb.web.setup import SETUP_BODY, SETUP_PATH, SetupPages, Wizard
from ciscoumb.web.status import leading

if TYPE_CHECKING:
    from ciscoumb.server import State

log = logging.getLogger(__name__)

# __Host-: Secure, Path=/ and no Domain, so no other host (or the plain-HTTP side
# of this one) can plant a session cookie in the browser.
COOKIE = "__Host-cisco-umb"
HTTPS_HEADER = "x-cisco-umb-https"
SMALL_BODY = 16 * 1024  # forms other than a settings page's or the setup wizard's CUCM step
# The largest form a page posts: a settings page or the wizard's CUCM step, with a pasted
# certificate chain (each route's max_body_size is its own limit).
MAX_UPLOAD = max(SETTINGS_BODY, SETUP_BODY)

# “Administrators”: its search fields and its columns' sorts.
ADMIN_FIELDS = {"userid": "User ID", "name": "Name", "group": "Administrator Through"}
ADMIN_SORTS = {
    "userid": lambda a: a.key,
    "name": lambda a: text_key("" if a.kind == APPLICATION else a.display_name),
    "kind": lambda a: text_key("Application User" if a.kind == APPLICATION else "End User"),
    "groups": lambda a: text_key(", ".join(_admin_values(a, "group"))),
    "check": lambda a: a.check,
}


def _admin_values(admin: Admin, field: str) -> list[str]:
    """What “Administrators”' search looks at in a row, for a search field (ADMIN_FIELDS)."""
    if field == "name":
        return ["" if admin.kind == APPLICATION else admin.display_name]
    if field == "group":
        return [*admin.groups, *(["web.admin_users"] if admin.named else [])]
    return [admin.userid]


REFRESH_WAIT_SECONDS = 20  # “Refresh” waits this long for CUCM (Apache's proxy gives up at 30)
CUCM_BUSY = "CUCM is not answering yet: the operation goes on; refresh the page in a moment to see its result."

# Said by many forms.
# After an action, the Status box opens with CUCM's own line, "Add successful", "Update successful"
# (web/status.py): these texts are the lines that follow it.
NOTHING_CHANGED = "Nothing changed."  # after "Update successful", as CUCM's Save says it anyway
NOTHING_SAVED = "Nothing was saved."
ANOTHER_ADMIN = "another admin"  # who saved something meanwhile, when the store does not say

# Login messages. A wrong password, an account that is not an admin and a missing
# role get the same answer, so the page does not tell who is an admin.
LOGIN_EMPTY = "Enter your username and your password."
LOGIN_REFUSED = "Wrong username or password, or account not authorized."
LOGIN_BUSY = "A check is already in progress. Try again in a few seconds."
LOGIN_CHECK_DOWN = "The password check by CUCM is unavailable. Try again later."
LOGIN_LIST_DOWN = ("The list of administrators could not be read from CUCM: no login possible for now. Try again "
                   "later.")
SESSION_ENDED = ("Your account is no longer a member of a Cisco UMB administration group in CUCM: the session is "
                 "closed.")
RIGHTS_UNKNOWN = ("The rights cannot be checked: the list of administrators could not be read from CUCM for 15 "
                  "minutes. Try again later.")
SESSION_EXPIRED = "Your session has expired. Please log in again."

# The inactivity box (CUCM's “Your Session is about to expire.”): opened WARNING_SECONDS before
# the session ends by static/idle.js, the only script of the pages, served from this address
# under web.admin_base_url (the CSP names it exactly). “Continue” posts to SESSION_PATH +
# "/keepalive" with the session's CSRF token in CSRF_HEADER.
WARNING_SECONDS = 5 * 60
IDLE_SCRIPT = "/static/idle.js"
SESSION_PATH = "/session"
CSRF_HEADER = "x-csrf-token"

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self' data:; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-store",
}


def csp_path(path: str) -> str:
    """A path as a CSP source expression may hold it (no trailing "/"): percent-encoded where
    it is not a plain URL path character, ";" and "," (which end a directive) included.
    Browsers compare CSP paths percent-decoded."""
    return quote(path.rstrip("/"), safe="/-._~!$&()*+=:@%")


def public_origin(url: str) -> str:
    """The Origin browsers send for pages under this https:// URL: lower-case
    host, no default port ("https://Host.example.net:443/x" -> "https://host.example.net")."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    return f"https://{host}" + (f":{parts.port}" if parts.port not in (None, 443) else "")


class AdminViews(SetupPages, SettingsPages, CucmChecks, HelpPages):
    def __init__(
        self,
        state: State,
        uds: UdsClient | None,
        axl_login: AxlLogin | None = None,
        *,
        sessions: SessionStore | None = None,
        throttle: LoginThrottle | None = None,
        sleep=asyncio.sleep,
    ) -> None:
        self.state = state
        self.uds = uds  # checks end users' passwords; None in setup mode (nobody can log in yet)
        self.axl_login = axl_login  # checks application users' passwords; None: they cannot log in
        self.sessions = sessions or SessionStore()
        self.throttle = throttle or LoginThrottle()  # also counts the live tests of Cisco UMB's CUCM account
        # The setup wizard (web/setup.py): its own sessions (never an admin's), one wizard at a
        # time, and its own limit of wrong setup codes per client address.
        self.setup_sessions = SessionStore()
        self.setup_throttle = LoginThrottle()
        self._wizard: Wizard | None = None
        # Each password as this process started with it (by its secret's name): one saved since
        # is not applied yet.
        self._password_at_start = {CUCM_PASSWORD: state.store.secret_info(CUCM_PASSWORD)}
        # The failures CUCM saw before a restart still count (step 14).
        streaks = state.store.login_failures(time.time() - QUIET_SECONDS)
        restored = self.throttle.load(streaks, time.time())
        # The API account's stored streak is of passwords CUCM saw: it also counts for the live
        # CUCM tests (web/cucmcheck.py), whose count ignores names only typed on this page.
        api = state.cfg.cucm.api_user.casefold()
        self.throttle.load([(sent_key(u), c, t) for u, c, t in streaks if api and u == api], time.time())
        if restored:
            log.info("login throttle: %d admin account(s) still have recent failed logins", restored)
        self._sleep = sleep  # for the padding of refusals (tests replace it)
        self.base = state.cfg.web.admin_base_url
        self.origin = public_origin(self.base)
        # The "Navigation" menu's other application, as on CUCM's own pages. Browsers
        # apply form-action to the redirect of the menu's "Go" form too: CUCM's origin
        # (and only it) is added there, or the redirect would be blocked.
        publisher = state.cfg.cucm.publisher  # "" in setup mode: no CUCM to go to yet
        cucm_origin = f"https://{soap.url_host(publisher)}:8443" if publisher else ""
        self.ccmadmin_url = f"{cucm_origin}/ccmadmin/" if publisher else ""
        csp = SECURITY_HEADERS["Content-Security-Policy"].replace(
            "form-action 'self'", f"form-action 'self' {cucm_origin}".rstrip()
        )
        # The inactivity box's script and the two addresses it calls, each by its exact URL (not
        # 'self': the same HTTPS origin may serve other sites). No inline script, no eval.
        here = self.origin + csp_path(urlsplit(self.base).path)
        csp += (f"; script-src {here}{IDLE_SCRIPT}; "
                f"connect-src {here}{SESSION_PATH} {here}{SESSION_PATH}/keepalive")
        self._headers = {**SECURITY_HEADERS, "Content-Security-Policy": csp}
        zone = state.cfg.web.timezone
        self._tz = ZoneInfo(zone) if zone else None  # None: the server's time zone
        self._logging_in: set[str] = set()  # user IDs with a login check in progress
        self._cucm_tasks: set[asyncio.Task] = set()  # CUCM operations that outlived their page (see _bounded)
        self._env = jinja2.Environment(
            loader=jinja2.PackageLoader("ciscoumb.web", "templates"),
            autoescape=True,
            undefined=jinja2.StrictUndefined,
        )
        self._env.filters["when"] = self._when
        self._env.filters["long_when"] = self._long_when
        self._env.globals["plural"] = plural  # {{ n }} {{ plural("entry", "entries", n) }}
        self._env.tests["application"] = lambda kind: kind == APPLICATION
        # A setting's value as its form field shows it (the settings pages and the setup wizard).
        self._env.globals["as_text"] = lambda key, value: setting_fields.as_text(setting_fields.FIELDS[key], value)
        self._css = resources.files("ciscoumb.web").joinpath("static/cisco-umb.css").read_bytes()
        # In the stylesheet's URL: browsers keep it an hour, a new version must not wait for that.
        self._css_version = hashlib.sha256(self._css).hexdigest()[:12]
        self._idle_js = resources.files("ciscoumb.web").joinpath("static/idle.js").read_bytes()
        self._idle_js_version = hashlib.sha256(self._idle_js).hexdigest()[:12]

    def routes(self) -> list[Route]:
        pages = [
            Route("/ui", self.redirect_login),
            Route("/ui/", self.redirect_login),
            Route("/ui/login", self.login, methods=["GET", "POST"], max_body_size=SMALL_BODY),
            Route("/ui/logout", self.logout, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/admins", self.admins),
            *(route for page in SETTINGS_PAGES.values() for route in (
                Route(f"/ui{page.path}", self.settings_view),
                Route(f"/ui{page.path}/save", self.settings_save, methods=["POST"], max_body_size=SETTINGS_BODY),
            )),
            Route("/ui/settings/restart", self.settings_restart, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/go", self.go),
            Route("/ui/about", self.about),
            Route(f"/ui{HELP_PATH}", self.redirect_help),
            Route(f"/ui{HELP_PATH}/", self.help_contents),
            Route(f"/ui{HELP_PATH}/{{topic}}", self.help_topic),
            Route(f"/ui{SESSION_PATH}", self.session_left),
            Route(f"/ui{SESSION_PATH}/keepalive", self.session_keepalive, methods=["POST"], max_body_size=SMALL_BODY),
            Route("/ui/static/cisco-umb.css", self.css),
            Route(f"/ui{IDLE_SCRIPT}", self.idle_script),
        ]
        setup = [
            Route(f"/ui{SETUP_PATH}", self.setup_code, methods=["GET", "POST"], max_body_size=SMALL_BODY),
            Route(f"/ui{SETUP_PATH}/cucm", self.setup_cucm, methods=["GET", "POST"], max_body_size=SETUP_BODY),
            Route(f"/ui{SETUP_PATH}/admins", self.setup_admins, methods=["GET", "POST"], max_body_size=SMALL_BODY),
            Route(f"/ui{SETUP_PATH}/finish", self.setup_finish, methods=["GET", "POST"], max_body_size=SMALL_BODY),
            Route(f"/ui{SETUP_PATH}/quit", self.setup_quit, methods=["POST"], max_body_size=SMALL_BODY),
        ]
        if not self.state.setup_mode:
            return [*pages, *setup]
        # Setup mode: nobody can log in yet. Every page but the wizard (and the stylesheet and
        # the script) sends to it, the login page too.
        kept = ("/ui/static/",)
        return [*setup, *(
            route if route.path.startswith(kept) else
            Route(route.path, self.to_setup, methods=["GET", "POST"])
            for route in pages
        )]

    async def to_setup(self, request: Request) -> Response:
        """Setup mode: every config page sends to the setup wizard."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        return self._redirect(SETUP_PATH)

    # ----- request checks -----------------------------------------------

    def _https(self, request: Request) -> bool:
        """True if Apache's HTTPS site sent the request. Only Apache (and the
        cisco-umb group) can reach the Unix socket; over TCP, only trusted proxies."""
        if request.headers.get(HTTPS_HEADER) != "1":
            return False
        if self.state.cfg.web.listen_socket:
            return True
        peer = parse_ip(request.client.host) if request.client else None
        return peer is not None and peer in self.state.cfg.web.trusted_proxies

    def _address(self, request: Request) -> str:
        """The client's address ("?" when unknown), as the About page shows a login's."""
        peer = request.client.host if request.client else ""
        forwarded = ", ".join(request.headers.getlist("x-forwarded-for")) or None
        cfg = self.state.cfg.web
        ip = client_ip(peer, forwarded, cfg.trusted_proxies, via_socket=bool(cfg.listen_socket))
        parsed = parse_ip(ip) if ip else None
        return "?" if parsed is None else str(parsed)

    def _ip(self, request: Request) -> str:
        """The client address for logs and login limits. IPv6 clients count per
        /64 network: one machine can pick any address in its /64."""
        parsed = parse_ip(self._address(request))
        if parsed is None:
            return "?"
        if parsed.version == 6:
            return str(ipaddress.ip_network(f"{parsed}/64", strict=False))
        return str(parsed)

    def _same_origin(self, request: Request) -> bool:
        """Browsers send Origin with every form post; a missing or "null" Origin is refused."""
        site = request.headers.get("sec-fetch-site")
        if site is not None and site != "same-origin":
            return False
        return request.headers.get("origin") == self.origin

    def _session(self, request: Request) -> Session | None:
        return self.sessions.get(request.cookies.get(COOKIE))

    def _url(self, path: str) -> str:
        return self.base + path

    def _when(self, iso: str | None) -> str:
        """A stored time (ISO, UTC) as users read it: "2026-11-19 17:30 CET" in web.timezone."""
        local = self._local(iso)
        if local is None:
            return str(iso or "")
        return f"{local[0]:%Y-%m-%d %H:%M} {local[1]}"

    def _long_when(self, iso: str | None) -> str:
        """A stored time as CUCM's home page writes “last logged in … on”: "Tuesday, November
        24, 2026 2:10 AM CET" (long_date), in web.timezone."""
        local = self._local(iso)
        if local is None:
            return str(iso or "")
        return long_date(*local)

    def _local(self, iso: str | None) -> tuple[datetime, str] | None:
        """A stored time (ISO, UTC) in web.timezone, with the zone's short name (else its offset)."""
        if not iso:
            return None
        try:
            moment = datetime.fromisoformat(str(iso))
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        try:
            local = moment.astimezone(self._tz)
        except (OverflowError, ValueError, OSError):  # e.g. a certificate "valid until 9999-12-31", east of UTC
            return None
        zone = local.strftime("%Z")
        if not zone or " " in zone or len(zone) > 6:  # e.g. Windows' "Paris, Madrid": the offset instead
            offset = local.strftime("%z")
            zone = f"UTC{offset[:3]}:{offset[3:]}"
        return local, zone

    def _redirect(self, path: str) -> Response:
        return RedirectResponse(self._url(path), status_code=303, headers=self._headers)

    def _cucm_notice(self) -> str | None:
        """While CUCM refuses Cisco UMB's own password: what is happening, and until when."""
        retry_at = self.state.cucm_retry_at()
        if retry_at is None:
            return None
        when = datetime.fromtimestamp(retry_at, self._tz or UTC).astimezone(self._tz).strftime("%H:%M")
        return (
            "CUCM refuses the password of Cisco UMB's account {user} (locked?): Cisco UMB no longer reads CUCM and will "
            "try again at {time}. If it changed in CUCM: save the new one in System > CUCM Settings, then restart "
            "Cisco UMB (if nobody can log in any more: sudo -u cisco-umb cisco-umb setup-code)."
        ).format(user=self.state.cfg.cucm.api_user, time=when)

    def _render(self, template: str, session: Session | None, status: int = 200, **context) -> Response:
        flash = []
        form_token = ""
        left = None
        if session is not None:
            flash, session.flash = session.flash, []
            notice = self._cucm_notice()
            if notice:
                flash.insert(leading(flash), ("warning", notice))
            form_token = session.new_form()
            left = self._seconds_left(self.sessions.peek(session.id))
        # “Help > This Page”: the page's help topic (web/onlinehelp.py), unless it gives its own.
        context.setdefault("help_topic", topic_for(template, context))
        html = self._env.get_template(template).render(
            base=self.base,
            css=f"{self.base}/static/cisco-umb.css?v={self._css_version}",
            session=session,
            flash=flash,
            form_token=form_token,
            # The inactivity box (base.html, pages with a session): its script, and the seconds
            # left as the server counts them now (None: the session ended meanwhile).
            idle_js=f"{self.base}{IDLE_SCRIPT}?v={self._idle_js_version}",
            session_left=left,
            warning_seconds=WARNING_SECONDS,
            **context,
        )
        return HTMLResponse(html, status_code=status, headers=self._headers)

    def _refuse(self, status: int, text: str) -> Response:
        return PlainTextResponse(text, status_code=status, headers=self._headers)

    async def http_error(self, request: Request, exc: HTTPException) -> Response:
        """What Starlette answers by itself (a path no route has, a method its route does not take),
        with the pages' security headers too (create_app)."""
        return PlainTextResponse(exc.detail, status_code=exc.status_code,
                                 headers={**self._headers, **(exc.headers or {})})

    async def _guard(
        self, request: Request, *, post: bool, check_admin: bool = True
    ) -> tuple[Session | None, Response | None]:
        """Common checks. Returns the session, or the response to send instead.
        check_admin=False only for logging out, which must work whatever CUCM says."""
        if not self._https(request):
            return None, self._refuse(403, "HTTPS only.")
        if self.state.setup_mode:  # nobody can log in yet (routes() already sends there)
            return None, self._redirect(SETUP_PATH)
        session = self._session(request)
        if session is None:
            return None, self._login_again(request)
        if post and not self._same_origin(request):
            log.warning("refused a form from another site for %s (Origin %r)", session.userid, request.headers.get("origin"))
            return None, self._refuse(403, "Form refused (wrong origin).")
        if not check_admin:
            return session, None
        # Still an admin? Read from memory (the admin list), so on every click.
        admin = self.state.admin(session.userid, session.kind)
        if admin is STALE:
            notice = self._cucm_notice()
            return None, self._refuse(503, RIGHTS_UNKNOWN + (f"\n\n{notice}" if notice else ""))
        if admin is None:
            self.sessions.end(session.id)
            log.warning("session of %s ended: no longer an admin in CUCM", session.userid)
            response = self._redirect("/login?ended=1")
            response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
            return None, response
        return session, None

    def _login_again(self, request: Request) -> Response:
        """To the login page, for a request without a session. With the cookie of a session that
        ended (inactivity, its age, a restart), the login page says so ("expired=1", CUCM's
        message) and the dead cookie is deleted."""
        if not request.cookies.get(COOKIE):
            return self._redirect("/login")
        response = self._redirect("/login?expired=1")
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return response

    async def _not_found(self, session: Session, request: Request) -> Response:
        """404, leading back to the list it came from (Unified Messaging services or accounts)."""
        if "objectid" in request.path_params:
            return self._render(
                "notfound.html", session, 404, title="Unified Messaging Account Configuration", list_target="accounts",
                missing="This Unified Messaging account does not exist (or no longer exists).",
            )
        return self._render(
            "notfound.html", session, 404, title="Unified Messaging Service Configuration", list_target="services",
            missing="This Unified Messaging service does not exist (or no longer exists).",
        )

    # ----- pages ----------------------------------------------------------

    async def css(self, request: Request) -> Response:
        return Response(self._css, media_type="text/css", headers={"Cache-Control": "max-age=3600"})

    async def idle_script(self, request: Request) -> Response:
        """static/idle.js, the inactivity box's script: the pages' only script, which the CSP
        allows by this exact address (its ?v= query does not count there)."""
        return Response(
            self._idle_js,
            media_type="text/javascript",
            headers={"Cache-Control": "max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    # ----- the inactivity box (static/idle.js) ----------------------------------------------
    # As CUCM's: it opens WARNING_SECONDS before the session ends, “Continue” or “Sign Out”.
    # One deliberate difference: “Continue” really extends the session (CUCM's sends nothing).
    # The server stays the authority: a page that never calls still ends on time (SessionStore).

    @staticmethod
    def _seconds_left(left: tuple[float, float] | None) -> dict[str, int] | None:
        if left is None:
            return None
        idle, absolute = left
        return {"idle_left": max(0, int(idle)), "max_left": max(0, int(absolute))}

    def _session_over(self, refused: Response) -> Response:
        """A call of the box refused with a redirect to the login page (no session any more, or
        no longer an admin): 401, with where its page goes ("login") and the redirect's cookies."""
        response = JSONResponse({"login": refused.headers["location"]}, status_code=401, headers=self._headers)
        response.raw_headers.extend((name, value) for name, value in refused.raw_headers if name == b"set-cookie")
        return response

    async def session_left(self, request: Request) -> Response:
        """GET /ui/session: {idle_left, max_left}, the seconds before this session ends; 401
        once it ended. Asking is no activity: the session is not refreshed (peek())."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        site = request.headers.get("sec-fetch-site")
        if site is not None and site != "same-origin":
            return self._refuse(403, "Refused (another site).")
        quiet = self.sessions.get(request.cookies.get(COOKIE), refresh=False)
        token = request.headers.get(CSRF_HEADER)
        if quiet is not None and token is not None and not quiet.check_csrf(token):
            # The page belongs to an earlier session (logged in again in another tab): its box
            # stops; it must neither extend nor end the session the cookie now carries.
            return JSONResponse({"stale": True}, status_code=409, headers=self._headers)
        left = self._seconds_left(self.sessions.peek(request.cookies.get(COOKIE)))
        if left is None:
            return self._session_over(self._login_again(request))
        return JSONResponse(left, headers=self._headers)

    async def session_keepalive(self, request: Request) -> Response:
        """POST /ui/session/keepalive, the box's “Continue”: the session counts as used now,
        through the checks of every form (this site's Origin, still an admin), with the CSRF
        token in CSRF_HEADER. Origin and token are checked before the session is touched, so a
        refused call extends nothing. Returns the new {idle_left, max_left}; MAX_AGE_SECONDS
        is never extended."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        quiet = self.sessions.get(request.cookies.get(COOKIE), refresh=False)
        if quiet is not None and not (self._same_origin(request) and quiet.check_csrf(request.headers.get(CSRF_HEADER))):
            log.warning("refused a keep-alive for %s (Origin %r, or an expired page)", quiet.userid,
                        request.headers.get("origin"))
            return self._refuse(403, "Refused (wrong origin or expired page).")
        session, refused = await self._guard(request, post=True)
        if refused is not None:
            return self._session_over(refused) if refused.status_code == 303 else refused
        left = self._seconds_left(self.sessions.peek(session.id))
        if left is None:  # its age ran out a moment after the guard
            return self._session_over(self._login_again(request))
        return JSONResponse(left, headers=self._headers)

    async def go(self, request: Request) -> Response:
        """The "Go" button of the "Navigation" and "Related Links" menus. Only
        fixed targets: never a URL taken from the request."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        target = request.query_params.get("to")
        if target == "ccmadmin" and self.ccmadmin_url:
            return RedirectResponse(self.ccmadmin_url, status_code=303, headers=self._headers)
        if target in ("home", "about"):  # "Navigation" > Cisco Unified Messaging Bridge: the home page (About), as CUCM's
            return self._redirect("/about")
        settings = {f"settings_{name}": page.path for name, page in SETTINGS_PAGES.items()}
        if target in settings:
            return self._redirect(settings[target])
        if target == "admins":
            return self._redirect("/admins")
        return self._redirect("/about")  # anything else: the home page

    async def redirect_login(self, request: Request) -> Response:
        """GET /ui/ (and /ui), Cisco UMB's own address: its login page, which leads to About once logged
        in, as CUCM's administration's address leads to its home page through its login page. HTTPS
        only, as every page."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        return self._redirect("/login")

    async def login(self, request: Request) -> Response:
        """Log in with a CUCM admin account. The password goes to CUCM only for an
        account in the admin list, exactly once, with the check of its kind (AXL
        for an application user, UDS for an end user), never both and never again.
        Every refusal (wrong password, not an admin, missing role) gets the same
        answer, no earlier than MIN_REFUSAL_SECONDS after the request arrived, and
        is counted against the typed account and the client address: the page
        does not tell who is an admin, and Cisco UMB stops before CUCM (or AD)
        would lock the account."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        cfg = self.state.cfg
        domain = cfg.web.login_domain
        if request.method == "GET":
            if request.query_params.get("expired") == "1":
                # The <noscript> refresh of an idle page: a session still alive (used in another tab)
                # is not refreshed by it; the page waits for the new end instead of counting as activity.
                left = self.sessions.peek(request.cookies.get(COOKIE))
                if left is not None:
                    wait = int(max(0.0, min(left))) + 2
                    url = html.escape(f"{self.base}/login?expired=1", quote=True)
                    page = ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                            f'<meta http-equiv="refresh" content="{wait};url={url}"><title>Cisco UMB</title></head>'
                            "<body></body></html>")
                    return HTMLResponse(page, headers=self._headers)
            if self._session(request) is not None:
                return self._redirect("/about")
            notice = None
            if request.query_params.get("ended") == "1":
                notice = SESSION_ENDED
            elif request.query_params.get("expired") == "1":
                notice = SESSION_EXPIRED
            return self._render("login.html", None, login_domain=domain, error=None, notice=notice, username="",
                                user_failures=USER_FAILURES)

        if not self._same_origin(request):
            return self._refuse(403, "Form refused (wrong origin).")
        arrived = self.throttle.now()
        form = await request.form(max_files=0, max_fields=4, max_part_size=1024)
        typed = clean_text(str(form.get("username") or ""))
        password = str(form.get("password") or "")
        ip = self._ip(request)

        def again(status: int, error: str) -> Response:
            return self._render("login.html", None, status, login_domain=domain, error=error, notice=None, username=typed,
                                user_failures=USER_FAILURES)

        if not typed or not password:
            return again(400, LOGIN_EMPTY)
        # One attempt at a time per typed name, admin or not: the marker comes from
        # the typed text only, so it cannot tell an admin's name from another.
        meant = typed if "@" in typed or not domain else f"{typed}@{domain}"
        flight = meant.casefold()
        if flight in self._logging_in or self.throttle.busy(ip):
            log.info("login from %s while a check is in progress", ip)
            await self._pad(arrived)
            return again(429, LOGIN_BUSY)
        self._logging_in.add(flight)
        try:
            return await self._login_attempt(typed, meant, password, ip, arrived, again,
                                             address=self._address(request))
        finally:
            self._logging_in.discard(flight)
            del password

    async def _login_attempt(self, typed: str, meant: str, password: str, ip: str, arrived: float, again, *,
                             address: str = "?") -> Response:
        """The rest of login(), with the typed name marked as in progress. Every
        refusal is padded while it still holds its place in the per-address count
        of checks in progress, admin or not, so neither the timing nor a 429 for a
        concurrent attempt tells who is an admin. A login lands on the About page,
        which shows the one before it (stored with the client's `address`)."""
        cfg = self.state.cfg
        admin = self.state.find_admin(typed)
        if admin is None and valid_userid(typed):
            # Someone added to the group a moment ago need not wait for the next read;
            # but the answer must not come later than a refusal would.
            remaining = arrived + MIN_REFUSAL_SECONDS - self.throttle.now()
            if remaining > 0:
                try:
                    await asyncio.wait_for(asyncio.shield(self.state.reload_admins()), remaining)
                except TimeoutError:
                    pass  # the read goes on; this attempt uses the list as it is
            admin = self.state.find_admin(typed)
        if admin is STALE:
            log.error("login from %s refused: the admin list could not be read from CUCM (nothing sent)", ip)
            notice = self._cucm_notice()
            await self._pad(arrived)
            return again(503, LOGIN_LIST_DOWN + (f" {notice}" if notice else ""))
        # The throttle's key: CUCM's spelling for an admin, else what the user meant.
        key = admin.userid if admin is not None else meant
        api_user = admin is not None and admin.key == cfg.cucm.api_user.casefold()
        wait = self.throttle.wait(key, ip, limit=API_USER_FAILURES if api_user else USER_FAILURES)
        if wait > 0:
            log.warning("login throttled from %s%s", ip, f" for {admin.userid}" if admin is not None else "")
            await self._pad(arrived)
            minutes = math.ceil(wait / 60)
            return again(429, plural(
                "Too many attempts. Try again in {n} minute: Cisco UMB stops before CUCM locks the account.",
                "Too many attempts. Try again in {n} minutes: Cisco UMB stops before CUCM locks the account.", minutes,
            ).format(n=minutes))

        sendable = admin is not None and valid_userid(admin.userid) and valid_password(password)
        self.throttle.start(ip)
        pending = True
        started = self.throttle.now()
        outcome, error, display_name = None, None, admin.display_name if admin is not None else ""
        try:
            if sendable:
                try:
                    if admin.kind == APPLICATION:
                        if self.axl_login is None:
                            raise LoginError("no AXL password check configured", delivered=False)
                        outcome = (await self.axl_login.check(admin.userid, password)).outcome
                    else:
                        try:
                            user = await self.uds.authenticate(admin.userid, password)
                        except UdsNoAccess:
                            outcome = NO_ROLE
                        else:
                            outcome = REFUSED if user is None else ACCEPTED
                            display_name = user.display_name if user is not None else display_name
                except (LoginError, UdsError) as exc:
                    error = exc
            del password
            if outcome == ACCEPTED:
                self.throttle.finish(ip)
                pending = False
                self.throttle.succeeded(key)
                if api_user:
                    self.throttle.succeeded(sent_key(key))
                await self._remember_failures(key, cleared=True)
                session = self.sessions.create(admin.userid, display_name or admin.userid, admin.kind)
                session.previous_login = await self._record_login(admin.userid, address)
                via = ", ".join([*admin.groups, *(["web.admin_users"] if admin.named else [])])
                log.info("admin login %s (%s, %s, %s) from %s", admin.userid, admin.kind, via, admin.check, ip)
                response = self._redirect("/about")  # as CUCM's: its home page, “About”
                response.set_cookie(COOKIE, session.id, path="/", secure=True, httponly=True, samesite="strict")
                return response
            if error is None:
                await self._pad(arrived)  # still counted as in progress meanwhile
        finally:
            if pending:
                self.throttle.finish(ip)
        # Counted once the attempt no longer counts as in progress (never twice at once).
        if error is not None:
            if error.delivered:  # CUCM (or AD behind it) may have checked the password: count it
                self.throttle.failed(key, ip, started=started)
                if api_user:  # the API account's password reached CUCM: the live tests' count too
                    self.throttle.failed_user(sent_key(key), started=started)
                await self._remember_failures(key)
            log.error("login check failed for %s from %s: %s", admin.userid, ip, error)
            return again(503, LOGIN_CHECK_DOWN)
        self.throttle.failed(key, ip, started=started if sendable else None)
        if sendable and api_user:  # the API account's password reached CUCM: the live tests' count too
            self.throttle.failed_user(sent_key(key), started=started)
        if sendable:  # CUCM checked it: kept across a restart (a name only typed is never stored)
            await self._remember_failures(key)
        if not sendable:
            # Nothing was sent. The typed text is not logged: it may be a password typed in the wrong field.
            reason = "not an admin account" if admin is None else f"{admin.userid}: a value CUCM cannot take"
            log.warning("login refused from %s: %s (password not sent)", ip, reason)
        elif outcome == NO_ROLE:
            role = "an AXL role" if admin.kind == APPLICATION else '"Standard CCM End Users"'
            log.warning("login of %s from %s: password accepted, but CUCM refuses the check (no %s)",
                        admin.userid, ip, role)
        else:
            log.warning("login refused for %s from %s: CUCM refused the password", admin.userid, ip)
        return again(401, LOGIN_REFUSED)

    async def _remember_failures(self, userid: str, *, cleared: bool = False) -> None:
        """Store an admin account's failure streak (or its end), so that a restart
        does not clear it. A database error is logged: the login itself goes on."""
        store = self.state.store
        try:
            if cleared:
                await asyncio.to_thread(store.clear_login_failure, userid)
                return
            streak = self.throttle.streak(userid, time.time())
            if streak is not None:
                await asyncio.to_thread(store.record_login_failure, userid, *streak)
        except sqlite3.Error as exc:
            log.warning("login throttle: could not store the failures of %s: %s", userid, exc)

    async def _pad(self, arrived: float) -> None:
        """Answer a refusal no earlier than MIN_REFUSAL_SECONDS after the request arrived."""
        delay = arrived + MIN_REFUSAL_SECONDS - self.throttle.now()
        if delay > 0:
            await self._sleep(delay)

    async def logout(self, request: Request) -> Response:
        # Logging out only takes rights away: it needs no proof of current rights,
        # and must work while the admin list cannot be read (e.g. on a shared PC).
        # The token is checked before the session is touched: a page of an earlier session
        # (logged in again in another tab) extends nothing.
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        form = await request.form(max_files=0, max_fields=2, max_part_size=1024)
        quiet = self.sessions.get(request.cookies.get(COOKIE), refresh=False)
        if quiet is not None and not quiet.check_csrf(str(form.get("csrf") or "")):
            return self._refuse(403, "Form refused (expired page).")
        session, refused = await self._guard(request, post=True, check_admin=False)
        if refused is not None:
            return refused
        if not session.check_csrf(str(form.get("csrf") or "")):
            return self._refuse(403, "Form refused (expired page).")
        self.sessions.end(session.id)
        log.info("logout %s", session.userid)
        response = self._redirect("/login")
        # No Clear-Site-Data: browsers apply it to the whole domain (every *.example.net site).
        response.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="strict")
        return response

    # ----- actions ------------------------------------------------------

    async def _form(
        self, request: Request, session: Session, *, max_files: int, max_fields: int, back: str,
        max_part_size: int = 4096, keep_token: bool = False,
    ):
        """Size, CSRF and single-use token of a form post. Returns (form, None), or
        (None, the response to send): an already used form goes back to `back`.
        keep_token: the token is checked but not used up; the caller uses it right
        before writing (session.use_form), so that a refused text can be sent again."""
        length = request.headers.get("content-length")
        if length is None or not length.isdigit() or int(length) > MAX_UPLOAD:
            return None, self._refuse(413, f"Request too large (at most {MAX_UPLOAD // 1024} KB).")
        form = await request.form(max_files=max_files, max_fields=max_fields, max_part_size=max_part_size)
        if not session.check_csrf(str(form.get("csrf") or "")):
            return None, self._refuse(403, "Form refused (expired page): reload the page and try again.")
        token = str(form.get("form") or "")
        if not (token in session.forms if keep_token else session.use_form(token)):
            # This page's form was already sent (double click, back button): do nothing again.
            log.info("%s sent an already used form (%s)", session.userid, back)
            return None, self._redirect(back)
        return form, None

    async def _bounded(
        self, session: Session, work: Awaitable[object], busy: str | None = CUCM_BUSY,
        wait: float = REFRESH_WAIT_SECONDS,
    ) -> object | None:
        """Run a CUCM (or Stalwart) operation and wait for it within `wait` seconds (at most
        REFRESH_WAIT_SECONDS, under the proxy's timeout). One that takes longer goes on,
        never cut half-way: its messages then show on a later page, and `busy` (None: the caller
        says it) now. Returns its result, None if still running."""
        task = asyncio.ensure_future(work)
        self._cucm_tasks.add(task)
        task.add_done_callback(self._cucm_tasks.discard)
        try:
            return await asyncio.wait_for(asyncio.shield(task), min(wait, REFRESH_WAIT_SECONDS))
        except TimeoutError:
            if busy:
                session.flash.append(("warning", busy))
            return None

    @staticmethod
    def _left(started: float) -> float:
        """What a page that started waiting at `started` (monotonic) may still wait: two
        reads in one request (a Stalwart server applied, then its connection tested) share
        REFRESH_WAIT_SECONDS."""
        return max(1.0, REFRESH_WAIT_SECONDS - (time.monotonic() - started))

    # ----- system -----------------------------------------------------------

    async def admins(self, request: Request) -> Response:
        """“Administrators”: who may log in, as Cisco UMB last read it from CUCM.
        Read-only: CUCM's access control groups decide (see "cisco-umb admins")."""
        session, refused = await self._guard(request, post=False)
        if refused is not None:
            return refused
        state = self.state
        age = state.admins_age()
        read_at = None if age is None else datetime.fromtimestamp(time.time() - age, UTC).isoformat()
        listed: list[Admin] = list(state.admins) if state.admins is not None else []
        found = findlist.listing(request.query_params, session.lists, "admins", path="/admins", fields=ADMIN_FIELDS,
                                 default_field="userid", sorts=ADMIN_SORTS, default_sort="userid")
        return self._render(
            "admins.html",
            session,
            title="Cisco UMB Administrators",
            admins=found.show(listed, lambda a: matches(_admin_values(a, found.field), found.op, found.query),
                              ADMIN_SORTS),
            listed=len(listed),
            listing=found,
            fields=ADMIN_FIELDS,
            ops=SEARCH_OPS,
            groups=state.cfg.web.admin_groups,
            users=state.cfg.web.admin_users,
            notes=[("warning", note) for note in (state.admins.notes if state.admins is not None else ())],
            read_at=read_at,
            api_user=state.cfg.cucm.api_user.casefold(),
            refresh=state.cfg.web.admin_refresh_seconds,
        )

"""The setup wizard (/ui/setup): CUCM and who is an admin, set from the config page on a new
install: everything is kept in the database (no file to edit).

    GET  /ui/setup, POST    step “Code”: the one-time code of "cisco-umb setup-code" opens a setup session
    GET  /ui/setup/cucm, POST      step “CUCM”: publisher, AXL account and password, AXL version, CA
                                   certificate (“Use the Certificate Presented by CUCM”), tested live
    GET  /ui/setup/admins, POST    step “Administrators”: admin groups and accounts, read live in CUCM
    GET  /ui/setup/finish, POST    “Finish”: everything saved at once, the code used up, Cisco UMB restarts
    POST /ui/setup/quit            leave the wizard (nothing saved)

In setup mode (CUCM set nowhere: nobody can log in yet), every other config page sends here.
On a configured service the wizard works too, with a valid code (recovery, when nobody can
log in any more, e.g. after CUCM's password changed): it then starts from the current values.

A right code opens a setup session: its own cookie (never an admin session), with the
config page's CSRF and single-use form tokens. It ends with the wizard, after 30 minutes
idle, or as soon as the code stops being valid (an hour, "cisco-umb setup-code" run again).
Wrong codes never end it (anyone could otherwise end an admin's wizard): they are limited
per client address, and a code has 80 bits. One wizard at a time: a code typed again
replaces the previous session. The values typed are kept in the session
(server side), the password too, never in a page; nothing is saved before “Finish”.
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

from ciscoumb.config import MAX_PEM, ConfigError
from ciscoumb.cucm.admins import Admin
from ciscoumb.plural import plural
from ciscoumb.store import StoreError
from ciscoumb.web import certs, fields
from ciscoumb.web.cucmcheck import CucmParams, params_of
from ciscoumb.web.fields import FIELDS, FieldProblem
from ciscoumb.web.sessions import API_USER_FAILURES, Session
from ciscoumb.web.settings import CUCM_PASSWORD, NOT_SAVED, PASSWORD_AGAIN, Saved, admins_can_log_in, load_saved

if TYPE_CHECKING:
    from ciscoumb.web.certs import CertInfo

log = logging.getLogger(__name__)

SETUP_COOKIE = "__Host-cisco-umb-setup"
SETUP_PATH = "/setup"
CODE_MAX = 64  # a code as typed (19 characters, with its dashes)
CODE_FAILURES = 3  # wrong codes from one client address, then QUIET_SECONDS of waiting
SETUP_BODY = MAX_PEM + 16 * 1024  # the CUCM step: a pasted certificate chain and the other fields
STEPS = (("code", "Code"), ("cucm", "CUCM"), ("admins", "Administrators"), ("finish", "Finish"))
CUCM_KEYS = ("cucm.publisher", "cucm.api_user", "cucm.axl_version", "cucm.ca_pem")
ACCESS_KEYS = ("web.admin_groups", "web.admin_users")
# The certificate setting ("pem") of each step that has one: the chain fetched there fills it,
# an empty one is saved as unset, and “Finish” counts its certificates.
STEP_PEM = {step: next(k for k in keys if FIELDS[k].kind == "pem") for step, keys in (("cucm", CUCM_KEYS),)}

# What the wizard says.
CODE_EMPTY = "Type the setup code."
CODE_REFUSED = ("This code is not (or no longer) valid. A code works for an hour, until the end of the setup; only "
                "the last one printed works. For a new code, on the server: sudo -u cisco-umb cisco-umb setup-code")
CODE_BUSY = "A check is already in progress. Try again in a few seconds."
SETUP_ENDED = ("The setup session has ended (30 minutes without activity, code expired or replaced, or setup "
               "finished): nothing was saved. Type a valid code to start again.")
CUCM_FIRST = "First test the connection to CUCM (step “CUCM”)."
ACCESS_FIRST = "First choose the administrators (step “Administrators”)."
NOBODY = ("Nobody could log in: no active CUCM account is in these groups or among these accounts. Nothing was "
          "kept.")
NOT_KEPT = "Nothing was kept."
PASSWORD_MISSING = "Type the password of Cisco UMB's AXL account in CUCM."
CERT_CHECK = ("Compare the SHA-256 fingerprint of the first line below with the one Cisco Unified OS "
              "Administration > Security > Certificate Management shows (“tomcat” certificate of {host}): if they "
              "are identical, the certificate is CUCM's; it is the only one Cisco UMB trusts. It is now in “CUCM "
              "Certificate”: “Test Connection” and “Next” use it.")


def code_throttled(minutes: int) -> str:
    """The code page, when this address typed too many wrong codes."""
    return plural("Too many wrong codes from this address: try again in {minutes} minute.",
                  "Too many wrong codes from this address: try again in {minutes} minutes.",
                  minutes).format(minutes=minutes)


@dataclass
class Wizard:
    """One setup session's values, kept server side until “Finish”."""

    session_id: str
    ip: str
    code: str = field(repr=False)  # the code that opened it (checked again on every page); never shown or logged
    start: dict[str, Any] = field(default_factory=dict)  # the values it started from (the database now)
    cucm: dict[str, Any] | None = None  # CUCM_KEYS, tested live
    version: str = ""  # CUCM's, read by the test
    # A password typed in the wizard: never shown, logged or put in a page. Only ever sent to
    # the account and host it was typed for (password_for: CucmParams.binding).
    password: str | None = field(default=None, repr=False)
    password_for: tuple | None = None
    access: dict[str, Any] | None = None  # ACCESS_KEYS, read live: someone can log in
    admins: list[Admin] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def values(self, keys: tuple[str, ...], step: dict[str, Any] | None) -> dict[str, Any]:
        return {k: (step or self.start)[k] for k in keys}


class SetupPages:
    """The setup wizard (a mixin of AdminViews)."""

    # ----- the setup session -------------------------------------------------------

    def _setup_session(self, request: Request) -> tuple[Session | None, Wizard | None]:
        session = self.setup_sessions.get(request.cookies.get(SETUP_COOKIE))
        wizard = self._wizard
        if session is None or wizard is None or wizard.session_id != session.id:
            return None, None
        return session, wizard

    def _end_setup(self, response: Response | None = None) -> None:
        wizard, self._wizard = self._wizard, None
        if wizard is not None:
            self.setup_sessions.end(wizard.session_id)
        if response is not None:
            response.delete_cookie(SETUP_COOKIE, path="/", secure=True, httponly=True, samesite="strict")

    async def _setup_guard(self, request: Request, *, post: bool) -> tuple[Session | None, Wizard | None,
                                                                            Response | None]:
        """The setup session, or the response to send instead (the code page)."""
        if not self._https(request):
            return None, None, self._refuse(403, "HTTPS only.")
        session, wizard = self._setup_session(request)
        if session is None:
            ended = SETUP_COOKIE in request.cookies
            response = self._redirect(SETUP_PATH + ("?ended=1" if ended else ""))
            if ended:
                response.delete_cookie(SETUP_COOKIE, path="/", secure=True, httponly=True, samesite="strict")
            return None, None, response
        if post and not self._same_origin(request):
            log.warning("setup: refused a form from another site (Origin %r)", request.headers.get("origin"))
            return None, None, self._refuse(403, "Form refused (wrong origin).")
        # The code that opened this session, still valid? (Not merely some code: one replaced by
        # "cisco-umb setup-code" ends the session. Checking it never counts as a try.)
        if not await asyncio.to_thread(self.state.store.check_setup_code, wizard.code):
            log.warning("setup: the setup session from %s ended: its code is no longer valid", wizard.ip)
            response = self._redirect(SETUP_PATH + "?ended=1")
            self._end_setup(response)
            return None, None, response
        return session, wizard, None

    def _setup_render(self, session: Session | None, status: int = 200, **context) -> Response:
        """A wizard page: no menu (nobody is logged in), the setup session's tokens."""
        flash: list[tuple[str, str]] = []
        token = ""
        if session is not None:
            flash, session.flash = session.flash, []
            token = session.new_form()
        for name, default in (("errors", {}), ("error", None), ("ok", None), ("notice", None)):
            context.setdefault(name, default)
        html = self._env.get_template("setup.html").render(
            base=self.base,
            css=f"{self.base}/static/cisco-umb.css?v={self._css_version}",
            session=None,  # the header's "Logout" is an admin session's
            setup=session,
            flash=flash,
            form_token=token,
            title="Cisco UMB Setup",
            steps=STEPS,
            fields=fields.filled_fields(),
            setup_mode=self.state.setup_mode,
            api_failures=API_USER_FAILURES,
            code_failures=CODE_FAILURES,
            **context,
        )
        return HTMLResponse(html, status_code=status, headers=self._headers)

    async def _saved(self) -> Saved:
        return await asyncio.to_thread(load_saved, self.state)

    def _next_step(self, wizard: Wizard) -> str:
        if wizard.cucm is None:
            return "/setup/cucm"
        if wizard.access is None:
            return "/setup/admins"
        return "/setup/finish"

    # ----- step “Code” ----------------------------------------------------------------

    async def setup_code(self, request: Request) -> Response:
        """The one-time code (store.check_setup_code) opens a setup session. Wrong codes are
        limited per client address, and answered no earlier than a refused login would be."""
        if not self._https(request):
            return self._refuse(403, "HTTPS only.")
        if request.method == "GET":
            session, wizard = self._setup_session(request)
            if session is not None:
                return self._redirect(self._next_step(wizard))
            notice = SETUP_ENDED if request.query_params.get("ended") == "1" else None
            return self._setup_render(None, step="code", notice=notice)
        if not self._same_origin(request):
            return self._refuse(403, "Form refused (wrong origin).")
        arrived = self.setup_throttle.now()
        form = await request.form(max_files=0, max_fields=3, max_part_size=1024)
        typed = str(form.get("code") or "")[:CODE_MAX]
        ip = self._ip(request)
        key = f"setup code from {ip}"

        def again(status: int, error: str) -> Response:  # the code is never shown again
            return self._setup_render(None, status, step="code", error=error, notice=None)

        wait = self.setup_throttle.wait(key, ip, limit=CODE_FAILURES)
        if wait > 0:
            log.warning("setup: a code from %s refused without checking it: too many wrong codes", ip)
            await self._pad(arrived)
            return again(429, code_throttled(math.ceil(wait / 60)))
        if not typed.strip():
            return again(400, CODE_EMPTY)
        if self.setup_throttle.busy(ip):
            await self._pad(arrived)
            return again(429, CODE_BUSY)
        self.setup_throttle.start(ip)
        try:
            right = await asyncio.to_thread(self.state.store.check_setup_code, typed)
        finally:
            self.setup_throttle.finish(ip)
        if not right:
            self.setup_throttle.failed(key, ip)
            log.warning("setup: a wrong, expired or used setup code from %s", ip)
            await self._pad(arrived)
            return again(401, CODE_REFUSED)
        self.setup_throttle.succeeded(key)
        saved = await self._saved()
        start = {k: fields.shown(saved.cfg, k) for k in (*CUCM_KEYS, *ACCESS_KEYS)}
        self._end_setup()  # one wizard at a time: a code typed again replaces the previous session
        session = self.setup_sessions.create(f"setup ({ip})", "Installation", "setup")
        self._wizard = Wizard(session.id, ip, typed, start)
        log.warning("setup: the setup wizard was opened from %s with the setup code%s", ip,
                    "" if self.state.setup_mode else " (on a configured service: recovery)")
        response = self._redirect("/setup/cucm")
        response.set_cookie(SETUP_COOKIE, session.id, path="/", secure=True, httponly=True, samesite="strict")
        return response

    async def setup_quit(self, request: Request) -> Response:
        """“Quit Setup”: the setup session ends, nothing is saved."""
        session, wizard, refused = await self._setup_guard(request, post=True)
        if refused is not None:
            return refused
        form, refused = await self._form(request, session, max_files=0, max_fields=3, back=SETUP_PATH)
        if refused is not None:
            return refused
        log.info("setup: the wizard from %s was left (nothing saved)", wizard.ip)
        response = self._redirect(SETUP_PATH)
        self._end_setup(response)
        return response

    # ----- step “CUCM” ----------------------------------------------------------------

    def _cucm_page(self, session: Session, wizard: Wizard, status: int = 200, *, values: dict[str, Any],
                   errors: dict[str, str] | None = None, error: str | None = None, typed: bool = False,
                   chain: list[CertInfo] | None = None, ok: str | None = None, saved: Saved) -> Response:
        params = self._wizard_params(wizard, values)
        return self._setup_render(
            session, status, step="cucm", values=values, errors=errors or {}, error=error, ok=ok,
            typed=typed and not (wizard.password and wizard.password_for == params.binding),
            kept=bool(wizard.password and params is not None and wizard.password_for == params.binding),
            stored=saved.password_origin(CUCM_PASSWORD) if params is not None and self._stored_usable(saved, params)
            else "",
            chain=chain or [], cert_host=str(values.get("cucm.publisher") or ""), tested=wizard.cucm is not None,
            version=wizard.version,
        )

    def _wizard_params(self, wizard: Wizard, values: dict[str, Any]) -> CucmParams | None:
        try:
            return CucmParams(str(values["cucm.publisher"]), str(values["cucm.api_user"]),
                              str(values["cucm.axl_version"]), str(values[STEP_PEM["cucm"]] or ""))
        except KeyError:
            return None

    @staticmethod
    def _stored_usable(saved: Saved, params: CucmParams) -> bool:
        """A password already set (in the database) is used only for the account and host
        it belongs to: those of the current settings."""
        return (bool(saved.password_origin(CUCM_PASSWORD)) and saved.cfg.cucm_set
                and params_of(saved.cfg).binding == params.binding)

    async def _wizard_password(self, wizard: Wizard, saved: Saved, params: CucmParams) -> str | None:
        """The password for a test of `params`: the one typed in the wizard for them, else the
        one already set for them. None: it must be typed."""
        if wizard.password and wizard.password_for == params.binding:
            return wizard.password
        if self._stored_usable(saved, params):
            from ciscoumb import cli  # noqa: PLC0415 - the CLI's lookup (the database)

            try:
                return await asyncio.to_thread(cli.cucm_password, saved.cfg, self.state.store)
            except Exception:  # noqa: BLE001 - not readable now: it must be typed
                return None
        return None

    def _typed_values(self, form, keys: tuple[str, ...]) -> tuple[dict[str, Any], dict[str, str]]:
        """The values typed for `keys` (parsed), and {key: the page's message} for the others."""
        values: dict[str, Any] = {}
        errors: dict[str, str] = {}
        path = self.state.cfg.path
        for key in keys:
            spec = FIELDS[key]
            raw = str(form.get(spec.name) or "")
            try:
                values[key] = fields.parse(spec, raw)
                fields.check(spec, values[key], path)
            except FieldProblem as problem:
                errors[key] = problem.message
                values.setdefault(key, fields.parse_lenient(spec, raw))
        return values, errors

    async def setup_cucm(self, request: Request) -> Response:
        """Step “CUCM”: tested live (getCCMVersion) by “Test Connection” and “Next”; a failed
        test keeps nothing and says why. “Use the Certificate Presented by CUCM” reads the chain
        CUCM presents (not trusted) and puts it in the field, for the admin to compare its
        fingerprint with CUCM's."""
        session, wizard, refused = await self._setup_guard(request, post=request.method == "POST")
        if refused is not None:
            return refused
        saved = await self._saved()
        if request.method == "GET":
            return self._cucm_page(session, wizard, values=wizard.values(CUCM_KEYS, wizard.cucm), saved=saved)
        form, refused = await self._form(request, session, max_files=0, max_fields=12, back="/setup/cucm",
                                         max_part_size=MAX_PEM + 1024)
        if refused is not None:
            return refused
        action = str(form.get("action") or "next")
        values, errors = self._typed_values(form, CUCM_KEYS)
        typed = str(form.get("password") or "")
        params = self._wizard_params(wizard, values)
        if typed and "cucm.publisher" not in errors and "cucm.api_user" not in errors:
            if typed != wizard.password:  # a new password: the next steps need a live test with it again
                wizard.cucm, wizard.access, wizard.admins, wizard.notes = None, None, [], []
            # Kept for this account and host only (e.g. across “Use the Certificate Presented by CUCM”).
            wizard.password, wizard.password_for = typed, params.binding
        if action == "fetch":
            if "cucm.publisher" in errors:
                return self._cucm_page(session, wizard, 400, values=values, errors={"cucm.publisher":
                                       errors["cucm.publisher"]}, typed=bool(typed), saved=saved)
            chain, problem = await self._fetch_chain(session, values["cucm.publisher"])
            if chain is None:
                return self._cucm_page(session, wizard, 502, values=values, error=problem, typed=bool(typed),
                                       saved=saved)
            values[STEP_PEM["cucm"]] = certs.chain_pem(chain).strip()
            return self._cucm_page(session, wizard, values=values, chain=chain, typed=bool(typed), saved=saved,
                                   ok=CERT_CHECK.format(host=values["cucm.publisher"]))
        if errors:
            return self._cucm_page(session, wizard, 400, values=values, errors=errors, typed=bool(typed),
                                   error=fields.refused(len(errors)) + " " + NOT_KEPT, saved=saved)
        password = typed or await self._wizard_password(wizard, saved, params)
        if not password:
            again = PASSWORD_AGAIN if saved.password_origin(CUCM_PASSWORD) and saved.cfg.cucm_set else PASSWORD_MISSING
            return self._cucm_page(session, wizard, 400, values=values, errors={"password": again}, saved=saved)
        result = await self._live_check(session, wizard.ip, params, password, who=session.userid)
        del password
        if not result.ok:
            if result.refused and wizard.password_for == params.binding:
                wizard.password = wizard.password_for = None  # refused: not tried again
            if not result.busy:  # what the page shows is what was tested: the next steps wait for a test that works
                wizard.cucm, wizard.access, wizard.admins, wizard.notes = None, None, [], []
            errors = {result.field: result.text} if result.field else {}
            status = 503 if result.busy else 429 if result.detail == "throttled" else 400
            return self._cucm_page(session, wizard, status, values=values, errors=errors,
                                   error=result.text + " " + NOT_KEPT, saved=saved)
        if wizard.cucm != values:  # another CUCM or account: who is an admin is read again
            wizard.access, wizard.admins, wizard.notes = None, [], []
        wizard.cucm, wizard.version = values, result.version or ""
        if action == "test":
            return self._cucm_page(session, wizard, values=values, ok=result.text, saved=saved)
        session.flash.append(("ok", result.text))
        return self._redirect("/setup/admins")

    # ----- step “Administrators” ---------------------------------------------------------

    async def setup_admins(self, request: Request) -> Response:
        """Step “Administrators”: the admin groups and accounts, read live in CUCM with the
        tested account; refused when nobody could log in. “Read from CUCM” shows who could."""
        session, wizard, refused = await self._setup_guard(request, post=request.method == "POST")
        if refused is not None:
            return refused
        if wizard.cucm is None:
            session.flash.append(("warning", CUCM_FIRST))
            return self._redirect("/setup/cucm")

        def page(status: int = 200, **context) -> Response:
            context.setdefault("values", wizard.values(ACCESS_KEYS, wizard.access))
            context.setdefault("admins", wizard.admins)
            context.setdefault("notes", wizard.notes)
            context.setdefault("listed", wizard.access is not None)
            return self._setup_render(session, status, step="admins", **context)

        if request.method == "GET":
            return page()
        form, refused = await self._form(request, session, max_files=0, max_fields=6, back="/setup/admins",
                                         max_part_size=16 * 1024)
        if refused is not None:
            return refused
        action = str(form.get("action") or "next")
        values, errors = self._typed_values(form, ACCESS_KEYS)
        if not errors and not values["web.admin_groups"] and not values["web.admin_users"]:
            errors["web.admin_groups"] = fields.WHOLE_PROBLEMS[0][2]  # nobody could log in
        if errors:
            return page(400, values=values, errors=errors, error=fields.refused(len(errors)) + " " + NOT_KEPT)
        saved = await self._saved()
        params = self._wizard_params(wizard, wizard.cucm)
        password = await self._wizard_password(wizard, saved, params)
        if not password:  # tested a moment ago: its password must be typed again (e.g. refused since)
            wizard.cucm = None
            session.flash.append(("warning", PASSWORD_MISSING))
            return self._redirect("/setup/cucm")
        result = await self._live_check(session, wizard.ip, params, password, who=session.userid,
                                        groups=tuple(values["web.admin_groups"]), users=tuple(values["web.admin_users"]))
        del password
        if not result.ok:
            if not result.busy:  # the next steps wait for groups read with success
                wizard.access, wizard.admins, wizard.notes = None, [], []
            status = 503 if result.busy else 429 if result.detail == "throttled" else 400
            return page(status, values=values, error=result.text + " " + NOT_KEPT)
        admins, notes = result.admin_list, result.notes
        if not admins:
            wizard.access, wizard.admins, wizard.notes = None, [], []
            return page(400, values=values, admins=[], notes=notes, listed=True, error=NOBODY,
                        errors={"web.admin_groups": NOBODY})
        wizard.access, wizard.admins, wizard.notes = values, admins, notes
        log.info("setup: %d admin(s) from %s: %s", len(admins), wizard.ip, ", ".join(a.userid for a in admins))
        text = admins_can_log_in(len(admins))
        if action == "read":
            session.flash.append(("ok", text))
            return page()
        session.flash.append(("ok", text))
        return self._redirect("/setup/finish")

    # ----- “Finish” ----------------------------------------------------------------------------

    def _wizard_settings(self, wizard: Wizard) -> dict[str, Any]:
        """Every value the wizard sets, as store.set_settings takes them (an empty CA: unset)."""
        values = {**wizard.cucm, **wizard.access}
        for key in STEP_PEM.values():
            if not values[key]:
                values[key] = None
        return values

    async def setup_finish(self, request: Request) -> Response:
        """“Finish”: every value of the wizard (and the password typed, if one was) saved in
        one transaction, the code used up, the setup session ended; then Cisco UMB restarts
        (systemd starts it again, now set up)."""
        session, wizard, refused = await self._setup_guard(request, post=request.method == "POST")
        if refused is not None:
            return refused
        if wizard.cucm is None or wizard.access is None:
            session.flash.append(("warning", CUCM_FIRST if wizard.cucm is None else ACCESS_FIRST))
            return self._redirect(self._next_step(wizard))
        saved = await self._saved()
        params = self._wizard_params(wizard, wizard.cucm)
        typed = bool(wizard.password and wizard.password_for == params.binding)
        shown = {**wizard.cucm, **wizard.access}
        certificates = {key: str(shown[key] or "").count("-----BEGIN CERTIFICATE-----") for key in STEP_PEM.values()}

        def page(status: int = 200, **context) -> Response:
            return self._setup_render(session, status, step="finish", cucm=wizard.cucm, version=wizard.version,
                                      access=wizard.access, admins=wizard.admins, notes=wizard.notes,
                                      typed=typed, stored=saved.password_origin(CUCM_PASSWORD),
                                      certificates=certificates, **context)

        if request.method == "GET":
            return page()
        form, refused = await self._form(request, session, max_files=0, max_fields=4, back="/setup/finish")
        if refused is not None:
            return refused
        values = self._wizard_settings(wizard)
        merged = {**saved.settings, **values}
        try:
            cfg = fields.whole(self.state.cfg.path, merged)
        except ConfigError as exc:
            return page(400, error=fields.whole_problem(exc)[1] + " " + NOT_SAVED)
        problem = fields.startable(cfg)
        if problem:
            return page(400, error=problem + " " + NOT_SAVED)
        password = await self._wizard_password(wizard, saved, params)
        if not password:
            wizard.cucm = None
            session.flash.append(("warning", PASSWORD_MISSING))
            return self._redirect("/setup/cucm")
        secrets = {CUCM_PASSWORD: password} if typed else None
        del password
        by = f"setup ({wizard.ip})"
        store = self.state.store
        try:
            await asyncio.to_thread(store.set_settings, values, by, secrets)
        except (StoreError, sqlite3.Error) as exc:
            log.error("setup: saving the settings from %s failed: %s", wizard.ip, exc)
            return page(500, error="The settings could not be saved (database): nothing was saved. Try “Finish” "
                                   "again.")
        try:
            await asyncio.to_thread(store.use_setup_code)
        except sqlite3.Error as exc:  # saved: the code expires within the hour anyway
            log.error("setup: the setup code could not be used up: %s", exc)
        log.warning("setup finished from %s: CUCM %s (account %s%s), admin groups %s, admin users %s; settings saved "
                    "in the database", wizard.ip, values["cucm.publisher"], values["cucm.api_user"],
                    ", new password" if typed else "", values["web.admin_groups"], values["web.admin_users"])
        access, admins = wizard.access, wizard.admins
        restarted = self.state.request_restart()
        response = self._setup_render(None, step="done", restarted=restarted, access=access, admins=admins)
        self._end_setup(response)
        return response

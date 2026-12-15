"""The running service: data kept in memory, refreshed in the background, served over HTTP.

Background jobs (each keeps the last good data if a refresh fails; if CUCM refuses
its password, the jobs pause and soap.AuthGuard tries one request again every
35 minutes, so the account is never locked by Cisco UMB):
- admins:        who may use the config page, from CUCM's access control groups
                 (web.admin_refresh_seconds; only when the config page is on)

A job whose server cannot serve now (conditions.Unavailable) waits and tries again; a job
that keeps failing is logged when it starts failing, when the failure changes, and then
once an hour (LOG_REPEAT_SECONDS), never at every try.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import TYPE_CHECKING

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from ciscoumb.conditions import Unavailable
from ciscoumb.config import Config
from ciscoumb.cucm.admins import ADMIN_MAX_AGE, STALE, Admin, Admins, Stale, changes, load_admins
from ciscoumb.cucm.axl import AxlClient
from ciscoumb.cucm.soap import CucmAuthError
from ciscoumb.secrets import SecretRefused
from ciscoumb.store import Store

if TYPE_CHECKING:
    from ciscoumb.web.views import AdminViews

log = logging.getLogger(__name__)

RESTART_EXIT = 75  # the exit status of a restart asked for by the config page (systemd restarts it)
RETRY_SECONDS = 30
ADMIN_RELOAD_SECONDS = 10  # at most one on-demand read of the admin list this often
MANY_ADMINS = 20  # more than this many admins is worth a warning (wrong group configured?)
LOG_REPEAT_SECONDS = 3600  # a job failing the same way all along: logged again this often


def refused_by(exc: SecretRefused) -> str | None:
    """Which server refused Cisco UMB's password, for the job's status and /health: "cucm"
    (None: another). By class, so that cucm/soap.py stays as Cisco PDM has it."""
    if isinstance(exc, CucmAuthError):
        return "cucm"
    return None


class State:
    def __init__(
        self,
        cfg: Config,
        *,
        store: Store,
        axl: AxlClient | None = None,
        setup_mode: bool = False,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.axl = axl
        self.jobs: dict[str, dict[str, object]] = {}
        # A job failing (not a refused password, not a server that cannot serve): what it failed
        # with, as (exception class, status), and when that was last logged (monotonic).
        self._failing: dict[str, tuple[tuple[str, object], float]] = {}
        self.admins: Admins | None = None
        self._admins_lock = asyncio.Lock()
        self._admins_tried_at = -float("inf")  # end of the last read attempt, job or on demand (monotonic)
        # Setup mode: CUCM is not set up yet (no address, account or password anywhere): no job
        # runs, the config page opens the setup wizard.
        self.setup_mode = setup_mode
        # A restart asked for by the config page (settings changed): serve() then exits with
        # RESTART_EXIT, and systemd starts the service again with the new settings.
        self.restart_requested = False
        self.on_restart: Callable[[], None] | None = None  # set by serve(): stops the HTTP server
        self._group: asyncio.TaskGroup | None = None

    # ----- loaders ------------------------------------------------------

    async def load_admins(self) -> None:
        """Read who may use the config page (one read at a time)."""
        web = self.cfg.web
        async with self._admins_lock:
            try:
                admins = await load_admins(self.axl, web.admin_groups, web.admin_users)
            finally:
                self._admins_tried_at = time.monotonic()
            self._set_admins(admins)

    def _set_admins(self, admins: Admins) -> None:
        old = self.admins
        if old is None:
            names = ", ".join(f"{a.userid} ({a.kind})" for a in admins) or "nobody"
            log.info("admins: %d account(s) may use the config page: %s", len(admins), names)
        else:
            change = changes(old, admins)
            if change:
                log.info("admins: %s", change)
        for note in admins.notes:
            if old is None or note not in old.notes:
                log.warning("admins: %s", note)
        if len(admins) > MANY_ADMINS and (old is None or len(old) <= MANY_ADMINS):
            log.warning("admins: %d accounts may use the config page: is web.admin_groups right?", len(admins))
        self.admins = admins

    def admin(self, userid: str, kind: str | None = None) -> Admin | Stale | None:
        """The admin with this user ID (and kind), None if the account is not one,
        or STALE when the list was never read or is older than ADMIN_MAX_AGE."""
        admins = self.admins
        if admins is None or time.monotonic() - admins.loaded_at > ADMIN_MAX_AGE:
            return STALE
        admin = admins.get(userid)
        if admin is None or (kind is not None and admin.kind != kind):
            return None
        return admin

    def find_admin(self, typed: str) -> Admin | Stale | None:
        """The admin a login name designates (see Admins.find), None if it is not
        one, or STALE when the list was never read or is older than ADMIN_MAX_AGE."""
        admins = self.admins
        if admins is None or time.monotonic() - admins.loaded_at > ADMIN_MAX_AGE:
            return STALE
        return admins.find(typed, self.cfg.web.login_domain)

    def cucm_retry_at(self) -> float | None:
        """While CUCM refuses Cisco UMB's own password: when one request will try
        again (time.time() scale). None when CUCM accepts it."""
        retry_in = getattr(self.axl, "auth_retry_in", lambda: None)()
        return None if retry_in is None else time.time() + retry_in

    def admins_age(self) -> float | None:
        """Seconds since the admin list was read, None if never."""
        return None if self.admins is None else time.monotonic() - self.admins.loaded_at

    async def reload_admins(self) -> None:
        """Read the admin list again now, e.g. for a login name that is not in it,
        so that someone just added in CUCM need not wait for the next read.
        A read already running (this one's or the job's) is waited for and its
        result used, even if it failed; a read attempted less than
        ADMIN_RELOAD_SECONDS ago is not repeated. Errors keep the old list."""
        if self.axl is None:
            return
        web = self.cfg.web
        arrived = time.monotonic()
        async with self._admins_lock:  # callers that arrive together wait for one read
            if self._admins_tried_at >= arrived:  # a read ended while this caller waited
                return
            if time.monotonic() - self._admins_tried_at < ADMIN_RELOAD_SECONDS:
                return
            try:
                admins = await load_admins(self.axl, web.admin_groups, web.admin_users)
            except Exception as exc:
                log.warning("admins: reading the list again failed: %s", exc)
                return
            finally:
                self._admins_tried_at = time.monotonic()
            self._set_admins(admins)

    # ----- background jobs ----------------------------------------------

    def request_restart(self) -> bool:
        """Restart the service (settings saved on the config page): it stops serving and exits
        with RESTART_EXIT; systemd starts it again. False when nothing can restart it here."""
        if self.on_restart is None:
            return False
        self.restart_requested = True
        log.warning("restarting: settings were changed on the config page")
        self.on_restart()
        return True

    async def run(self) -> None:
        """Run the refresh jobs until cancelled. In setup mode, none (each of them needs CUCM)."""
        if self.setup_mode:
            return
        async with asyncio.TaskGroup() as group:
            self._group = group
            if self.axl is not None and self.cfg.web.admin_base_url:
                group.create_task(self._every("admins", self.cfg.web.admin_refresh_seconds, self.load_admins))

    def _job_info(self, name: str, *drop: str) -> dict[str, object]:
        """A job's status as it is, less the marks of another outcome (`drop`)."""
        return {k: v for k, v in self.jobs.get(name, {}).items() if k not in drop}

    async def _every(
        self, name: str, seconds: float, job: Callable[[], Awaitable[None]], wake: asyncio.Event | None = None,
        wake_paused: bool = False,
    ) -> None:
        """Run `job` every `seconds` (sooner when `wake` is set). `wake_paused`: also during a
        pause after a refused password, or while a server cannot serve (Stalwart: its client
        refuses to send while the pause holds, so a woken run sends nothing until
        “cisco-umb stalwart reset” ends it)."""
        while True:
            started = time.monotonic()
            try:
                await job()
            except asyncio.CancelledError:
                raise
            except SecretRefused as exc:
                self._failing.pop(name, None)
                info = self._job_info(name, "waiting", "reason", "failures")
                retry_in = getattr(exc, "retry_in", None)
                if retry_in is None:  # no safe time to try again: retrying would only lock the account
                    log.error("%s refresh stopped until the service restarts: %s", name, exc)
                    self.jobs[name] = {
                        **info, "error": str(exc), "failed_at": time.time(), "stopped": True,
                        "refused_by": refused_by(exc),
                    }
                    return
                # CUCM: soap.AuthGuard sends one request again after its pause.
                if not info.get("paused"):
                    log.error("%s refresh paused: %s", name, exc)
                self.jobs[name] = {
                    **info, "error": str(exc), "failed_at": time.time(), "paused": True, "refused_by": refused_by(exc)
                }
                if wake is not None and wake_paused:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), max(retry_in, 1.0))
                    wake.clear()
                else:
                    await asyncio.sleep(max(retry_in, 1.0))
                continue
            except Unavailable as exc:  # the server cannot serve now: nothing is wrong with this job
                self._failing.pop(name, None)
                old = self.jobs.get(name, {})
                if not old.get("waiting") or old.get("reason") != exc.reason:
                    log.warning("%s refresh waiting: %s", name, exc.reason)
                info = self._job_info(name, "paused", "refused_by", "error", "failures")
                self.jobs[name] = {**info, "waiting": True, "reason": exc.reason, "failed_at": time.time()}
                if wake is not None and wake_paused:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), max(exc.retry_in, 1.0))
                    wake.clear()
                else:
                    await asyncio.sleep(max(exc.retry_in, 1.0))
                continue
            except Exception as exc:  # keep the last good data and try again
                # Not a refused password (any more), not waiting: neither "paused" nor "waiting".
                info = self._job_info(name, "paused", "refused_by", "waiting", "reason")
                failures = int(info.get("failures", 0)) + 1
                # The same failure is told by its class and status, not its text: texts carry
                # numbers that change at every try (timings, retry delays).
                key = (type(exc).__name__, getattr(exc, "status", None))
                logged = self._failing.get(name)
                now = time.monotonic()
                if logged is None or logged[0] != key:
                    log.warning("%s refresh failed: %s", name, exc)
                    self._failing[name] = (key, now)
                elif now - logged[1] >= LOG_REPEAT_SECONDS:
                    log.warning("%s refresh still failing (%d times): %s", name, failures, exc)
                    self._failing[name] = (key, now)
                self.jobs[name] = {**info, "error": str(exc), "failed_at": time.time(), "failures": failures}
                await asyncio.sleep(min(seconds, RETRY_SECONDS))
                continue
            if self.jobs.get(name, {}).get("waiting"):
                log.info("%s refresh works again", name)
            self._failing.pop(name, None)
            self.jobs[name] = {"ok_at": time.time(), "seconds": round(time.monotonic() - started, 2)}
            if wake is None:
                await asyncio.sleep(seconds)
            else:
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), seconds)
                wake.clear()

    async def aclose(self) -> None:
        for client in (self.axl,):
            if client is not None:
                await client.aclose()
        await asyncio.to_thread(self.store.close)

    def health(self) -> dict[str, object]:
        now = time.time()
        jobs = {
            name: {k: (round(now - v) if k.endswith("_at") else v) for k, v in info.items()}
            for name, info in self.jobs.items()
        }
        # Listed by who refused the password (refused_by) and by "waiting", not by the jobs' names.
        stopped = sorted(name for name, info in self.jobs.items() if info.get("stopped"))
        paused = {name: info.get("refused_by") for name, info in self.jobs.items() if info.get("paused")}
        waiting = sorted(name for name, info in self.jobs.items() if info.get("waiting"))
        ready = (
            not self.setup_mode
            and not stopped
            and not any(by != "stalwart" for by in paused.values())  # a Stalwart pause is listed only
            and not waiting
        )
        return {
            "ready": ready,
            "setup_mode": self.setup_mode,
            "stopped (password refused, restart needed)": stopped,
            "paused (CUCM refused the password, retried every 35 minutes)": sorted(
                name for name, by in paused.items() if by == "cucm"),
            "admins": None if self.admins is None else len(self.admins),
            "jobs (seconds ago)": jobs,
        }


def create_app(state: State, *, run_jobs: bool = True, admin: AdminViews | None = None) -> Starlette:
    """/health and, when `admin` is given, the config page (/ui/)."""
    admin_routes = admin.routes() if admin is not None else []

    async def health(request: Request) -> JSONResponse:
        info = state.health()
        return JSONResponse(info, status_code=200 if info["ready"] else 503)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        task = asyncio.create_task(state.run()) if run_jobs else None
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await state.aclose()

    # Starlette's own answers (404, 405, ...) carry the config page's security headers too.
    errors = {HTTPException: admin.http_error} if admin is not None else None
    app = Starlette(routes=[*admin_routes, Route("/health", health)], lifespan=lifespan, exception_handlers=errors)
    # No "add/remove the trailing slash" redirects: behind Apache they would point
    # browsers to the backend's own address (http://cisco-umb/..., Apache's name for it).
    app.router.redirect_slashes = False
    return app

"""Command line.

Setup and settings (every setting but the bootstrap file's, /etc/cisco-umb/config.toml, is set on the config page;
no command changes one):
    cisco-umb setup-code [--minutes 60]  a one-time code that opens the config page's setup wizard (prints it once,
                                         and the address to open; the previous code stops working). --if-needed:
                                         only while CUCM is not set up yet (setup mode)
    cisco-umb settings                   every setting the config page sets: its value, and where it comes from (the
                                         config page or the default); CUCM's password: where only

CUCM:
    cisco-umb check                      test CUCM (AXL, UDS, the admin list) and the database
    cisco-umb admins                     who may use the config page (web.admin_groups, web.admin_users: System >
                                         Configuration Site Access)
    cisco-umb admins test axluser        check one admin's password with CUCM, as the login page will

Service:
    cisco-umb serve
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ciscoumb import config as config_mod
from ciscoumb.config import (
    ACCESS_MENU,
    BOOTSTRAP,
    CUCM_MENU,
    PAGE_SETTINGS,
    SETTING_MENUS,
    Config,
    ConfigError,
    setting_menu,
)
from ciscoumb.cucm import soap
from ciscoumb.cucm.admins import APPLICATION, END, KIND_NAMES, admin_roles, load_admins, role_warning
from ciscoumb.cucm.axl import AxlClient
from ciscoumb.cucm.logins import ACCEPTED, INVALID, NO_ROLE, REFUSED, AxlLogin, valid_password
from ciscoumb.cucm.uds import UdsClient, UdsNoAccess, valid_userid
from ciscoumb.secrets import SecretError
from ciscoumb.store import Store, StoreError

log = logging.getLogger("ciscoumb")


# ----- the config page's settings, setup mode ------------------------------


def set_on_page(key: str) -> str:
    """Where an error text sends the admin to set a setting: the config page."""
    return f"the config page ({setting_menu(key)})"


def setup_url(cfg: Config) -> str:
    """The setup wizard's address ("" without a config page)."""
    return f"{cfg.web.admin_base_url}/setup" if cfg.web.admin_base_url else ""


def setup_where(cfg: Config) -> str:
    """Where to go with a setup code."""
    if cfg.web.admin_base_url:
        return f"open {setup_url(cfg)} with a code from \"cisco-umb setup-code\""
    return f"set web.admin_base_url in {cfg.path} first: the setup wizard is on the config page"


CUCM_PASSWORD = "cucm_password"  # the secret: the API user's password


def no_password_text(cfg: Config) -> str:
    """Why CUCM cannot be used: its password is set nowhere (setup mode)."""
    return (f"CUCM's password (of {cfg.cucm.api_user}) is set nowhere: Cisco UMB is in setup mode; {setup_where(cfg)} "
            f"(the setup wizard tests it and saves it on the config page, {CUCM_MENU})")


def cucm_password(cfg: Config, store: Store | None) -> str:
    """The API user's password, as set on the config page (kept in the database)."""
    if not cfg.cucm_set:
        raise ConfigError("CUCM is not set up yet: open the config page's setup with a code from "
                          "\"cisco-umb setup-code\"")
    stored = store.secret(CUCM_PASSWORD) if store is not None else None
    if not stored:
        raise SecretError(no_password_text(cfg))
    return stored


def cucm_password_origin(cfg: Config, store: Store | None) -> str:
    """Where the API user's password comes from: "database" (set on the config page) or ""
    (nowhere: setup mode)."""
    return "database" if store is not None and store.secret(CUCM_PASSWORD) else ""


def setup_needs(cfg: Config, store: Store | None) -> list[str]:
    """What the service lacks to start normally (CUCM's address, Cisco UMB's account there and
    its password); empty: it does not start in setup mode (the config page's setup wizard sets
    these)."""
    needs = []
    if not cfg.cucm.publisher:
        needs.append("CUCM's address (cucm.publisher)")
    if not cfg.cucm.api_user:
        needs.append("Cisco UMB's CUCM account (cucm.api_user)")
    if not cucm_password_origin(cfg, store):
        needs.append("its password")
    return needs


def password_origin_text(cfg: Config, store: Store) -> str:
    """Where CUCM's password comes from, for cisco-umb settings and check: never its value."""
    if cucm_password_origin(cfg, store) == "database":
        at, by = store.secret_info(CUCM_PASSWORD) or ("?", None)
        return f"set on the config page {at}" + (f" by {by}" if by else "")
    return "not set"


ORIGIN_WORDS = {"database": "set on the config page", "default": "default"}


def origin_text(cfg: Config, key: str, info: Mapping[str, tuple[str, str | None]]) -> str:
    """Where a PAGE_SETTINGS value comes from: database (when, by whom) or default."""
    origin = cfg.origins.get(key, "default")
    if origin == "database" and key in info:
        at, by = info[key]
        return f"database (set on the config page {at}" + (f" by {by})" if by else ")")
    return origin


def _printable(text: str) -> str:
    """A value for the terminal: control characters as escapes, never sent as they are."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def setting_text(cfg: Config, key: str) -> str:
    """A setting's effective value, in TOML syntax (a pasted CA certificate: how many; it is
    long)."""
    section, name = key.split(".", 1)
    value = getattr(getattr(cfg, section), name)
    if key.endswith(".ca_pem") and value:
        return f"{value.count('-----BEGIN CERTIFICATE-----')} PEM certificate(s)"

    def toml(value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, int):
            return str(value)
        if isinstance(value, (tuple, list)):
            return "[" + ", ".join(toml(v) for v in value) + "]"
        if isinstance(value, (set, frozenset)):
            return "[" + ", ".join(toml(v) for v in sorted(value, key=str)) + "]"
        return json.dumps("" if value is None else str(value), ensure_ascii=False)

    return _printable(toml(value))


def settings_summary(cfg: Config, store: Store) -> str:
    """One line for cisco-umb check: where the settings come from."""
    counts = Counter(cfg.origins.get(key, "default") for key in PAGE_SETTINGS)
    where = "set on the config page" if cucm_password_origin(cfg, store) else "not set"
    return (f"{counts['database']} set on the config page, {counts['default']} default (see \"cisco-umb settings\"); "
            f"CUCM's password {where}")


def cucm_clients(cfg: Config, store: Store | None = None) -> AxlClient:
    """The AXL client for the API user, with its own AuthGuard: once CUCM refuses the
    password, it is not sent again before the guard's pause has passed."""
    password = cucm_password(cfg, store)
    tls = soap.tls_context(cfg.cucm.ca_pem)
    c = cfg.cucm
    guard = soap.AuthGuard()
    return AxlClient(c.publisher, c.api_user, password, version=c.axl_version, verify=tls, guard=guard)


def refuse_root(database: Path) -> None:
    """As root, refuse to open a database that belongs to another user (the cisco-umb user):
    files root would leave next to it (its -wal and -shm) could stop the service. Run the
    command line as that user: sudo -u cisco-umb cisco-umb ..."""
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0:
        return
    try:
        owner = database.parent.stat().st_uid
    except OSError:
        return  # not there yet: nothing of the service's to spoil
    if owner != 0:
        raise ConfigError(f"run cisco-umb as the owner of {database.parent} (sudo -u cisco-umb cisco-umb ...), not as "
                          "root")


def effective_config(path: str | Path | None) -> Config:
    """The bootstrap file and the settings set on the config page (kept in the database). A
    new install has no database yet: the bootstrap file and the defaults."""
    cfg = config_mod.load(path)
    database = cfg.database.path
    refuse_root(database)
    if not database.exists():
        return cfg
    store = Store(database)
    try:
        overrides = store.settings()
    finally:
        store.close()
    return config_mod.load(path, overrides) if overrides else cfg


class Context:
    """Clients and storage, created only when a command needs them."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self._axl: AxlClient | None = None
        self._store: Store | None = None

    def _cucm(self) -> None:
        self._axl = cucm_clients(self.cfg, self.store)

    @property
    def axl(self) -> AxlClient:
        if self._axl is None:
            self._cucm()
        return self._axl

    @property
    def store(self) -> Store:
        if self._store is None:
            self._store = Store(self.cfg.database.path)
        return self._store

    def cucm_missing(self) -> list[str]:
        """What CUCM lacks to be used (setup mode); empty when it can be."""
        return setup_needs(self.cfg, self.store)

    async def aclose(self) -> None:
        for client in (self._axl,):
            if client is not None:
                await client.aclose()
        if self._store is not None:
            self._store.close()


# ----- setup and settings ---------------------------------------------------

SETUP_MINUTES_MAX = 24 * 60


def _local_time(cfg: Config, when: datetime) -> str:
    """A time as the config page shows times: in web.timezone (else the server's)."""
    zone = ZoneInfo(cfg.web.timezone) if cfg.web.timezone else None
    return when.astimezone(zone).strftime("%Y-%m-%d %H:%M %Z").strip()


async def cmd_setup_code(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """A one-time code that opens the config page's setup wizard: printed here once, kept
    only as a digest, never logged; a new code replaces the previous one. Run as the
    cisco-umb user (the installer does). On a service that is set up, the code opens the
    wizard all the same: the way back in when nobody can log in any more."""
    if not 1 <= args.minutes <= SETUP_MINUTES_MAX:
        raise ConfigError(f"--minutes must be 1 to {SETUP_MINUTES_MAX}")
    needs = ctx.cucm_missing()
    if args.if_needed and not needs:  # an upgrade (deploy/install.sh): nothing to set up, config page or not
        print("CUCM is set up: no setup code needed (\"cisco-umb setup-code\" prints one when nobody can log in to the "
              "config page any more)")
        return 0
    if not cfg.web.admin_base_url:
        raise ConfigError(f"web.admin_base_url is not set in {cfg.path}: the setup wizard is on the config page "
                          "(deploy/install.sh writes it)")
    had = ctx.store.setup_code_valid()
    code = ctx.store.new_setup_code(args.minutes * 60)
    log.warning("%s issued a one-time code for the config page's setup wizard, valid %d minute(s)%s", _operator(),
                args.minutes, "; the previous one no longer works" if had else "")
    until = _local_time(cfg, datetime.now().astimezone() + timedelta(minutes=args.minutes))
    print(f"Setup code: {code}")
    print(f"Open {setup_url(cfg)} and type it there before {until} ({args.minutes} min). It works until the setup is "
          "done; only the last code printed works.")
    print("Open it at exactly that address: its name must resolve from your browser (opened by IP address or by "
          "another name, its forms are refused).")
    print("The previous setup code no longer works: only this one does." if had else
          "Only one code works at a time: a new one replaces this one.")
    if needs:
        print(f"Setup mode: {', '.join(needs)} set nowhere yet.")
    else:
        print("CUCM is set up: the wizard starts from the current settings (to log in again when nobody can).")
    return 0


async def cmd_settings(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Every setting the config page sets, its value and where it comes from; CUCM's
    password: only where it comes from, never what it is. Nothing is asked of CUCM, and
    nothing is changed: settings are changed on the config page only."""
    info = ctx.store.setting_info()
    print(f"Configuration file  {cfg.path}")
    for note in cfg.notes:
        print(f"WARNING: {note}")
    print("Origins: database = set on the config page; default = Cisco UMB's own")
    print()
    print("In config.toml only (Cisco UMB needs them before its database and pages exist; the installer writes them):")
    for key in BOOTSTRAP:
        print(f"  {key:<38} {setting_text(cfg, key)}")
    for menu in SETTING_MENUS:
        print()
        print(menu)
        for key in PAGE_SETTINGS:
            if setting_menu(key) == menu:
                print(f"  {key:<38} {setting_text(cfg, key):<32} {origin_text(cfg, key, info)}")
        if menu == CUCM_MENU:
            print(f"  {'CUCM password':<38} {password_origin_text(cfg, ctx.store)}")
    print()
    needs = ctx.cucm_missing()
    if needs:
        print(f"Setup mode: yes, the service starts in setup mode: {', '.join(needs)} set nowhere; {setup_where(cfg)}")
    else:
        print("Setup mode: no, CUCM is set up: the service starts normally")
    if ctx.store.setup_code_valid():
        print("A setup code can still be used (\"cisco-umb setup-code\" prints a new one, which replaces it).")
    return 0


# ----- CUCM commands ------------------------------------------------------


SETUP_MODE_LINE = "setup mode: CUCM not set up yet (cisco-umb setup-code)"


async def cmd_check(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Test CUCM and the database. In setup mode (CUCM not set up yet), CUCM is not tested:
    it says so first, and how to set it up; 1 then."""
    needs = ctx.cucm_missing()
    if needs:
        print(SETUP_MODE_LINE)
        print(f"               {', '.join(needs)} set nowhere: {setup_where(cfg)}")
    print(f"Configuration  {cfg.path}")
    for note in cfg.notes:
        print(f"               WARNING: {note}")
    print(f"Settings       {settings_summary(cfg, ctx.store)}")
    if needs:
        print("CUCM           not checked (setup mode)")
    else:
        await _check_cucm(cfg, ctx)
    print(f"Database       {cfg.database.path}: OK")
    return 1 if needs else 0


async def _check_cucm(cfg: Config, ctx: Context) -> None:
    """cisco-umb check's CUCM part: AXL, UDS and the admins."""
    version = await ctx.axl.ccm_version()
    print(f"AXL            {ctx.axl.url}  OK as {cfg.cucm.api_user}, CUCM {version}")

    if cfg.web.admin_base_url:
        uds = UdsClient(cfg.cucm.publisher, verify=soap.tls_context(cfg.cucm.ca_pem))
        print(f"UDS            {uds.base}/  OK, version {await uds.version()} (login check of the config page)")
        admins = await load_admins(ctx.axl, cfg.web.admin_groups, cfg.web.admin_users)
        print(f'Admins         {len(admins)} account(s) may use the config page (see "cisco-umb admins")')
        for note in admins.notes:
            print(f"               WARNING: {note}")


async def cmd_admins(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Who may use the config page, as Cisco UMB reads it from CUCM, and how each
    password will be checked. Read-only; no password is checked here."""
    web = cfg.web
    for title, key, names in (("Groups", "web.admin_groups", web.admin_groups),
                              ("Accounts", "web.admin_users", web.admin_users)):
        origin = ORIGIN_WORDS[cfg.origins.get(key, "default")]
        print(f"{title:<9} {', '.join(names) or 'none'}   ({key}, {origin}; {ACCESS_MENU})")
    if not web.admin_base_url:
        print(f"          The config page is off (web.admin_base_url is empty in {cfg.path}).")
    admins = await load_admins(ctx.axl, web.admin_groups, web.admin_users)
    roles: dict[str, tuple[str, ...]] | None = {}
    if len(admins):
        try:  # only hints: the list is shown without them if they cannot be read
            roles = await admin_roles(ctx.axl, admins, web.admin_groups, web.admin_users)
        except (soap.CucmError, httpx.HTTPError) as exc:
            roles = None
            print(f"          (roles could not be read, so no role hints: {exc})")
    print()
    if not len(admins):
        print(f"Nobody may use the config page: choose who may on {ACCESS_MENU}, or, when nobody can log in any more, "
              "with the setup wizard (a code from \"cisco-umb setup-code\").")
    for admin in admins:
        via = [*admin.groups, *(["web.admin_users"] if admin.named else [])]
        name = f"  {admin.display_name}" if admin.kind == END and admin.display_name != admin.userid else ""
        print(f"{admin.userid}{name}")
        print(f"    {KIND_NAMES[admin.kind]}, password checked by {admin.check}, admin through: {', '.join(via)}")
        warning = None if roles is None else role_warning(admin, roles.get(admin.key, ()))
        if warning:
            print(f"    WARNING: {warning}")
        if not valid_userid(admin.userid):
            print(f"    WARNING: {UNCHECKABLE_ID}")
        if admin.key == cfg.cucm.api_user.casefold():
            print("    NOTE: also Cisco UMB's own CUCM account (cucm.api_user)")
    for note in admins.notes:
        print(f"WARNING: {note}")
    return 0


LOCKOUT_WARNINGS = {
    APPLICATION: (
        "This sends the password to CUCM once, as the login page will. A wrong password counts as a\n"
        "failed logon of the account in CUCM's credential policy (the Default Credential Policy locks\n"
        "an account after 5 failures within 30 minutes, for 30 minutes)."
    ),
    END: (
        "This sends the password to CUCM once, as the login page will. CUCM checks an LDAP user's\n"
        "password with the directory (AD or LDS): a wrong one counts toward that directory's lockout\n"
        "policy, which may lock after fewer failures. A local end user follows CUCM's credential policy."
    ),
}


UNCHECKABLE_ID = (
    'Cisco UMB cannot check this CUCM user ID ("/", ":", "\\" or control characters, or too long), '
    "so this account cannot log in to the config page"
)


def _password_checker(cfg: Config, kind: str):
    """The check the login page uses for this kind of account: AXL or UDS."""
    tls = soap.tls_context(cfg.cucm.ca_pem)
    if kind == APPLICATION:
        return AxlLogin(cfg.cucm.publisher, version=cfg.cucm.axl_version, verify=tls)
    return UdsClient(cfg.cucm.publisher, verify=tls)


async def cmd_admins_test(cfg: Config, args: argparse.Namespace, ctx: Context) -> int:
    """Check one admin's password with CUCM, exactly as the login page will:
    only for an account in the admin list, with the check of its kind, once."""
    admins = await load_admins(ctx.axl, cfg.web.admin_groups, cfg.web.admin_users)
    admin = admins.find(args.userid, cfg.web.login_domain)
    if admin is None:
        print(
            f"{args.userid}: not an admin (see \"cisco-umb admins\"). The login page refuses it without asking CUCM,"
            " so no password is asked here either.",
            file=sys.stderr,
        )
        return 1
    if not valid_userid(admin.userid):
        print(f"{admin.userid}: {UNCHECKABLE_ID}. Nothing asked, nothing sent.", file=sys.stderr)
        return 1
    if not sys.stdin.isatty():
        raise ConfigError("run this command in a terminal: it asks for the password")
    print(f"{admin.userid}: {KIND_NAMES[admin.kind]}, password checked by {admin.check}.")
    try:  # a hint only, as in "cisco-umb admins"
        roles = await admin_roles(ctx.axl, admins, cfg.web.admin_groups, cfg.web.admin_users)
        warning = role_warning(admin, roles.get(admin.key, ()))
    except (soap.CucmError, httpx.HTTPError):
        warning = None
    if warning:
        print(f"WARNING: {warning}")
    print(LOCKOUT_WARNINGS[admin.kind])
    if admin.key == cfg.cucm.api_user.casefold():
        print(
            f"{admin.userid} is also Cisco UMB's own CUCM account: if CUCM locks it, Cisco UMB pauses its CUCM\n"
            "reads and tries again every 35 minutes, and nobody can log in to the config page meanwhile."
        )
    try:
        password = getpass.getpass(f"Password of {admin.userid} (empty: cancel): ")
    except (EOFError, KeyboardInterrupt):
        password = ""
    if not password:
        print("\ncancelled: nothing sent")
        return 1
    checker = _password_checker(cfg, admin.kind)
    outcome, detail = INVALID, ""
    try:
        if not valid_password(password):
            pass  # not sent, for either kind
        elif admin.kind == APPLICATION:
            result = await checker.check(admin.userid, password)
            outcome = result.outcome
            detail = f", CUCM {result.cucm_version}" if result.accepted else ""
        else:
            try:
                user = await checker.authenticate(admin.userid, password)
            except UdsNoAccess:
                outcome = NO_ROLE
            else:
                outcome = REFUSED if user is None else ACCEPTED
                detail = f" ({user.display_name})" if user is not None else ""
    finally:
        del password
    messages = {
        ACCEPTED: f"accepted by CUCM{detail}: this account can log in to the config page",
        REFUSED: "refused by CUCM: wrong password, account locked, or password expired"
        + (" (or, if CUCM answers so, no AXL role)" if admin.kind == APPLICATION else ""),
        NO_ROLE: "the password is right, but CUCM refuses the check: the account lacks the role "
        + ("\"Standard AXL API Access\" (or another AXL role)" if admin.kind == APPLICATION
           else "\"Standard CCM End Users\""),
        INVALID: "not sent: this password cannot be a CUCM password (control characters or too long)",
    }
    print(messages[outcome])
    return 0 if outcome == ACCEPTED else 1


def _operator() -> str:
    """Who ran the command, as the log names them."""
    return f"{os.environ.get('SUDO_USER') or os.environ.get('USER') or '?'} (command line)"


# ----- serve ----------------------------------------------------------------


def serve(cfg: Config) -> int:
    import uvicorn

    from ciscoumb.server import RESTART_EXIT, State, create_app

    for note in cfg.notes:
        log.warning("%s", note)
    store = Store(cfg.database.path)
    # Setup mode: CUCM's address, Cisco UMB's account there or its password is set nowhere
    # (setup_needs). No job runs; the config page's setup wizard (opened with
    # "cisco-umb setup-code") sets them.
    needs = setup_needs(cfg, store)
    setup_mode = bool(needs)
    if setup_mode:
        axl = None
        log.warning("setup mode: CUCM is not set up yet (%s set nowhere). Open %s with a code from "
                    "\"cisco-umb setup-code\" (run as the cisco-umb user)", ", ".join(needs),
                    setup_url(cfg) or "the config page")
    else:
        axl = cucm_clients(cfg, store)
    if setup_mode and not cfg.web.admin_base_url:
        raise ConfigError(f"setup mode needs the config page: set web.admin_base_url in {cfg.path} (deploy/install.sh "
                          "writes it)")
    state = State(cfg, store=store, axl=axl, setup_mode=setup_mode)
    admin = None
    if cfg.web.admin_base_url:
        from ciscoumb.web.views import AdminViews

        if setup_mode:  # nobody can log in yet: the setup wizard only
            admin = AdminViews(state, None, None)
        else:
            tls = soap.tls_context(cfg.cucm.ca_pem)
            admin = AdminViews(
                state,
                UdsClient(cfg.cucm.publisher, verify=tls),
                AxlLogin(cfg.cucm.publisher, version=cfg.cucm.axl_version, verify=tls),
            )
        log.info("config page enabled at %s", cfg.web.admin_base_url)
    where = (
        {"uds": cfg.web.listen_socket}
        if cfg.web.listen_socket
        else {"host": cfg.web.listen_host, "port": cfg.web.listen_port}
    )
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(state, admin=admin),
            **where,
            proxy_headers=False,  # the client IP is taken from X-Forwarded-For by Cisco UMB itself
            server_header=False,
            timeout_keep_alive=75,
            timeout_graceful_shutdown=25,  # a request in progress finishes within the unit's TimeoutStopSec=30
            access_log=False,  # Apache logs requests; Cisco UMB logs refusals and errors
            log_config=None,
        )
    )
    def restart() -> None:  # the config page saved settings: stop, and let systemd start Cisco UMB again
        server.should_exit = True

    state.on_restart = restart
    server.run()
    return RESTART_EXIT if state.restart_requested else 0


# ----- argument parsing -----------------------------------------------------

COMMAND = "cisco-umb"


class _HelpFormatter(argparse.HelpFormatter):
    """argparse's own, except that wrapping a help text never cuts "cisco-umb" (the command,
    its user, its paths) at its hyphen: it is wrapped as one word, with a non-breaking hyphen."""

    HELD = COMMAND.replace("-", "‑")

    def _split_lines(self, text: str, width: int) -> list[str]:
        lines = super()._split_lines(text.replace(COMMAND, self.HELD), width)
        return [line.replace(self.HELD, COMMAND) for line in lines]

    def _fill_text(self, text: str, width: int, indent: str) -> str:
        return super()._fill_text(text.replace(COMMAND, self.HELD), width, indent).replace(self.HELD, COMMAND)


class _Parser(argparse.ArgumentParser):
    """An ArgumentParser with _HelpFormatter; add_subparsers makes the subcommands' parsers
    of this class too."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("formatter_class", _HelpFormatter)
        super().__init__(*args, **kwargs)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="cisco-umb", description="Cisco UMB")
    parser.add_argument("-c", "--config", help="the bootstrap file (default: $CISCO_UMB_CONFIG or /etc/cisco-umb/config.toml)")
    parser.add_argument("-v", "--verbose", action="store_true", help="show progress messages")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser(
        "setup-code", help="print a one-time code that opens the config page's setup wizard (as the cisco-umb user)",
        description="A one-time code for the config page's setup wizard (<web.admin_base_url>/setup), printed once and "
                    "kept only as a digest; the previous code stops working. It also opens the wizard on a service "
                    "that is set up: the way back in when nobody can log in any more.",
    )
    p.add_argument("--minutes", type=int, default=60, help="how long it works (default: 60)")
    p.add_argument("--if-needed", action="store_true",
                   help="only while CUCM is not set up yet (setup mode): the installer uses it")
    p.set_defaults(func=cmd_setup_code)
    sub.add_parser(
        "settings", help="every setting the config page sets: its value and where it comes from (never a password)"
    ).set_defaults(func=cmd_settings)
    sub.add_parser("check", help="test CUCM and the database").set_defaults(func=cmd_check)
    a = sub.add_parser("admins", help="who may use the config page (read from CUCM)")
    a.set_defaults(func=cmd_admins)
    p = a.add_subparsers(dest="action").add_parser(
        "test", help="check one admin's password with CUCM, as the login page will (asks for it)"
    )
    p.add_argument("userid")
    p.set_defaults(func=cmd_admins_test)

    sub.add_parser("serve", help="run the service").set_defaults(func=None)
    return parser


async def _run(cfg: Config, args: argparse.Namespace) -> int:
    ctx = Context(cfg)
    try:
        return await args.func(cfg, args, ctx)
    finally:
        await ctx.aclose()


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose or args.command == "serve" else logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s" if args.command == "serve" else "%(levelname)s %(message)s",
    )
    # httpx logs every request URL at INFO; keep that out of normal output.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = effective_config(args.config)
        if args.command == "serve":
            return serve(cfg)
        return asyncio.run(_run(cfg, args))
    except (ConfigError, SecretError, soap.CucmError, StoreError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except httpx.TransportError as exc:
        print(f"error: cannot reach CUCM: {exc}", file=sys.stderr)
        return 2
    except httpx.InvalidURL as exc:
        print(f"error: invalid CUCM address (cucm.publisher: {CUCM_MENU}): {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"error: database {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

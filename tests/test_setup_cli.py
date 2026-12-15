"""The command line of a configuration done on the config page: cisco-umb setup-code (the
setup wizard's one-time code), cisco-umb settings (every setting and where it comes from,
never a password), cisco-umb check in setup mode, and the error texts that send to the config
page. (The bootstrap file as the installer writes it, and the installer: tests/test_deploy.py.)"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import re
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from ciscoumb import cli
from ciscoumb import config as config_mod
from ciscoumb.config import BOOTSTRAP, PAGE_SETTINGS
from ciscoumb.secrets import SecretError
from ciscoumb.store import Store
from tests.test_admins import SUPER, AdminAxl, AdminContext
from tests.test_cli import EXAMPLE, EXAMPLE_SETTINGS, FakeAxl, FakeContext, run

CODE_RE = re.compile(r"Setup code: ([a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4}-[a-z0-9]{4})\n")
URL = "https://svc.example.test/umb"
CUCM_SECRET = "Cucm-Secret-4f9a!"
ENV_SECRET = "Env-Secret-77b2!"
FILE_SECRET = "File-Secret-31c8!"
STALWART_SECRET = "Stalwart-Key-" + "k" * 24
# CUCM's address and account, as the setup wizard sets them on the config page (in the database).
CUCM = {"cucm.publisher": "cucm-pub.example.test", "cucm.api_user": "cisco-umb-api"}


def config_file(tmp_path: Path, cucm: bool = True, admin: bool = True, extra: str = "") -> Path:
    """A bootstrap file as the installer writes it, and a database with CUCM's address and
    account set on the config page (`cucm`), or none (a new install: setup mode)."""
    path = tmp_path / "config.toml"
    text = f"""
[database]
path = "{(tmp_path / 'cisco-umb.db').as_posix()}"
[web]
listen_socket = ""
admin_base_url = "{URL if admin else ''}"
"""
    path.write_text(text + extra, encoding="utf-8")
    if cucm:
        with db(tmp_path) as store:
            store.set_settings(CUCM)
    return path


@contextlib.contextmanager
def db(tmp_path: Path) -> Iterator[Store]:
    """The database, between two commands."""
    store = Store(tmp_path / "cisco-umb.db")
    try:
        yield store
    finally:
        store.close()


def main(capsys, *argv: str) -> tuple[int, str, str]:
    status = cli.main(list(argv))
    out, err = capsys.readouterr()
    return status, out, err


def logged(caplog) -> str:
    return "\n".join(r.getMessage() for r in caplog.records)


# ----- cisco-umb setup-code ------------------------------------------------------------


def test_setup_code_prints_a_code_once_and_the_address_and_never_logs_it(tmp_path, capsys, caplog):
    path = config_file(tmp_path, cucm=False)
    with caplog.at_level(logging.INFO):
        status, out, err = main(capsys, "-c", str(path), "setup-code")
    assert status == 0
    (code,) = CODE_RE.findall(out)
    assert out.count(code) == 1 and code.replace("-", "") not in out.replace(code, "")
    assert f"Open {URL}/setup and type it there" in out
    assert "Open it at exactly that address: its name must resolve from your browser" in out  # the Origin check
    assert "only the last code printed works" in out and "(60 min)" in out
    assert "Setup mode: CUCM's address (cucm.publisher), Cisco UMB's CUCM account (cucm.api_user), its password" in out
    with db(tmp_path) as store:
        assert store.check_setup_code(code)
    # Logged that a code was issued (WARNING), never the code itself.
    issued = [r for r in caplog.records if "one-time code" in r.getMessage()]
    assert issued and issued[0].levelno == logging.WARNING
    for text in (logged(caplog), err):
        assert code not in text and code.replace("-", "") not in text and code.upper() not in text


def test_a_new_setup_code_ends_the_previous_one(tmp_path, capsys):
    path = config_file(tmp_path, cucm=False)
    _, first_out, _ = main(capsys, "-c", str(path), "setup-code")
    (first,) = CODE_RE.findall(first_out)
    assert "Only one code works at a time" in first_out
    _, out, _ = main(capsys, "-c", str(path), "setup-code", "--minutes", "5")
    (second,) = CODE_RE.findall(out)
    assert first != second and first not in out
    assert "The previous setup code no longer works: only this one does." in out and "(5 min)" in out
    with db(tmp_path) as store:
        assert not store.check_setup_code(first) and store.check_setup_code(second)
        expires = store._read("SELECT expires_at FROM setup_code")[0]["expires_at"]
    assert 4 * 60 < expires - time.time() <= 5 * 60


def test_setup_code_refuses_root_on_the_services_database(tmp_path, capsys, monkeypatch):
    path = config_file(tmp_path, cucm=False)
    owned = tmp_path  # the database's folder, as the cisco-umb user owns it

    class Stat:
        st_uid = 1001

    real_stat = Path.stat
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(Path, "stat", lambda self, *a, **k: Stat() if self == owned else real_stat(self, *a, **k))
    status, out, err = main(capsys, "-c", str(path), "setup-code")
    monkeypatch.undo()
    assert status == 2 and "sudo -u cisco-umb cisco-umb" in err and "not as root" in err
    assert "Setup code" not in out
    assert not (tmp_path / "cisco-umb.db").exists()  # nothing written as root


def test_setup_code_if_needed_prints_none_on_a_service_that_is_set_up(tmp_path, capsys):
    path = config_file(tmp_path)
    with db(tmp_path) as store:
        store.set_secret("cucm_password", CUCM_SECRET, by="axluser")
    status, out, _ = main(capsys, "-c", str(path), "setup-code", "--if-needed")
    assert status == 0 and "CUCM is set up: no setup code needed" in out and not CODE_RE.search(out)
    with db(tmp_path) as store:
        assert not store.setup_code_valid()
    # Without --if-needed: a code all the same, the way back in when nobody can log in any more.
    status, out, _ = main(capsys, "-c", str(path), "setup-code")
    assert status == 0 and CODE_RE.search(out)
    assert "CUCM is set up: the wizard starts from the current settings" in out
    assert CUCM_SECRET not in out


def test_setup_code_if_needed_prints_one_in_setup_mode(tmp_path, capsys):
    path = config_file(tmp_path)  # CUCM's address and account, but its password set nowhere
    status, out, _ = main(capsys, "-c", str(path), "setup-code", "--if-needed")
    assert status == 0 and CODE_RE.search(out) and "Setup mode: its password set nowhere yet." in out


def test_setup_code_needs_the_config_page_and_a_sensible_time(tmp_path, capsys):
    status, out, err = main(capsys, "-c", str(config_file(tmp_path, cucm=False, admin=False)), "setup-code")
    assert status == 2 and "web.admin_base_url is not set" in err and "Setup code" not in out
    path = config_file(tmp_path, cucm=False)
    for minutes in ("0", str(cli.SETUP_MINUTES_MAX + 1)):
        status, out, err = main(capsys, "-c", str(path), "setup-code", "--minutes", minutes)
        assert status == 2 and "--minutes must be 1 to 1440" in err and "Setup code" not in out
    with db(tmp_path) as store:
        assert not store.setup_code_valid()


# ----- cisco-umb settings ------------------------------------------------------------------


def setting_lines(out: str) -> dict[str, str]:
    """cisco-umb settings: {key: its line}."""
    found = {}
    for line in out.splitlines():
        match = re.match(r"  ([a-z_]+\.[a-z_]+) ", line)
        if match:
            assert match.group(1) not in found, f"{match.group(1)} listed twice"
            found[match.group(1)] = line
    return found


def test_settings_lists_every_setting_with_its_value_and_origin(tmp_path, capsys):
    path = config_file(tmp_path, extra='[cucm]\naxl_version = "12.5"\n')  # ignored: a page setting
    with db(tmp_path) as store:
        store.set_settings({"cucm.axl_version": "14.0", "web.admin_groups": ["Cisco UMB Admins"]}, by="axluser")
        store.set_settings({"web.admin_refresh_seconds": 120})  # no one named: from the setup, say
    status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and not err
    lines = setting_lines(out)
    assert set(lines) == set(PAGE_SETTINGS) | set(BOOTSTRAP)
    assert re.search(r'"14\.0"\s+database \(set on the config page \d{4}-\d\d-\d\dT[^ ]+ by axluser\)$',
                     lines["cucm.axl_version"])  # never the file's "12.5"
    assert re.search(r'\["Cisco UMB Admins"\]\s+database \(set on the config page', lines["web.admin_groups"])
    assert re.search(r"120\s+database \(set on the config page [^ ]+\)$", lines["web.admin_refresh_seconds"])
    assert re.search(r'"cucm-pub\.example\.test"\s+database \(set on the config page [^ ]+\)$',
                     lines["cucm.publisher"])
    assert re.search(r'""\s+default$', lines["web.login_domain"])
    assert re.search(r"\[\]\s+default$", lines["web.admin_users"])
    assert f'"{URL}"' in lines["web.admin_base_url"]
    # Grouped by the config page's menu entry that sets them.
    menus = [out.index(f"\n{menu}\n") for menu in cli.SETTING_MENUS]
    assert menus == sorted(menus)
    assert menus[0] < out.index("  cucm.publisher") < menus[1] < out.index("  web.admin_groups")
    # The bootstrap keys, first; the file's page setting, ignored, named before them.
    note = out.index("WARNING: config.toml still sets cucm.axl_version: ignored, it is set on the config page only "
                     "(System > CUCM Settings). Remove it from config.toml (set it there first if it is not set yet).")
    assert out.index("Configuration file") < note < out.index("  database.path") < menus[0]
    assert "Origins: database = set on the config page; default = Cisco UMB's own" in out
    assert "file" not in out.replace("Configuration file", "").replace("from config.toml", "")
    assert "Setup mode: yes, the service starts in setup mode: its password set nowhere; open" in out
    assert f"open {URL}/setup with a code" in out


def test_settings_never_prints_a_password(tmp_path, capsys, caplog, monkeypatch):
    path = config_file(tmp_path)
    with db(tmp_path) as store:
        store.set_secret("cucm_password", CUCM_SECRET, by="axluser")
        store.set_secret("stalwart_example", STALWART_SECRET, by="axluser")
    monkeypatch.setenv("CISCO_UMB_CUCM_PASSWORD", ENV_SECRET)  # never read
    with caplog.at_level(logging.DEBUG):
        status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0
    for text in (out, err, logged(caplog)):
        for secret in (CUCM_SECRET, ENV_SECRET, STALWART_SECRET):
            assert secret not in text
    line = setting_lines(out.replace("  CUCM password", "  cucm.password"))["cucm.password"]
    assert re.search(r"set on the config page [^ ]+ by axluser$", line)
    assert "Setup mode: no, CUCM is set up: the service starts normally" in out


# What a file may still set: page settings, ignored and named.
PAGE_KEYS_IN_FILE = """[cucm]
publisher = "old-pub.example.test"
axl_version = "12.5"
"""


def old_secrets(tmp_path: Path) -> Path:
    """A secrets folder, with CUCM's password in it, and in the environment and a systemd
    credential: none of them is ever read."""
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "cucm_password").write_text(FILE_SECRET + "\n", encoding="utf-8")
    if os.name == "posix":
        (secrets / "cucm_password").chmod(0o600)
    return secrets


def test_settings_check_and_serve_name_what_the_file_still_sets_and_never_read_it(tmp_path, capsys, caplog,
                                                                                   monkeypatch):
    secrets = old_secrets(tmp_path)
    monkeypatch.setenv("CISCO_UMB_CUCM_PASSWORD", ENV_SECRET)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(secrets))
    path = config_file(tmp_path, extra=PAGE_KEYS_IN_FILE)
    status, out, err = main(capsys, "-c", str(path), "settings")
    assert status == 0 and not err
    notes = [
        "config.toml still sets cucm.publisher, cucm.axl_version: ignored, they are set on the config page only "
        "(System > CUCM Settings). Remove them from config.toml (set them there first if they are not set yet).",
    ]
    for note in notes:
        assert f"WARNING: {note}" in out
    lines = setting_lines(out)
    assert re.search(r'"cucm-pub\.example\.test"\s+database', lines["cucm.publisher"])  # the database's, not the file's
    assert re.search(r'"15\.0"\s+default$', lines["cucm.axl_version"])
    assert re.search(r"^  CUCM password\s+not set$", out, re.M)
    assert "Setup mode: yes, the service starts in setup mode: its password set nowhere" in out
    for text in (out, err):
        assert FILE_SECRET not in text and ENV_SECRET not in text

    status, out, err = main(capsys, "-c", str(path), "check")
    assert status == 1 and out.splitlines()[0] == cli.SETUP_MODE_LINE  # no password: setup mode
    for note in notes:
        assert f"               WARNING: {note}" in out

    import uvicorn

    from ciscoumb import server as server_module

    built = {}

    class Server:
        def __init__(self, config):
            self.should_exit = False

        def run(self):
            pass

    def create_app(state, *, admin=None):
        built["state"] = state
        return object()

    monkeypatch.setattr(server_module, "create_app", create_app)
    monkeypatch.setattr(uvicorn, "Server", Server)
    cfg = cli.effective_config(path)
    try:
        with caplog.at_level(logging.WARNING):
            assert cli.serve(cfg) == 0
    finally:
        built["state"].store.close()
    assert built["state"].setup_mode and built["state"].axl is None  # the file's or folder's password: never read
    for note in notes:
        assert note in logged(caplog)
    assert FILE_SECRET not in logged(caplog) and ENV_SECRET not in logged(caplog)


def test_settings_shows_a_pasted_certificate_by_its_count_and_a_pending_code(tmp_path, capsys):
    pem = "-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIUQ\n-----END CERTIFICATE-----\n"
    path = config_file(tmp_path)
    with db(tmp_path) as store:
        store.set_settings({"cucm.ca_pem": pem * 2})
        store.new_setup_code()
    _, out, _ = main(capsys, "-c", str(path), "settings")
    assert re.search(r"cucm\.ca_pem\s+2 PEM certificate\(s\)\s+database", out) and "MIIB" not in out
    assert "A setup code can still be used" in out


def test_settings_values_never_reach_the_terminal_as_control_characters(tmp_path):
    cfg = config_mod.load(config_file(tmp_path))
    odd = dataclasses.replace(cfg, web=dataclasses.replace(cfg.web, timezone="x\x1b]0;title\x07\x9b2J"))
    text = cli.setting_text(odd, "web.timezone")
    assert not any(c in text for c in "\x1b\x07\x9b") and "\\u001b" in text and "\\x9b" in text


def test_the_settings_are_grouped_as_the_config_pages_group_them():
    """cisco-umb settings and the error texts name the page that sets each setting, as the
    config page has them (web/settings.py)."""
    from ciscoumb.web.settings import PAGES

    for page in PAGES.values():  # the command line is English: the pages' English names
        for key in page.keys:
            assert cli.setting_menu(key) == f"System > {page.title}", key
    assert {cli.setting_menu(k) for k in PAGE_SETTINGS} == set(cli.SETTING_MENUS)


# ----- cisco-umb check -----------------------------------------------------


def test_check_in_setup_mode_says_so_first_and_does_not_ask_cucm(tmp_path, capsys, monkeypatch):
    def no_cucm(*args, **kwargs):
        raise AssertionError("CUCM must not be asked in setup mode")

    monkeypatch.setattr(cli, "cucm_clients", no_cucm)
    monkeypatch.setattr(cli, "UdsClient", no_cucm)
    status, out, err = main(capsys, "-c", str(config_file(tmp_path, cucm=False)), "check")
    assert status == 1 and "Traceback" not in out + err and not err
    lines = out.splitlines()
    assert lines[0] == "setup mode: CUCM not set up yet (cisco-umb setup-code)"
    assert lines[1].strip() == ("CUCM's address (cucm.publisher), Cisco UMB's CUCM account (cucm.api_user), its "
                                f'password set nowhere: open {URL}/setup with a code from "cisco-umb setup-code"')
    assert "CUCM           not checked (setup mode)" in lines
    assert lines[-1] == f"Database       {tmp_path / 'cisco-umb.db'}: OK"
    assert any(line.startswith("Settings       0 set on the config page") for line in lines)


def test_check_without_a_cucm_password_is_setup_mode_too(tmp_path, capsys):
    status, out, _ = main(capsys, "-c", str(config_file(tmp_path)), "check")
    assert status == 1 and out.splitlines()[0] == cli.SETUP_MODE_LINE
    assert out.splitlines()[1].strip().startswith("its password set nowhere: open")


class CheckAxl(FakeAxl):
    url = "https://cucm.example.test:8443/axl/"

    async def ccm_version(self):
        return "15.0.1"

    async def sql(self, query):
        return []


def test_check_says_where_the_settings_come_from(tmp_path, capsys):
    cfg = config_mod.load(EXAMPLE, {**EXAMPLE_SETTINGS, "web.login_domain": "example.net", "cucm.axl_version": "14.0"})
    cfg = dataclasses.replace(cfg, database=config_mod.DatabaseConfig(tmp_path / "db"),
                              web=dataclasses.replace(cfg.web, admin_base_url=""))
    ctx = FakeContext(cfg, tmp_path / "db")
    ctx._axl = CheckAxl()
    assert run(cli.cmd_check, cfg, ctx) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"Configuration  {EXAMPLE}"  # not setup mode: as before
    defaults = len(PAGE_SETTINGS) - len(EXAMPLE_SETTINGS) - 2
    assert lines[1] == (f"Settings       {len(EXAMPLE_SETTINGS) + 2} set on the config page, {defaults} default "
                        "(see \"cisco-umb settings\"); CUCM's password not set")
    assert lines[2] == "AXL            https://cucm.example.test:8443/axl/  OK as cisco-umb-api, CUCM 15.0.1"
    assert lines[3:] == [f"Database       {tmp_path / 'db'}: OK"]  # no config page: no UDS, no admin list


def test_check_reads_the_admin_list_and_tests_uds_with_the_config_page(tmp_path, capsys, monkeypatch):
    class Uds:
        base = "https://cucm-pub.example.net:8443/cucm-uds"

        def __init__(self, host, *, verify):
            assert host == "cucm-pub.example.net"

        async def version(self):
            return "15.0.1"

    class Axl(AdminAxl):
        url = CheckAxl.url

        async def ccm_version(self):
            return "15.0.1"

    monkeypatch.setattr(cli, "UdsClient", Uds)
    cfg = config_mod.load(EXAMPLE, {**EXAMPLE_SETTINGS, "web.admin_groups": [SUPER, "Typo Group"]})
    cfg = dataclasses.replace(cfg, database=config_mod.DatabaseConfig(tmp_path / "db"))
    ctx = AdminContext(cfg, tmp_path / "db", Axl(groups=[SUPER]))
    assert run(cli.cmd_check, cfg, ctx) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[3] == ("UDS            https://cucm-pub.example.net:8443/cucm-uds/  OK, version 15.0.1 (login check of "
                        "the config page)")
    assert lines[4] == 'Admins         3 account(s) may use the config page (see "cisco-umb admins")'
    assert lines[5] == ("               WARNING: web.admin_groups: CUCM has no access control group 'Typo Group': "
                        "nobody can log in through it")
    assert lines[6] == f"Database       {tmp_path / 'db'}: OK"


# ----- error texts that send to the config page -----------------------------------------


def test_no_cucm_password_sends_to_the_setup_not_to_a_secret_file(tmp_path, monkeypatch):
    secrets = old_secrets(tmp_path)
    monkeypatch.setenv("CISCO_UMB_CUCM_PASSWORD", ENV_SECRET)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(secrets))
    cfg = cli.effective_config(config_file(tmp_path))
    with db(tmp_path) as store:
        assert cli.cucm_password_origin(cfg, store) == "" and cli.setup_needs(cfg, store) == ["its password"]
        with pytest.raises(SecretError) as caught:
            cli.cucm_password(cfg, store)
    text = str(caught.value)
    assert "cisco-umb setup-code" in text and f"{URL}/setup" in text and "System > CUCM Settings" in text
    assert "chmod 600" not in text and "CISCO_UMB_CUCM_PASSWORD" not in text  # not "create a secret file"
    assert "secret" not in text and str(secrets) not in text and ENV_SECRET not in text
    with db(tmp_path) as store:
        store.set_secret("cucm_password", CUCM_SECRET)
        assert cli.cucm_password(cfg, store) == CUCM_SECRET  # the config page's, only


def test_error_texts_name_the_config_page(tmp_path, capsys, monkeypatch):
    assert cli.set_on_page("cucm.publisher") == "the config page (System > CUCM Settings)"
    assert "System > Configuration Site Access" in cli.set_on_page("web.login_domain")
    path = config_file(tmp_path)

    # a CUCM address httpx cannot use
    async def bad(cfg, args, ctx):
        raise httpx.InvalidURL("Invalid port: 'x'")

    monkeypatch.setattr(cli, "cmd_check", bad)
    status, _, err = main(capsys, "-c", str(path), "check")
    assert status == 2 and "System > CUCM Settings" in err and "Invalid port" in err


def test_admins_says_where_the_admin_settings_come_from(tmp_path, capsys):
    cfg = config_mod.load(EXAMPLE, {**EXAMPLE_SETTINGS, "web.admin_groups": [SUPER]})
    cfg = dataclasses.replace(cfg, database=config_mod.DatabaseConfig(tmp_path / "db"))
    ctx = AdminContext(cfg, tmp_path / "db", AdminAxl(app=[], end=[], groups=[SUPER]))
    assert run(cli.cmd_admins, cfg, ctx) == 0
    out = capsys.readouterr().out
    assert (f"Groups    {SUPER}   (web.admin_groups, set on the config page; System > Configuration Site "
            "Access)") in out
    assert "Accounts  none   (web.admin_users, default; System > Configuration Site Access)" in out
    assert "Nobody may use the config page: choose who may on System > Configuration Site Access, or" in out
    assert '(a code from "cisco-umb setup-code")' in out


def test_serve_in_setup_mode_logs_what_is_missing_and_where_to_go(tmp_path, monkeypatch, caplog):
    import uvicorn

    from ciscoumb import server as server_module

    built = {}

    class Server:
        def __init__(self, config):
            self.should_exit = False

        def run(self):
            pass

    def create_app(state, *, admin=None):
        built["state"] = state
        return object()

    monkeypatch.setattr(server_module, "create_app", create_app)
    monkeypatch.setattr(uvicorn, "Server", Server)
    cfg = cli.effective_config(config_file(tmp_path))
    try:
        with caplog.at_level(logging.WARNING):
            assert cli.serve(cfg) == 0
    finally:
        built["state"].store.close()
    assert built["state"].setup_mode
    assert f"setup mode: CUCM is not set up yet (its password set nowhere). Open {URL}/setup" in logged(caplog)


def test_setup_code_and_settings_are_in_the_help():
    text = cli.__doc__
    assert "cisco-umb setup-code [--minutes 60]" in text and "cisco-umb settings" in text
    parser = cli._parser()
    args = parser.parse_args(["setup-code"])
    assert args.func is cli.cmd_setup_code and args.minutes == 60 and not args.if_needed
    assert parser.parse_args(["settings"]).func is cli.cmd_settings


def test_setup_code_if_needed_on_an_upgrade_without_a_config_page(tmp_path, capsys):
    """A service with no config page (web.admin_base_url empty) and CUCM set up: the
    installer's “setup-code --if-needed” has nothing to do, and must not fail the upgrade."""
    path = config_file(tmp_path, admin=False)
    with db(tmp_path) as store:
        store.set_secret("cucm_password", CUCM_SECRET, by="axluser")
    status, out, _ = main(capsys, "-c", str(path), "setup-code", "--if-needed")
    assert status == 0 and "CUCM is set up: no setup code needed" in out
    status, _, err = main(capsys, "-c", str(path), "setup-code")  # without --if-needed: the wizard needs the page
    assert status == 2 and "web.admin_base_url is not set" in err

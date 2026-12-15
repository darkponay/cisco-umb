"""A fresh install's whole life, from the installer's bootstrap file to an admin on the config page.

1. deploy/install.sh writes the bootstrap file (config.example.toml, for the host) and there is
   no database yet;
2. "cisco-umb setup-code --if-needed", as the installer runs it, prints a one-time code and the
   address to open;
3. serve() starts in setup mode: every config page sends to the wizard, /health says setup_mode;
4. the wizard, with that code: CUCM tested live (a fake AXL behind the real client), the admins
   read live, “Finish”: one set_settings call, and a restart (exit 75);
5. started again: the settings and CUCM's password come from the database, not setup mode, the
   code is used up;
6. serve() in normal mode: an admin of the group chosen in the wizard logs in, lands on “About”,
   and “CUCM Settings” says each value comes from the “database”;
7. "cisco-umb settings" says where each setting comes from, never what the password is.

serve() itself builds the service both times (uvicorn.Server is replaced by one that serves the
app through a TestClient, as Apache would send it: /umb/ to /ui/, with X-Cisco-Umb-Https).
Nothing reaches the network: CUCM is a fake behind httpx.MockTransport. CUCM's password and the
admin's never appear in a response, a log record or the command line's output; the setup code
only in "cisco-umb setup-code"'s own output.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import stat
from datetime import date
from pathlib import Path

import httpx
import uvicorn
from starlette.testclient import TestClient

from ciscoumb import cli
from ciscoumb import server as server_module
from ciscoumb.config import PAGE_SETTINGS
from ciscoumb.cucm.axl import AxlClient
from ciscoumb.server import RESTART_EXIT
from ciscoumb.store import Store
from ciscoumb.web import setup as wizard_pages
from tests.test_settings_web import form_of
from tests.test_setup_web import API_USER, PASSWORD, PUBLISHER, SUPER, FakeCucm, status_box, text_of, words
from tests.test_web import FakeAxlLogin, FakeUds

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "deploy" / "install.sh"
EXAMPLE = ROOT / "config.example.toml"
HOST = "svc.example.test"  # install.sh --host svc.example.test
SITE = f"https://{HOST}"  # what the browser opens
BASE = f"{SITE}/umb"  # web.admin_base_url, as the installer writes it
SOCKET = "/run/cisco-umb/http.sock"
ORIGIN = {"Origin": SITE}
CLIENT_IP = "192.0.2.10"
APACHE = {"X-Cisco-Umb-Https": "1", "X-Forwarded-For": CLIENT_IP}  # what Apache's HTTPS site adds
SETUP_BY = f"setup ({CLIENT_IP})"
GROUP = "Cisco UMB Admins"  # the admin group chosen in the wizard (not Cisco UMB's default)
ADMIN = "jdupont"  # an end user in GROUP only
ADMIN_PASSWORD = "Uds-Pa55word!"  # hers, checked by (fake) UDS: never in a page or a log either
OUTSIDER = "bjones"  # in SUPER only: no longer an admin once GROUP is chosen
CODE_RE = re.compile(r"^Setup code: ([a-z0-9]{4}(?:-[a-z0-9]{4}){3})$", re.M)
# What the wizard sets (store.set_settings in one call): everything else keeps its default.
WIZARD_KEYS = {
    "cucm.publisher", "cucm.api_user", "cucm.axl_version", "cucm.ca_pem",
    "web.admin_groups", "web.admin_users",
}
NEEDS = ["CUCM's address (cucm.publisher)", "Cisco UMB's CUCM account (cucm.api_user)", "its password"]


# ----- 1. what deploy/install.sh writes ------------------------------------------------------------


def installers_bootstrap(tmp_path: Path) -> tuple[Path, Path]:
    """The bootstrap file as install.sh's bootstrap_file() writes it for HOST: its first line, then
    config.example.toml, with svc.example.net replaced by the host. Only the database's path is
    moved, from /var/lib/cisco-umb (the folder state_dir() makes, 0700) to one here. Returns the
    file and the database's path (not created)."""
    script = INSTALL.read_text(encoding="utf-8")
    # What this function does is what these lines of install.sh do.
    assert r'''printf '# Written by deploy/install.sh on %s for %s.\n' "$(date +%Y-%m-%d)" "$HOST"''' in script
    assert r'''sed "s/svc\.example\.net/$HOST/g" "$CODE/config.example.toml"''' in script
    assert 'install -d -m 700 -o cisco-umb -g cisco-umb "$STATE"' in script and "STATE=/var/lib/cisco-umb" in script
    assert "setup-code --if-needed" in script
    text = f"# Written by deploy/install.sh on {date.today():%Y-%m-%d} for {HOST}.\n"
    text += EXAMPLE.read_text(encoding="utf-8").replace("svc.example.net", HOST)
    state = tmp_path / "var-lib-cisco-umb"
    state.mkdir()
    if os.name == "posix":
        state.chmod(0o700)
    database = state / "cisco-umb.db"
    written = 'path = "/var/lib/cisco-umb/cisco-umb.db"'
    assert text.count(written) == 1
    text = text.replace(written, f'path = "{database.as_posix()}"')
    assert f'admin_base_url = "{BASE}"' in text and f'listen_socket = "{SOCKET}"' in text
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path, database


# ----- the walk's helpers --------------------------------------------------------------------------


class Recorder:
    """Everything the walk shows: every response and every command's output, searched at the end."""

    def __init__(self, capsys) -> None:
        self.capsys = capsys
        self.responses: list[httpx.Response] = []
        self.outputs: list[str] = []

    def client(self, app) -> TestClient:
        """A browser on BASE, through Apache's HTTPS site (its headers), keeping every response."""
        client = TestClient(app, base_url=SITE, headers=APACHE, follow_redirects=False)
        real = client.request

        def request(*args, **kwargs):
            response = real(*args, **kwargs)
            self.responses.append(response)
            return response

        client.request = request
        return client

    def main(self, *argv: str) -> tuple[int, str, str]:
        """A command, as the cisco-umb user types it."""
        status = cli.main(list(argv))
        out, err = self.capsys.readouterr()
        self.outputs.append(out + err)
        return status, out, err


def backend(location: str) -> str:
    """Where Apache sends a public address of the config page (ProxyPass /umb/ -> /ui/)."""
    assert location.startswith(BASE + "/"), location
    return "/ui/" + location[len(BASE) + 1:]


def redirected(response: httpx.Response, path: str) -> str:
    """The response sends the browser to BASE + path; returns where Apache sends that."""
    assert response.status_code == 303, (response.request.url, response.status_code, text_of(response)[:300])
    assert response.headers["location"] == BASE + path, (response.request.url, response.headers["location"])
    return backend(response.headers["location"])


def fake_uvicorn(monkeypatch, during):
    """uvicorn.Server as serve() uses it, without a socket: run() calls during(server), which serves
    server.config.app (the app serve() built) through a TestClient."""
    servers = []

    class Server:
        def __init__(self, config):
            self.config = config
            self.should_exit = False
            servers.append(self)

        def run(self):
            during(self)

    monkeypatch.setattr(uvicorn, "Server", Server)
    return servers


def logged_text(record: logging.LogRecord) -> str:
    text = record.getMessage() + repr(record.args)
    if record.exc_info:
        text += logging.Formatter().formatException(record.exc_info)
    return text + (record.exc_text or "")


# ----- the whole walk ------------------------------------------------------------------------------


def test_a_fresh_install_from_the_installers_file_to_an_admin_on_the_config_page(tmp_path, monkeypatch, capsys,
                                                                                caplog):
    monkeypatch.delenv("CISCO_UMB_CONFIG", raising=False)
    caplog.set_level(logging.DEBUG)
    rec = Recorder(capsys)

    # A fake CUCM behind the real AXL client: the wizard's live tests (web/cucmcheck) and the
    # service's own client (cli.cucm_clients) both reach it, never the network.
    cucm = FakeCucm().install(monkeypatch)
    cucm.end.append({"mapid": "3", "userid": ADMIN, "displayname": "Jeanne Dupont", "groupname": GROUP})
    assert GROUP in cucm.groups
    transport = httpx.MockTransport(cucm.handler)
    monkeypatch.setattr(cli, "AxlClient", lambda *a, **k: AxlClient(*a, transport=transport, retry_delay=0, **k))

    # serve() builds the app: keep what it gives create_app (the State and the AdminViews).
    apps = []
    real_create_app = server_module.create_app

    def create_app(state, *, admin=None, **kwargs):
        apps.append((state, admin))
        return real_create_app(state, admin=admin, **kwargs)

    monkeypatch.setattr(server_module, "create_app", create_app)

    # ----- 1. the bootstrap file, and no database ----------------------------------------------
    config, database = installers_bootstrap(tmp_path)
    cfg = cli.effective_config(config)
    assert not database.exists()  # effective_config reads the file alone, creates nothing
    assert cfg.web.admin_base_url == BASE and cfg.web.listen_socket == SOCKET and cfg.database.path == database
    assert not cfg.cucm_set and cfg.cucm.publisher == "" and cfg.cucm.api_user == ""
    assert all(cfg.origins[key] == "default" for key in PAGE_SETTINGS) and cfg.notes == ()  # the file sets none
    assert cli.setup_needs(cfg, None) == NEEDS

    # ----- 2. cisco-umb setup-code, as the installer runs it --------------------------------------
    status, out, err = rec.main("-c", str(config), "setup-code", "--if-needed")
    assert status == 0 and not err, err
    (code,) = CODE_RE.findall(out)
    assert out.count(code) == 1
    assert f"Open {BASE}/setup and type it there before " in out and "(60 min)" in out
    assert f"Setup mode: {', '.join(NEEDS)} set nowhere yet." in out
    assert database.exists()
    if os.name == "posix":  # it keeps passwords: Cisco UMB's own user only
        assert stat.S_IMODE(database.stat().st_mode) == 0o600
    assert any("issued a one-time code for the config page's setup wizard" in r.getMessage() for r in caplog.records)

    # ----- 3 and 4. the service in setup mode, and the setup wizard --------------------------------
    calls = []

    def in_setup_mode(server):
        state, admin = apps[-1]
        assert server.config.uds == SOCKET  # where Apache's ProxyPass sends
        assert state.setup_mode and state.axl is None  # no CUCM client at all
        assert admin is not None and admin.uds is None and admin.axl_login is None  # AdminViews(state, None, None)
        real_set = state.store.set_settings

        def set_settings(values, by=None, secrets=None):
            calls.append((dict(values), by, dict(secrets or {})))
            return real_set(values, by, secrets)

        monkeypatch.setattr(state.store, "set_settings", set_settings)
        with rec.client(server.config.app) as client:  # with its lifespan: the service's jobs run (none here)
            # 3. Every config page sends to the wizard, the login page too.
            for path in ("/ui/", "/ui/login", "/ui/admins", "/ui/settings/cucm", "/ui/settings/access",
                         "/ui/about"):
                redirected(client.get(path), "/setup")
            redirected(client.post("/ui/login", data={"username": ADMIN, "password": ADMIN_PASSWORD},
                                   headers=ORIGIN), "/setup")
            health = client.get("/health")
            assert health.status_code == 503 and health.json()["setup_mode"] is True
            assert health.json()["ready"] is False and state.jobs == {}

            # 4. The wizard. “Code”:
            page = client.get("/ui/setup")
            assert page.status_code == 200 and 'name="code"' in page.text
            assert "Cisco UMB is not linked to CUCM yet" in text_of(page)
            step = redirected(client.post("/ui/setup", data={"code": code}, headers=ORIGIN), "/setup/cucm")

            # “CUCM”: typed, “Test Connection” (live), then “Next” (tested again, the password kept).
            page = client.get(step)
            assert page.status_code == 200 and 'name="cucm-publisher"' in page.text
            typed = {**form_of(page), "cucm-publisher": PUBLISHER, "cucm-api-user": API_USER, "password": PASSWORD}
            assert typed["cucm-axl-version"] == "15.0" and typed["cucm-ca-pem"] == ""  # as shown
            tested = client.post("/ui/setup/cucm", data={**typed, "action": "test"}, headers=ORIGIN)
            assert tested.status_code == 200, status_box(tested)
            assert f"Connection to CUCM successful: {PUBLISHER} answers AXL" in status_box(tested)
            assert cucm.sent() == [("axl", "getCCMVersion", API_USER, PUBLISHER)]
            assert state.store.settings() == {} and state.store.secret(cli.CUCM_PASSWORD) is None  # nothing saved
            following = {**form_of(tested), "action": "next"}
            assert following["password"] == "" and following["cucm-publisher"] == PUBLISHER  # never shown again
            step = redirected(client.post("/ui/setup/cucm", data=following, headers=ORIGIN), "/setup/admins")

            # “Administrators”: GROUP instead of the default, read live with the account just tested.
            page = client.get(step)
            assert page.status_code == 200 and SUPER in page.text  # Cisco UMB's default, shown first
            chosen = {**form_of(page), "web-admin-groups": GROUP, "web-admin-users": ""}
            read = client.post("/ui/setup/admins", data={**chosen, "action": "read"}, headers=ORIGIN)
            assert read.status_code == 200, status_box(read)
            assert "1 account will be able to log in to the configuration site." in text_of(read)
            assert "Jeanne Dupont" in words(read) and OUTSIDER not in read.text
            assert all(r[2] == API_USER for r in cucm.sent("axl"))
            step = redirected(client.post("/ui/setup/admins", data={**form_of(read), "action": "next"},
                                          headers=ORIGIN), "/setup/finish")

            # “Finish”: the summary, then everything saved at once and a restart.
            summary = client.get(step)
            text = words(summary)
            assert summary.status_code == 200 and PUBLISHER in text and "typed during the setup" in text
            assert GROUP in text and "Jeanne Dupont" in text
            assert calls == [] and server.should_exit is False
            done = client.post("/ui/setup/finish", data=form_of(summary), headers=ORIGIN)
            assert done.status_code == 200, status_box(done)
            assert "Cisco UMB restarts to apply them" in text_of(done) and GROUP in text_of(done)
            assert f'{wizard_pages.SETUP_COOKIE}=""' in done.headers["set-cookie"]  # the setup session is over
            assert state.restart_requested and server.should_exit  # serve()'s restart: the server stops
            redirected(client.get("/ui/setup/cucm"), "/setup")
        # The lifespan ended (as the service stops): the database is closed, nothing kept in memory.

    servers = fake_uvicorn(monkeypatch, in_setup_mode)
    cfg = cli.effective_config(config)
    assert cli.serve(cfg) == RESTART_EXIT  # 75: systemd starts Cisco UMB again (RestartForceExitStatus=75)
    assert len(servers) == 1 and len(apps) == 1
    assert any(f"setup mode: CUCM is not set up yet ({', '.join(NEEDS)} set nowhere). Open {BASE}/setup with a code"
               in r.getMessage() for r in caplog.records)
    assert any("restarting: settings were changed on the config page" in r.getMessage() for r in caplog.records)

    # “Finish”: ONE set_settings call, with the password typed in the wizard.
    ((values, by, secrets),) = calls
    assert by == SETUP_BY and secrets == {cli.CUCM_PASSWORD: PASSWORD}
    assert values == {
        "cucm.publisher": PUBLISHER, "cucm.api_user": API_USER, "cucm.axl_version": "15.0", "cucm.ca_pem": None,
        "web.admin_groups": [GROUP], "web.admin_users": [],
    }
    assert set(values) == WIZARD_KEYS

    # ----- 5. started again by systemd: everything from the database ------------------------------
    cfg = cli.effective_config(config)
    assert cfg.cucm_set and cfg.cucm.publisher == PUBLISHER and cfg.cucm.api_user == API_USER
    assert cfg.cucm.ca_pem == "" and cfg.cucm.axl_version == "15.0"
    assert cfg.web.admin_groups == (GROUP,) and cfg.web.admin_users == ()
    assert cfg.web.admin_base_url == BASE and cfg.database.path == database  # still the file's
    assert {k for k, origin in cfg.origins.items() if origin == "database"} == WIZARD_KEYS - {"cucm.ca_pem"}
    assert all(cfg.origins[k] == "default" for k in (set(PAGE_SETTINGS) - WIZARD_KEYS) | {"cucm.ca_pem"})
    store = Store(database)
    try:
        assert cli.cucm_password_origin(cfg, store) == "database"
        assert cli.cucm_password(cfg, store) == PASSWORD  # the password typed in the wizard
        assert store.secret_info(cli.CUCM_PASSWORD)[1] == SETUP_BY
        assert cli.setup_needs(cfg, store) == []  # what serve() decides setup mode with: no
        assert not store.setup_code_valid() and not store.check_setup_code(code)  # used up
    finally:
        store.close()

    # ----- 6. the service in normal mode, and the config page --------------------------------------
    uds = FakeUds({ADMIN: ADMIN_PASSWORD, OUTSIDER: "secret"})
    axl_login = FakeAxlLogin()
    made = []

    def uds_client(host, *, verify):
        made.append(("uds", host))
        return uds

    def axl_login_client(host, *, version, verify):
        made.append(("axl login", host, version))
        return axl_login

    monkeypatch.setattr(cli, "UdsClient", uds_client)
    monkeypatch.setattr(cli, "AxlLogin", axl_login_client)
    before = len(cucm.requests)

    def in_normal_mode(server):
        state, admin = apps[-1]
        assert not state.setup_mode and state.axl is not None
        assert admin.uds is uds and admin.axl_login is axl_login
        # Nothing else reads CUCM for the pages: their images are cisco-apps' copies, served by Apache.
        assert made == [("uds", PUBLISHER), ("axl login", PUBLISHER, "15.0")]
        # The "admins" job's read (no job runs here: the app is served without its lifespan), with
        # Cisco UMB's account and the password from the database (the fake CUCM checks it).
        asyncio.run(state.load_admins())
        assert [a.userid for a in state.admins] == [ADMIN]
        sent = cucm.sent()[before:]
        assert sent and all(r == ("axl", "executeSQLQuery", API_USER, PUBLISHER) for r in sent)
        client = rec.client(server.config.app)
        redirected(client.get("/ui/admins"), "/login")  # the pages work now: no more setup mode
        redirected(client.get("/ui/"), "/login")  # Cisco UMB's address: its login page
        login = client.get("/ui/login")
        assert login.status_code == 200 and 'name="password"' in login.text
        refused = client.post("/ui/login", data={"username": OUTSIDER, "password": "secret"}, headers=ORIGIN)
        assert refused.status_code == 401 and uds.asked == []  # not in GROUP: CUCM is not even asked
        redirected(client.post("/ui/login", data={"username": ADMIN, "password": ADMIN_PASSWORD}, headers=ORIGIN),
                   "/about")  # as CUCM: its home page, “About”
        assert uds.asked == [ADMIN] and axl_login.calls == []
        about = client.get("/ui/about")
        assert about.status_code == 200 and "Cisco Unified Messaging Bridge" in words(about)
        assert client.get("/ui/admins").status_code == 200
        page = client.get("/ui/settings/cucm")
        assert page.status_code == 200, text_of(page)[:300]
        text = words(page)
        assert f'value="{PUBLISHER}"' in page.text and f'value="{API_USER}"' in page.text
        by = re.escape(SETUP_BY)
        for label in ("CUCM Publisher", "Cisco UMB AXL Account", "AXL Version"):
            assert re.search(re.escape(label) + rf" .*?Value: database \(set \S+ \S+ \S+ by {by}\)", text), label
        assert re.search(r"CUCM Certificate .*?Value: default", text)
        assert re.search(rf"Password: set in the database on \S+ \S+ \S+ by {by}", text)
        assert "Saved, not yet applied" not in text  # the running service has these values
        access = client.get("/ui/settings/access")
        assert access.status_code == 200 and GROUP in access.text
        assert re.search(r"Administration Groups .*?Value: database", words(access))
        # The setup code no longer opens the wizard.
        again = client.post("/ui/setup", data={"code": code}, headers=ORIGIN)
        assert again.status_code == 401 and wizard_pages.CODE_REFUSED in text_of(again)
        health = client.get("/health")
        assert health.json()["setup_mode"] is False

    servers = fake_uvicorn(monkeypatch, in_normal_mode)
    cfg = cli.effective_config(config)
    try:
        assert cli.serve(cfg) == 0  # no restart asked for
    finally:
        if len(apps) == 2:
            asyncio.run(apps[-1][0].aclose())
    assert len(servers) == 1 and len(apps) == 2

    # ----- 7. cisco-umb settings, and the installer run again -------------------------------------------
    status, out, err = rec.main("-c", str(config), "settings")
    assert status == 0 and not err, err
    assert out.startswith(f"Configuration file  {config}\n")
    assert "Origins: database = set on the config page" in out
    lines = {m.group(1): m.group(0) for m in re.finditer(r"^  ([a-z_]+\.[a-z_]+) .*$", out, re.M)}
    by = re.escape(SETUP_BY)
    for key in WIZARD_KEYS - {"cucm.ca_pem"}:
        assert re.search(rf"\s+database \(set on the config page \S+ by {by}\)$", lines[key]), lines[key]
    assert re.search(r'\["Cisco UMB Admins"\]\s+database', lines["web.admin_groups"])
    assert re.search(r'""\s+default$', lines["cucm.ca_pem"])
    assert f'"{BASE}"' in lines["web.admin_base_url"] and f'"{SOCKET}"' in lines["web.listen_socket"]
    assert re.search(rf"^  CUCM password\s+set on the config page \S+ by {by}$", out, re.M)
    assert "Setup mode: no, CUCM is set up: the service starts normally" in out
    assert "A setup code can still be used" not in out
    status, out, err = rec.main("-c", str(config), "setup-code", "--if-needed")
    assert status == 0 and "CUCM is set up: no setup code needed" in out and not CODE_RE.search(out)

    # ----- the passwords, nowhere; the code, only in setup-code's output ----------------------------------
    assert len(rec.responses) > 25 and len(rec.outputs) == 3
    secrets = (PASSWORD, ADMIN_PASSWORD)
    for response in rec.responses:
        shown = response.text + "".join(f"{k}: {v}\n" for k, v in response.headers.items())
        for secret in (*secrets, code, code.replace("-", "")):
            assert secret not in shown, response.request.url
    for index, output in enumerate(rec.outputs):
        assert not any(secret in output for secret in secrets), f"a password in command output {index}"
        if index:
            assert code not in output
    records = caplog.records
    assert records
    for record in records:
        text = logged_text(record)
        for secret in (*secrets, code, code.replace("-", "")):
            assert secret not in text, f"a secret in a {record.levelname} of {record.name}"

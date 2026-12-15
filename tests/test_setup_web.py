"""The setup wizard (/ui/setup): a new install set up from the config page, without any secret file.

Setup mode sends every config page to the wizard; a one-time code (store.new_setup_code, as
"cisco-umb setup-code" prints it) opens a setup session; CUCM's address, account and password
are tested live (a fresh AXL client, against a fake CUCM behind an httpx transport), the admin
groups read live; “Finish” saves everything in one call, uses the code up and restarts
Cisco UMB. A valid code also opens the wizard on a configured service (recovery). CUCM's
password and the code are never in a page or a log: every response and log record of these
tests is searched for them.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import logging
import re
import shutil
import ssl
import subprocess
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import escape

import httpx
import pytest
from defusedxml import ElementTree as ET
from starlette.testclient import TestClient

from ciscoumb import cli
from ciscoumb.cucm import soap
from ciscoumb.cucm.axl import AxlClient
from ciscoumb.server import State, create_app
from ciscoumb.store import Store
from ciscoumb.web import certs, cucmcheck, setup
from ciscoumb.web.sessions import API_USER_FAILURES, IDLE_SECONDS, SessionStore
from ciscoumb.web.views import COOKIE, AdminViews

BASE = "https://testserver/ui"
ORIGIN = {"Origin": "https://testserver"}
CLIENT_IP = "192.0.2.10"
PUBLISHER = "cucm-pub.example.test"
API_USER = "cisco-umb-api"
PASSWORD = "Axl-Pa55word!"  # CUCM's password for API_USER: never in a page or a log
OTHER_PASSWORD = "Wr0ng-Pa55word?"
SUPER = "Standard CCM Super Users"
ADMIN_ROWS = [{"mapid": "1", "userid": "axluser", "groupname": SUPER}]
END_ROWS = [{"mapid": "2", "userid": "bjones", "displayname": "Bob Jones", "groupname": SUPER}]

# Certificates made for these tests (openssl), without their keys: a self-signed one, as CUCM's
# Tomcat often is, and a leaf signed by a private CA. The TLS server below makes its own pair.
SELF_SIGNED = """-----BEGIN CERTIFICATE-----
MIICKTCCAc+gAwIBAgIUSdQhqhtxaXwcT2AmCJfFICyyqiIwCgYIKoZIzj0EAwIw
VDELMAkGA1UEBhMCRlIxEDAOBgNVBAoMB0V4YW1wbGUxEzARBgNVBAsMClRlbGVw
aG9uaWUxHjAcBgNVBAMMFWN1Y20tcHViLmV4YW1wbGUudGVzdDAeFw0yNjExMjMw
MTQzNTVaFw00NjExMTgwMTQzNTVaMFQxCzAJBgNVBAYTAkZSMRAwDgYDVQQKDAdF
eGFtcGxlMRMwEQYDVQQLDApUZWxlcGhvbmllMR4wHAYDVQQDDBVjdWNtLXB1Yi5l
eGFtcGxlLnRlc3QwWTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAAQTJCZLrpbQD01E
iQD8Jy89tTg4DEhb2m0oQ8paJ0DneJc+do+HX2+LQvandU7+uMk/eEL4/yHh7Xd5
+0W7u3/Eo38wfTAdBgNVHQ4EFgQUdwjvNkDHUd6BoTyGRbvVBrwmv+EwHwYDVR0j
BBgwFoAUdwjvNkDHUd6BoTyGRbvVBrwmv+EwKgYDVR0RBCMwIYIVY3VjbS1wdWIu
ZXhhbXBsZS50ZXN0gghjdWNtLXB1YjAPBgNVHRMBAf8EBTADAQH/MAoGCCqGSM49
BAMCA0gAMEUCIHg5zMBBqFd8ZxdR0XNNIiMRMLrgX6qOy7TkjZXQurg2AiEAlwhG
M28Ek3jYT05ADLrRpojLeKHdO434jU1UfR2Kau0=
-----END CERTIFICATE-----
"""
SELF_SIGNED_SHA256 = ("5E:3D:D8:AB:91:CE:1D:6A:82:1F:1D:97:78:E2:3A:60:FA:13:87:78:E4:03:4B:08:EA:DD:1E:7A:F6:0C:"
                      "63:D8")
CA = """-----BEGIN CERTIFICATE-----
MIIBrTCCAVOgAwIBAgIUJ+n8aCqKO+PcjHgy3tcdSwOg9GMwCgYIKoZIzj0EAwIw
LDEQMA4GA1UECgwHRXhhbXBsZTEYMBYGA1UEAwwPRXhhbXBsZSBSb290IENBMB4X
DTI2MTEyMzAxNDQwOVoXDTQ2MTExODAxNDQwOVowLDEQMA4GA1UECgwHRXhhbXBs
ZTEYMBYGA1UEAwwPRXhhbXBsZSBSb290IENBMFkwEwYHKoZIzj0CAQYIKoZIzj0D
AQcDQgAEr+haH57khKZ9ZwS/tkRuKLPMUWeAwKluYdllGRt27Jx7ySSdtC5kCAdy
QKAtHwx7HtwKAXAV7kdm2n/iqJ/6NaNTMFEwHQYDVR0OBBYEFPaIZSsMK7TolOt/
5Rdjq1fiHSBoMB8GA1UdIwQYMBaAFPaIZSsMK7TolOt/5Rdjq1fiHSBoMA8GA1Ud
EwEB/wQFMAMBAf8wCgYIKoZIzj0EAwIDSAAwRQIhAINE74tM+36HQST12Tdn4Uh3
EewX3JLZNpweNYfSSsJOAiAIk/I1gR8/Xjz6+XAvzj8NulLomVq5DwhJrJmIMVq6
dg==
-----END CERTIFICATE-----
"""
LEAF = """-----BEGIN CERTIFICATE-----
MIIBvTCCAWOgAwIBAgIUW2wICciQg3Q6TesiVG28A4KnroMwCgYIKoZIzj0EAwIw
LDEQMA4GA1UECgwHRXhhbXBsZTEYMBYGA1UEAwwPRXhhbXBsZSBSb290IENBMB4X
DTI2MTEyMzAxNDQwOVoXDTM2MTEyMDAxNDQwOVowIDEeMBwGA1UEAwwVY3VjbS1z
dWIuZXhhbXBsZS50ZXN0MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEua6CACnH
oo7N9HWxsBazUxdb+T+rGYVppT8HZI89ntLP8xp2Ds0Imz6AcM5py9EyomkZcVNt
G1k+CXHo6Cq+1aNvMG0wIAYDVR0RBBkwF4IVY3VjbS1zdWIuZXhhbXBsZS50ZXN0
MAkGA1UdEwQCMAAwHQYDVR0OBBYEFL3cgabNfEAwM2ZJ3oFPUisaGUaRMB8GA1Ud
IwQYMBaAFPaIZSsMK7TolOt/5Rdjq1fiHSBoMAoGCCqGSM49BAMCA0gAMEUCIQCh
+2iTQJv1FwYYxmShHAZQrmzYr/rg8ysMPIYq42HZ0gIgBtRSMXHOm3AKnbHp2c+Q
0zK4JP8O3ct6Ty0/jOLvtts=
-----END CERTIFICATE-----
"""
LEAF_SHA256 = "D6:58:CF:A0:94:E7:6E:C6:EF:05:13:2D:B4:1D:D1:8A:7E:A1:79:78:45:64:A7:3B:CC:F1:53:E9:B9:8A:C5:73"


def der(pem):
    return ssl.PEM_cert_to_DER_cert(pem)


# ----- a fake CUCM, behind the real AXL client ---------------------------------------------


class FakeCucm:
    """CUCM's AXL as an httpx transport: Basic auth checked, getCCMVersion and the admin queries.
    Every request is recorded (service, operation, user, host). `fail`: {"axl"|"sql": an HTTP
    status, or an exception}."""

    def __init__(self):
        self.accounts = {API_USER: PASSWORD}
        self.version = "15.0.1.12900(234)"
        self.app, self.end, self.groups = list(ADMIN_ROWS), list(END_ROWS), [SUPER, "Cisco UMB Admins"]
        self.requests = []
        self.queries = []
        self.fail = {}
        self.built = []  # the clients made: (kind, args, kwargs)

    def rows_for(self, query):
        """The admin queries' rows (as tests.test_admins.AdminAxl), for the groups the query names."""
        named = set(re.findall(r"'([^']*)'", query))
        if "FROM applicationuserdirgroupmap" in query:
            return [r for r in self.app if r["groupname"].lower() in named]
        if "FROM enduserdirgroupmap" in query:
            return [r for r in self.end if r["groupname"].lower() in named]
        if "FROM dirgroup" in query:
            return [{"pk": str(i), "groupname": g} for i, g in enumerate(self.groups) if g.lower() in named]
        if "FROM applicationuser" in query:
            return [{"pk": "9", "userid": r["userid"]} for r in self.app if r["userid"].lower() in named]
        if "FROM enduser" in query:
            return [{**r, "pk": "8"} for r in self.end if r["userid"].lower() in named]
        raise AssertionError(query)

    def _user(self, request):
        header = request.headers.get("authorization", "")
        if not header.startswith("Basic "):
            return None, False
        user, _, password = base64.b64decode(header[6:]).decode().partition(":")
        return user, self.accounts.get(user) == password

    def _answer(self, what, body):
        failure = self.fail.get(what)
        if isinstance(failure, Exception):
            raise failure
        if failure == "fault":  # as CUCM answers a request it refuses (HTTP 500)
            return httpx.Response(500, text='<?xml version="1.0"?><soapenv:Envelope xmlns:soapenv='
                                  '"http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body><soapenv:Fault>'
                                  "<faultcode>soapenv:Client</faultcode><faultstring>Refused by the fake CUCM"
                                  "</faultstring></soapenv:Fault></soapenv:Body></soapenv:Envelope>")
        if isinstance(failure, int):
            return httpx.Response(failure, text="refused")
        envelope = ('<?xml version="1.0"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
                    f'xmlns:ns="http://www.cisco.com/AXL/API/15.0"><soapenv:Body>{body}</soapenv:Body></soapenv:Envelope>')
        return httpx.Response(200, text=envelope)

    def handler(self, request):
        user, right = self._user(request)
        content = request.content.decode()
        if request.url.path == "/axl/":
            op = re.search(r"<ns:(\w+)>", content).group(1)
            self.requests.append(("axl", op, user, request.url.host))
            if self.fail.get("axl_auth") or not right:
                return httpx.Response(401, text="Unauthorized")
            if op == "getCCMVersion":
                return self._answer("axl", "<ns:getCCMVersionResponse><return><componentVersion><version>"
                                    f"{self.version}</version></componentVersion></return></ns:getCCMVersionResponse>")
            sql = ET.fromstring(content).find(".//sql").text
            self.queries.append(sql)
            rows = self.rows_for(sql)
            xml = "".join("<row>" + "".join(f"<{k}>{escape(str(v))}</{k}>" for k, v in r.items() if v is not None)
                          + "</row>" for r in rows)
            return self._answer("sql", f"<ns:executeSQLQueryResponse><return>{xml}</return></ns:executeSQLQueryResponse>")
        raise AssertionError(request.url)

    def install(self, monkeypatch):
        """Cisco UMB's live tests build their clients through this transport."""
        transport = httpx.MockTransport(self.handler)

        def axl(*args, **kwargs):
            self.built.append(("axl", args, kwargs))
            return AxlClient(*args, transport=transport, retry_delay=0, **kwargs)

        monkeypatch.setattr(cucmcheck, "AxlClient", axl)
        return self

    def sent(self, service=None):
        return [r for r in self.requests if service is None or r[0] == service]


# ----- the service in setup mode, and its config page -----------------------------------------


def bootstrap(tmp_path, cucm=False):
    """The bootstrap file as the installer writes it; with `cucm`, CUCM's address and account set
    on the config page (in the database), else none (setup mode)."""
    path = tmp_path / "config.toml"
    path.write_text(f"""
[web]
admin_base_url = "{BASE}"
listen_socket = "/run/cisco-umb/http.sock"
[database]
path = "{(tmp_path / 'cisco-umb.db').as_posix()}"
""", encoding="utf-8")
    if cucm:
        store = Store(tmp_path / "cisco-umb.db")
        try:
            store.set_settings({"cucm.publisher": PUBLISHER, "cucm.api_user": API_USER}, by="bjones")
        finally:
            store.close()
    return path


def text_of(response):
    return re.sub(r"\s+", " ", html.unescape(response.text))


def words(response):
    """A page's text as it reads (no tags)."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(response.text)))


def status_box(response):
    text = text_of(response)
    start = text.index("<legend>Status</legend>")
    return text[start:text.index("</fieldset>", start)]


def under_a_field(response, message):
    return re.search(r'<ul class="problems"><li>[^<]*' + re.escape(message), text_of(response)) is not None


def make_service(tmp_path, monkeypatch, caplog, *, setup_mode=True, cucm=False, secrets=()):
    """Cisco UMB started on the bootstrap file (setup mode unless told otherwise), its config page,
    a fake CUCM, and a client that keeps every response (searched for `secrets` at the end)."""
    caplog.set_level(logging.DEBUG)
    path = bootstrap(tmp_path, cucm=cucm)
    cfg = cli.effective_config(path)
    store = Store(cfg.database.path)
    state = State(cfg, store=store, setup_mode=setup_mode)
    restarts = []
    state.on_restart = lambda: restarts.append(True)  # as serve(): stops the server, exits with 75
    slept = []

    async def no_wait(seconds):
        slept.append(seconds)

    admin = AdminViews(state, None, None, sleep=no_wait)
    client = TestClient(create_app(state, run_jobs=False, admin=admin), base_url="https://testserver",
                        headers={"X-Cisco-Umb-Https": "1", "X-Forwarded-For": CLIENT_IP}, follow_redirects=False)
    seen = []
    real = client.request

    def request(*args, **kwargs):
        response = real(*args, **kwargs)
        seen.append(response)
        return response

    monkeypatch.setattr(client, "request", request)
    cucm_fake = FakeCucm().install(monkeypatch)
    return SimpleNamespace(client=client, state=state, store=store, admin=admin, path=path, cucm=cucm_fake,
                           restarts=restarts, seen=seen, slept=slept, secrets=list(secrets))


def nothing_leaked(t, caplog):
    secrets = [PASSWORD, OTHER_PASSWORD, *t.secrets]
    assert t.seen
    for response in t.seen:
        shown = response.text + "".join(f"{k}: {v}\n" for k, v in response.headers.items())
        for secret in secrets:
            assert secret not in shown, response.request.url
            assert secret.replace("-", "") not in shown or len(secret) < 12, response.request.url
    records = [r for when in ("setup", "call", "teardown") for r in caplog.get_records(when)]
    assert records
    for record in records:
        logged = record.getMessage() + repr(record.args) + (record.exc_text or "")
        assert not any(s in logged for s in secrets), f"a secret in a {record.levelname} of {record.name}"


@pytest.fixture
def fresh(tmp_path, monkeypatch, caplog):
    """A new install in setup mode, with a setup code (never shown again, never logged)."""
    t = make_service(tmp_path, monkeypatch, caplog)
    t.code = t.store.new_setup_code()
    t.secrets.append(t.code)
    yield t
    nothing_leaked(t, caplog)
    t.store.close()


def type_code(t, code=None, ip=CLIENT_IP):
    return t.client.post("/ui/setup", data={"code": t.code if code is None else code},
                         headers={**ORIGIN, "X-Forwarded-For": ip})


def setup_session(t):
    (session,) = t.admin.setup_sessions._sessions.values()
    return session


def post(t, path, **data):
    session = setup_session(t)
    fields = {"csrf": session.csrf, "form": session.new_form(), **data}
    return t.client.post(path, data=fields, headers=ORIGIN)


@pytest.fixture
def configured(tmp_path, monkeypatch, caplog):
    """Cisco UMB, configured (its settings and CUCM's password in the database), whose admins
    cannot log in any more: a setup code opens the wizard, from the current values."""
    path_store = Store(tmp_path / "cisco-umb.db")
    path_store.set_settings({"web.admin_groups": [SUPER, "Cisco UMB Admins"], "web.admin_users": ["bjones"]},
                            by="bjones", secrets={"cucm_password": PASSWORD})
    path_store.close()
    t = make_service(tmp_path, monkeypatch, caplog, setup_mode=False, cucm=True)
    t.code = t.store.new_setup_code()
    t.secrets.append(t.code)
    yield t
    nothing_leaked(t, caplog)
    t.store.close()


# ----- the wizard's steps, as a browser fills them -------------------------------------------------


def cucm_form(**changes):
    return {"cucm-publisher": PUBLISHER, "cucm-api-user": API_USER, "password": PASSWORD, "cucm-axl-version": "15.0",
            "cucm-ca-pem": "", "action": "next", **changes}


def through_cucm(t):
    assert type_code(t).status_code == 303
    response = post(t, "/ui/setup/cucm", **cucm_form())
    assert response.status_code == 303 and response.headers["location"] == BASE + "/setup/admins", text_of(response)


def through_admins(t):
    through_cucm(t)
    response = post(t, "/ui/setup/admins", **{"web-admin-groups": SUPER, "web-admin-users": "", "action": "next"})
    assert response.status_code == 303 and response.headers["location"] == BASE + "/setup/finish", text_of(response)


# ----- setup mode ----------------------------------------------------------------------------------


def test_setup_mode_sends_every_config_page_to_the_wizard(fresh):
    client = fresh.client
    for path in ("/ui/", "/ui/login", "/ui/admins", "/ui/settings/cucm", "/ui/settings/access", "/ui/about",
                 "/ui/go?to=ccmadmin"):
        response = client.get(path)
        assert response.status_code == 303 and response.headers["location"] == BASE + "/setup", path
    for path in ("/ui/login", "/ui/logout", "/ui/settings/restart", "/ui/settings/cucm/save"):
        response = client.post(path, data={"username": "axluser", "password": "x"}, headers=ORIGIN)
        assert response.status_code == 303 and response.headers["location"] == BASE + "/setup", path
    assert client.get("/ui/static/cisco-umb.css").status_code == 200
    assert client.get("/ui/", headers={"X-Cisco-Umb-Https": ""}).status_code == 403  # HTTPS only, as every page
    page = client.get("/ui/setup")
    assert page.status_code == 200 and 'name="code"' in page.text
    assert '<nav class="menubar"' not in page.text and "Logout" not in page.text  # nobody is logged in
    assert "sudo -u cisco-umb cisco-umb setup-code" in text_of(page)
    # The code's note says what the wizard does: valid an hour, the last code only, wrong codes
    # limited per address (never "after 5 wrong codes, it is no longer valid").
    assert ("It works for one hour, until the end of the setup; only the last code printed works. After 3 wrong codes "
            "from one address, wait 30 minutes.") in words(page)
    assert "no longer valid (the command gives a new one)" not in words(page)
    assert "1. Code > 2. CUCM > 3. Administrators > 4. Finish" in words(page)
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "form-action 'self';" in page.headers["content-security-policy"]  # no CUCM to go to yet
    assert client.get("/ui/setup", headers={"X-Cisco-Umb-Https": ""}).status_code == 403
    assert fresh.state.health()["setup_mode"] is True


# ----- step “Code” -------------------------------------------------------------------------------


def test_a_right_code_opens_a_setup_session_and_a_wrong_one_does_not(fresh, caplog):
    wrong = type_code(fresh, "abcd-efgh-ijkm-npqr")
    assert wrong.status_code == 401 and setup.CODE_REFUSED in text_of(wrong)
    assert setup.SETUP_COOKIE not in wrong.headers.get("set-cookie", "")
    assert 'value="abcd' not in wrong.text  # the code typed is never shown again
    assert fresh.slept and abs(sum(fresh.slept) - 1.5) < 0.5  # answered as late as a refused login
    right = type_code(fresh, fresh.code.upper().replace("-", " "))  # case, spaces and dashes do not matter
    assert right.status_code == 303 and right.headers["location"] == BASE + "/setup/cucm"
    cookie = right.headers["set-cookie"]
    assert cookie.startswith(f"{setup.SETUP_COOKIE}=") and "Secure" in cookie and "HttpOnly" in cookie
    assert "SameSite=strict" in cookie and "Path=/;" in cookie and COOKIE + "=" not in cookie
    assert setup.SETUP_COOKIE == "__Host-cisco-umb-setup"
    page = fresh.client.get("/ui/setup/cucm")
    assert page.status_code == 200 and 'name="cucm-publisher"' in page.text
    assert "Quit Setup" in text_of(page) and fresh.store.setup_code_valid()  # valid until “Finish”
    assert fresh.client.get("/ui/setup").headers["location"] == BASE + "/setup/cucm"  # where the wizard is
    assert any("setup wizard was opened from 192.0.2.10" in r.getMessage() for r in caplog.records)
    assert fresh.admin.sessions._sessions == {}  # never an admin session


def test_a_code_needs_the_right_origin_and_https(fresh):
    assert fresh.client.post("/ui/setup", data={"code": fresh.code},
                             headers={"Origin": "https://evil.example"}).status_code == 403
    assert fresh.client.post("/ui/setup", data={"code": fresh.code},
                             headers={**ORIGIN, "Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert fresh.client.post("/ui/setup", data={"code": fresh.code},
                             headers={**ORIGIN, "X-Cisco-Umb-Https": ""}).status_code == 403
    assert fresh.admin._wizard is None
    assert type_code(fresh, "").status_code == 400


def test_wrong_codes_are_throttled_per_address_and_never_kill_the_code(fresh):
    for _ in range(setup.CODE_FAILURES):
        assert type_code(fresh, "wrong-code").status_code == 401
    blocked = type_code(fresh)  # even the right code: this address waits
    assert blocked.status_code == 429 and "Too many wrong codes from this address" in text_of(blocked)
    assert fresh.store.setup_code_valid()
    assert type_code(fresh, ip="192.0.2.77").status_code == 303  # another address may still use it
    fresh.store.use_setup_code()
    code = fresh.store.new_setup_code()
    fresh.secrets.append(code)
    for n in range(10):  # from many addresses: the code survives (nobody can end it by typing wrong ones)
        assert type_code(fresh, "wrong-code", ip=f"198.51.100.{n}").status_code == 401
    assert fresh.store.setup_code_valid() and type_code(fresh, code, ip="198.51.100.200").status_code == 303


def test_wrong_codes_from_others_never_end_an_open_wizard(fresh):
    """Second security review: wrong codes from 2 addresses used to end the
    admin's wizard in progress (the code's tries were shared by everyone)."""
    assert type_code(fresh).status_code == 303  # the admin's wizard is open
    others = TestClient(fresh.client.app, base_url="https://testserver", follow_redirects=False,
                        headers={"X-Cisco-Umb-Https": "1"})
    for n in range(6):
        response = others.post("/ui/setup", data={"code": "aaaa-aaaa-aaaa-aaaa"},
                               headers={**ORIGIN, "X-Forwarded-For": f"203.0.113.{n % 2 + 1}"})
        assert response.status_code in (401, 429)
    still = fresh.client.get("/ui/setup/cucm")
    assert still.status_code == 200 and fresh.admin._wizard is not None


def test_an_expired_or_replaced_code_ends_the_setup_session(fresh):
    assert type_code(fresh).status_code == 303
    code = fresh.store.new_setup_code()  # "cisco-umb setup-code" run again: the old one stops working
    fresh.secrets.append(code)
    ended = fresh.client.get("/ui/setup/cucm")
    assert ended.status_code == 303 and ended.headers["location"] == BASE + "/setup?ended=1"
    assert f'{setup.SETUP_COOKIE}=""' in ended.headers["set-cookie"] and fresh.admin._wizard is None
    page = fresh.client.get("/ui/setup?ended=1")
    assert setup.SETUP_ENDED in text_of(page)
    assert type_code(fresh, code).status_code == 303
    fresh.store.new_setup_code(seconds=-1)
    assert fresh.client.get("/ui/setup/admins").headers["location"] == BASE + "/setup?ended=1"


def test_the_setup_session_ends_after_30_minutes_idle(fresh):
    now = [1000.0]
    fresh.admin.setup_sessions = SessionStore(clock=lambda: now[0])
    assert type_code(fresh).status_code == 303
    now[0] += IDLE_SECONDS - 5
    assert fresh.client.get("/ui/setup/cucm").status_code == 200
    now[0] += IDLE_SECONDS + 1
    assert fresh.client.get("/ui/setup/cucm").headers["location"] == BASE + "/setup?ended=1"


def test_a_code_typed_again_replaces_the_previous_wizard(fresh):
    assert type_code(fresh).status_code == 303
    first = setup_session(fresh)
    other = TestClient(fresh.client.app, base_url="https://testserver",
                       headers={"X-Cisco-Umb-Https": "1", "X-Forwarded-For": "192.0.2.20"}, follow_redirects=False)
    assert other.post("/ui/setup", data={"code": fresh.code}, headers=ORIGIN).status_code == 303
    assert first.id not in fresh.admin.setup_sessions._sessions  # one wizard at a time
    assert fresh.client.get("/ui/setup/cucm").headers["location"] == BASE + "/setup?ended=1"


def test_wizard_forms_need_their_tokens(fresh):
    assert type_code(fresh).status_code == 303
    session = setup_session(fresh)
    data = cucm_form()
    assert fresh.client.post("/ui/setup/cucm", data={**data, "csrf": "nope", "form": session.new_form()},
                             headers=ORIGIN).status_code == 403
    assert fresh.client.post("/ui/setup/cucm", data={**data, "csrf": session.csrf, "form": session.new_form()},
                             headers={"Origin": "https://evil.example"}).status_code == 403
    resent = fresh.client.post("/ui/setup/cucm", data={**data, "csrf": session.csrf, "form": "used"}, headers=ORIGIN)
    assert resent.status_code == 303 and resent.headers["location"] == BASE + "/setup/cucm"
    assert fresh.cucm.requests == []  # nothing was tested
    forged = TestClient(fresh.client.app, base_url="https://testserver", follow_redirects=False,
                        headers={"X-Cisco-Umb-Https": "1", "Cookie": f"{setup.SETUP_COOKIE}={session.id}x"})
    assert forged.post("/ui/setup/cucm", data=data, headers=ORIGIN).headers["location"] == BASE + "/setup?ended=1"


def test_steps_cannot_be_skipped(fresh):
    assert type_code(fresh).status_code == 303
    for path in ("/ui/setup/admins", "/ui/setup/finish"):
        assert fresh.client.get(path).headers["location"] == BASE + "/setup/cucm", path
    assert fresh.client.get("/ui/setup/admins", follow_redirects=True).status_code == 200
    assert post(fresh, "/ui/setup/finish").headers["location"] == BASE + "/setup/cucm"
    assert fresh.store.settings() == {}


def test_quit_ends_the_wizard_without_saving(fresh):
    assert type_code(fresh).status_code == 303
    response = post(fresh, "/ui/setup/quit")
    assert response.status_code == 303 and fresh.admin._wizard is None
    assert fresh.client.get("/ui/setup/cucm").headers["location"].startswith(BASE + "/setup")
    assert fresh.store.settings() == {} and fresh.store.setup_code_valid()


# ----- step “CUCM” -------------------------------------------------------------------------------


def test_the_cucm_step_refuses_values_that_cannot_work_without_asking_cucm(fresh):
    assert type_code(fresh).status_code == 303
    response = post(fresh, "/ui/setup/cucm", **cucm_form(password=""))  # no password anywhere yet
    assert response.status_code == 400 and under_a_field(response, setup.PASSWORD_MISSING)
    for changes, field, message in (
        ({"cucm-publisher": ""}, "cucm.publisher", "Type the publisher's name (FQDN) or IP address"),
        ({"cucm-publisher": "https://cucm.example.test/"}, "cucm.publisher", "without https://, port or path"),
        ({"cucm-api-user": "phone:dir"}, "cucm.api_user", "Type the user ID of a CUCM application user"),
        ({"cucm-axl-version": "15"}, "cucm.axl_version", "The AXL version is written like 15.0"),
        ({"cucm-ca-pem": "not a certificate"}, "cucm.ca_pem", "Paste one or more certificates in PEM format"),
        ({"cucm-ca-pem": "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"}, "cucm.ca_pem",
         "is not a readable PEM certificate"),
    ):
        response = post(fresh, "/ui/setup/cucm", **cucm_form(**changes))
        assert response.status_code == 400 and under_a_field(response, message), (field, status_box(response))
        assert "Nothing was kept." in status_box(response)
        assert 'type="password"' in response.text and PASSWORD not in response.text
    assert fresh.cucm.requests == [] and fresh.admin._wizard.cucm is None


def test_the_cucm_step_tests_axl_live_with_its_own_guard(fresh, caplog):
    assert type_code(fresh).status_code == 303
    tested = post(fresh, "/ui/setup/cucm", **cucm_form(action="test", **{"cucm-ca-pem": CA}))
    assert tested.status_code == 200, status_box(tested)
    assert f"Connection to CUCM successful: {PUBLISHER} answers AXL (CUCM 15.0.1.12900(234))." in status_box(tested)
    assert "RisPort70" not in text_of(tested)
    assert fresh.cucm.sent() == [("axl", "getCCMVersion", API_USER, PUBLISHER)]
    ((kind, axl_args, axl_kw),) = fresh.cucm.built  # one client, nothing else is asked
    assert kind == "axl" and isinstance(axl_kw["guard"], soap.AuthGuard) and axl_kw["version"] == "15.0"
    assert isinstance(axl_kw["verify"], ssl.SSLContext)
    assert [c["subject"] for c in axl_kw["verify"].get_ca_certs()] == [((("organizationName", "Example"),),
                                                                        (("commonName", "Example Root CA"),))]
    assert fresh.store.settings() == {} and fresh.store.secret("cucm_password") is None  # nothing saved
    assert fresh.admin._wizard.cucm["cucm.publisher"] == PUBLISHER
    assert any("CUCM test by setup (192.0.2.10)" in r.getMessage() and "ok (CUCM" in r.getMessage()
               for r in caplog.records)
    assert "leave the field empty to use it" in text_of(tested)  # the password typed is kept, never shown
    following = post(fresh, "/ui/setup/cucm", **cucm_form(password="", **{"cucm-ca-pem": CA}))
    assert following.headers["location"] == BASE + "/setup/admins"
    assert len(fresh.cucm.sent("axl")) == 2  # tested again with the kept password
    assert fresh.cucm.built[0][2]["guard"] is not fresh.cucm.built[1][2]["guard"]  # a guard per test
    assert "Connection to CUCM successful" in status_box(fresh.client.get("/ui/setup/admins"))


@pytest.mark.parametrize("fail, field, message", [
    ({"axl": 403}, "cucm.api_user", "give the account the roles “Standard AXL API Users”"),
    ({"axl": httpx.ConnectError("[Errno 11001] getaddrinfo failed")}, "cucm.publisher",
     f"Cisco UMB cannot reach {PUBLISHER} on port 8443"),
    ({"axl": httpx.ConnectTimeout("timed out")}, "cucm.publisher", "does not answer on port 8443 (timeout)"),
    ({"axl": httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate "
                                "(_ssl.c:1032)")}, "cucm.ca_pem", "is not recognized (self-signed certificate)"),
    ({"axl": httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: Hostname mismatch, "
                                "certificate is not valid for 'cucm-pub.example.test'. (_ssl.c:1032)")},
     "cucm.publisher", "is not issued for this name"),
    ({"axl": "fault"}, "cucm.axl_version", "is the AXL version 15.0 CUCM's"),
])
def test_a_failed_test_keeps_nothing_and_says_why(fresh, fail, field, message):
    assert type_code(fresh).status_code == 303
    fresh.cucm.fail = fail
    response = post(fresh, "/ui/setup/cucm", **cucm_form())
    assert response.status_code == 400 and message in status_box(response), status_box(response)
    assert "Nothing was kept." in status_box(response)
    assert under_a_field(response, message)
    assert fresh.admin._wizard.cucm is None and fresh.store.settings() == {}
    assert fresh.admin.throttle.wait(API_USER, CLIENT_IP, limit=API_USER_FAILURES) == 0  # not a refused password


def test_a_refused_password_is_counted_and_cisco_umb_stops_before_cucm_locks_the_account(fresh):
    assert type_code(fresh).status_code == 303
    for _ in range(API_USER_FAILURES):
        response = post(fresh, "/ui/setup/cucm", **cucm_form(password=OTHER_PASSWORD))
        assert response.status_code == 400 and "CUCM refuses the account cisco-umb-api or its password" in \
            status_box(response)
        assert under_a_field(response, "CUCM refuses the account")
    assert len(fresh.cucm.sent()) == API_USER_FAILURES  # one request each: the guard sends nothing more
    assert fresh.admin._wizard.password is None  # a refused password is not kept
    blocked = post(fresh, "/ui/setup/cucm", **cucm_form())  # even the right password
    assert blocked.status_code == 429 and "Too many refused passwords for the account cisco-umb-api" in \
        status_box(blocked)
    assert len(fresh.cucm.sent()) == API_USER_FAILURES
    assert [r[0] for r in fresh.store.login_failures(0)] == [API_USER]  # kept across a restart, as logins'


def test_the_certificate_presented_by_cucm_is_shown_and_put_in_the_field(fresh, monkeypatch):
    asked = []

    async def presented(host, port=8443, timeout=10):
        asked.append((host, port))
        return [certs.describe(der(LEAF)), certs.describe(der(CA))]

    monkeypatch.setattr(certs, "presented_chain", presented)
    assert type_code(fresh).status_code == 303
    response = post(fresh, "/ui/setup/cucm", **cucm_form(action="fetch"))
    assert response.status_code == 200 and asked == [(PUBLISHER, 8443)]
    text = text_of(response)
    assert LEAF_SHA256 in text and "CN=cucm-sub.example.test" in text and "O=Example, CN=Example Root CA" in text
    assert "Names: cucm-sub.example.test" in text and "(certificate authority)" in text
    assert f"Certificates Presented by {PUBLISHER} (Not Yet Trusted)" in words(response)
    assert ("Compare the SHA-256 fingerprint of the first line below with the one Cisco Unified OS "
            "Administration") in text
    field = re.search(r'<textarea id="cucm-ca-pem"[^>]*>(.*?)</textarea>', response.text, re.S).group(1)
    # CUCM's own certificate only (the one compared), in the field: not tested, not saved
    assert field.count("-----BEGIN CERTIFICATE-----") == 1
    assert fresh.cucm.requests == [] and fresh.admin._wizard.cucm is None
    assert "leave the field empty to use it" in text  # the password typed is kept for this account only
    following = post(fresh, "/ui/setup/cucm", **cucm_form(password="", **{"cucm-ca-pem": html.unescape(field)}))
    assert following.headers["location"] == BASE + "/setup/admins"
    verify = fresh.cucm.built[0][2]["verify"]
    # Only CUCM's own certificate is trusted (not the CA it sent): one certificate, and no CA.
    assert verify.cert_store_stats()["x509"] == 1 and verify.get_ca_certs() == []
    assert verify.verify_flags & getattr(ssl, "VERIFY_X509_PARTIAL_CHAIN", 0)  # trusted as itself
    # The kept password only goes where it was typed for.
    moved = post(fresh, "/ui/setup/cucm", **cucm_form(password="", **{"cucm-publisher": "cucm-other.example.test"}))
    assert moved.status_code == 400 and under_a_field(moved, setup.PASSWORD_MISSING)
    assert all(r[3] == PUBLISHER for r in fresh.cucm.requests)


def test_a_certificate_that_cannot_be_read_says_why(fresh, monkeypatch):
    async def presented(host, port=8443, timeout=10):
        raise certs.CertError(f"cannot connect to {host}:8443: Connection refused")

    monkeypatch.setattr(certs, "presented_chain", presented)
    assert type_code(fresh).status_code == 303
    response = post(fresh, "/ui/setup/cucm", **cucm_form(action="fetch"))
    assert response.status_code == 502 and "Cisco UMB cannot read the certificate of cucm-pub.example.test" in \
        status_box(response)
    bad = post(fresh, "/ui/setup/cucm", **cucm_form(action="fetch", **{"cucm-publisher": "x/y"}))
    assert bad.status_code == 400 and under_a_field(bad, "without https://, port or path")


def test_a_slow_cucm_does_not_hold_the_page_past_the_proxy(fresh, monkeypatch):
    from ciscoumb.web import views

    monkeypatch.setattr(views, "REFRESH_WAIT_SECONDS", 0.2)

    async def slow(*args, **kwargs):
        await asyncio.sleep(1)
        return cucmcheck.CheckResult(True, "ok", version="15", authenticated=True)

    monkeypatch.setattr(cucmcheck, "run_check", slow)
    assert type_code(fresh).status_code == 303
    response = post(fresh, "/ui/setup/cucm", **cucm_form())
    assert response.status_code == 503 and cucmcheck.CHECK_SLOW in status_box(response)
    assert fresh.admin._wizard.cucm is None


# ----- step “Administrators” --------------------------------------------------------------------


def test_the_admins_step_reads_who_can_log_in_and_refuses_nobody(fresh):
    through_cucm(fresh)
    page = fresh.client.get("/ui/setup/admins")
    assert page.status_code == 200 and SUPER in page.text  # the default group, as Cisco UMB's default
    read = post(fresh, "/ui/setup/admins", **{"web-admin-groups": f"{SUPER}\nNo Such Group", "web-admin-users": "",
                                              "action": "read"})
    assert read.status_code == 200, status_box(read)
    text = text_of(read)
    assert "2 accounts will be able to log in to the configuration site." in text
    assert "axluser" in text and "Bob Jones" in text and "Application User" in text
    assert "CUCM has no access control group “No Such Group”" in text
    sql = [r for r in fresh.cucm.requests if r[1] == "executeSQLQuery"]
    assert sql and all(r[2] == API_USER for r in sql)  # read with the account just tested
    nobody = post(fresh, "/ui/setup/admins", **{"web-admin-groups": "Empty Group", "web-admin-users": "",
                                                "action": "next"})
    assert nobody.status_code == 400 and setup.NOBODY in status_box(nobody)
    empty = post(fresh, "/ui/setup/admins", **{"web-admin-groups": "", "web-admin-users": "", "action": "next"})
    assert empty.status_code == 400 and under_a_field(empty, "nobody could log in")
    bad = post(fresh, "/ui/setup/admins", **{"web-admin-groups": "it's", "web-admin-users": "", "action": "next"})
    assert bad.status_code == 400 and under_a_field(bad, "without quotation marks")
    fresh.cucm.fail = {"sql": "fault"}
    failed = post(fresh, "/ui/setup/admins", **{"web-admin-groups": SUPER, "web-admin-users": "", "action": "next"})
    assert failed.status_code == 400 and "refuses its reading of the groups" in status_box(failed)
    fresh.cucm.fail = {}
    ok = post(fresh, "/ui/setup/admins", **{"web-admin-groups": SUPER, "web-admin-users": "bjones", "action": "next"})
    assert ok.headers["location"] == BASE + "/setup/finish"
    assert fresh.admin._wizard.access == {"web.admin_groups": [SUPER], "web.admin_users": ["bjones"]}
    assert fresh.store.settings() == {}


def test_another_cucm_account_reads_the_admins_again(fresh):
    through_admins(fresh)
    fresh.cucm.accounts["other-api"] = OTHER_PASSWORD
    changed = post(fresh, "/ui/setup/cucm", **cucm_form(password=OTHER_PASSWORD, **{"cucm-api-user": "other-api"}))
    assert changed.headers["location"] == BASE + "/setup/admins"
    assert fresh.admin._wizard.access is None  # who is an admin is read again with this account
    assert fresh.client.get("/ui/setup/finish").headers["location"] == BASE + "/setup/admins"


# ----- “Finish” --------------------------------------------------------------------------------


def test_finish_saves_everything_at_once_uses_the_code_up_and_restarts(fresh, monkeypatch, caplog):
    through_admins(fresh)
    summary = fresh.client.get("/ui/setup/finish")
    text = words(summary)
    assert summary.status_code == 200 and PUBLISHER in text and "typed during the setup" in text
    assert "axluser" in text and "CUCM Certificate: the system's certificate authorities" in text
    assert f"Administration Groups: {SUPER}" in text
    calls = []
    real = fresh.store.set_settings

    def set_settings(values, by=None, secrets=None):
        calls.append((dict(values), by, dict(secrets or {})))
        return real(values, by, secrets)

    monkeypatch.setattr(fresh.store, "set_settings", set_settings)
    done = post(fresh, "/ui/setup/finish")
    assert done.status_code == 200, status_box(done)
    ((values, by, secrets),) = calls  # ONE call: everything, or nothing
    assert by == "setup (192.0.2.10)" and secrets == {"cucm_password": PASSWORD}
    assert values == {
        "cucm.publisher": PUBLISHER, "cucm.api_user": API_USER, "cucm.axl_version": "15.0", "cucm.ca_pem": None,
        "web.admin_groups": [SUPER], "web.admin_users": [],
    }
    assert not fresh.store.setup_code_valid() and fresh.restarts == [True]
    text = text_of(done)
    assert "Cisco UMB restarts to apply them" in text and "log in" in text and SUPER in text
    assert f'{setup.SETUP_COOKIE}=""' in done.headers["set-cookie"] and fresh.admin._wizard is None
    assert fresh.client.get("/ui/setup/cucm").headers["location"] == BASE + "/setup"  # the session is over
    assert type_code(fresh).status_code == 401  # the code is used up
    # Started again by systemd: CUCM is set up (database), out of setup mode.
    cfg = cli.effective_config(fresh.path)
    assert cfg.cucm_set and cfg.origins["cucm.publisher"] == "database"
    assert cli.cucm_password_origin(cfg, fresh.store) == "database" and cfg.web.admin_groups == (SUPER,)
    assert cli.setup_needs(cfg, fresh.store) == []
    assert fresh.store.setting_info()["cucm.publisher"][1] == "setup (192.0.2.10)"
    assert any("setup finished from 192.0.2.10" in r.getMessage() for r in caplog.records)


def test_finish_counts_the_certificates_pasted(fresh):
    assert type_code(fresh).status_code == 303
    assert post(fresh, "/ui/setup/cucm", **cucm_form(**{"cucm-ca-pem": CA})).status_code == 303
    assert post(fresh, "/ui/setup/admins", **{"web-admin-groups": SUPER, "web-admin-users": "", "action": "next"}
                ).status_code == 303
    assert "CUCM Certificate: 1 certificate pasted" in words(fresh.client.get("/ui/setup/finish"))
    assert post(fresh, "/ui/setup/finish").status_code == 200
    assert fresh.store.settings()["cucm.ca_pem"] == CA.strip()


def test_finish_without_a_restart_says_how_to_restart(fresh):
    fresh.state.on_restart = None  # nothing can restart Cisco UMB here
    through_admins(fresh)
    done = post(fresh, "/ui/setup/finish")
    assert done.status_code == 200 and "systemctl restart cisco-umb" in text_of(done)
    assert fresh.store.settings()["cucm.publisher"] == PUBLISHER


def test_finish_saves_nothing_when_the_database_refuses(fresh, monkeypatch):
    through_admins(fresh)

    def refuse(*args, **kwargs):
        raise sqlite3_error()

    monkeypatch.setattr(fresh.store, "set_settings", refuse)
    response = post(fresh, "/ui/setup/finish")
    assert response.status_code == 500 and "nothing was saved" in status_box(response)
    assert fresh.store.setup_code_valid() and fresh.restarts == []  # “Finish” may be tried again


def sqlite3_error():
    import sqlite3

    return sqlite3.OperationalError("database is locked")


def test_finish_checks_the_whole_configuration_again(fresh):
    through_admins(fresh)
    fresh.store.set_settings({"web.admin_refresh_seconds": 1000})  # set meanwhile, out of range
    response = post(fresh, "/ui/setup/finish")
    assert response.status_code == 400 and "The complete configuration is refused" in status_box(response)
    assert "web.admin_refresh_seconds must be at most 300" in status_box(response)
    assert "cucm.publisher" not in fresh.store.settings() and fresh.store.setup_code_valid()


# ----- recovery: the wizard on a configured service -------------------------------------------------


def test_a_code_opens_the_wizard_on_a_configured_service_from_the_current_values(configured):
    t = configured
    assert t.client.get("/ui/admins").headers["location"] == BASE + "/login"  # not setup mode: the pages work
    assert "cisco-umb setup-code" in text_of(t.client.get("/ui/login"))  # the way back in, said on the login page
    assert type_code(t).status_code == 303
    assert t.client.get("/ui/admins").headers["location"] == BASE + "/login"  # a setup session is no admin session
    page = t.client.get("/ui/setup/cucm")
    assert f'value="{PUBLISHER}"' in page.text and f'value="{API_USER}"' in page.text
    assert "A password is already set in the database for this account and this publisher" in text_of(page)
    kept = post(t, "/ui/setup/cucm", **cucm_form(password=""))  # the stored one, for the same account and host
    assert kept.headers["location"] == BASE + "/setup/admins"
    assert t.cucm.sent()[0] == ("axl", "getCCMVersion", API_USER, PUBLISHER)
    moved = post(t, "/ui/setup/cucm", **cucm_form(password="", **{"cucm-publisher": "cucm-new.example.test"}))
    assert moved.status_code == 400 and under_a_field(moved, "type the password again")
    assert all(r[3] == PUBLISHER for r in t.cucm.requests)  # never sent to the new host
    assert post(t, "/ui/setup/cucm", **cucm_form(password="")).headers["location"] == BASE + "/setup/admins"
    admins = t.client.get("/ui/setup/admins")
    groups = re.search(r'<textarea id="web-admin-groups"[^>]*>(.*?)</textarea>', admins.text, re.S).group(1)
    users = re.search(r'<textarea id="web-admin-users"[^>]*>(.*?)</textarea>', admins.text, re.S).group(1)
    assert groups.split("\n") == [SUPER, "Cisco UMB Admins"] and users == "bjones"  # the current values
    assert post(t, "/ui/setup/admins", **{"web-admin-groups": SUPER, "web-admin-users": "", "action": "next"}
                ).headers["location"] == BASE + "/setup/finish"
    assert "the one already set in the database" in text_of(t.client.get("/ui/setup/finish"))
    before = t.store.secret_info("cucm_password")
    done = post(t, "/ui/setup/finish")
    assert done.status_code == 200 and t.restarts == [True]
    assert t.store.secret_info("cucm_password") == before  # not typed: the stored password is not rewritten
    assert t.store.settings()["web.admin_groups"] == [SUPER] and t.store.settings()["web.admin_users"] == []
    assert t.store.settings()["cucm.publisher"] == PUBLISHER


# ----- the certificate chain, read without trusting it --------------------------------------------


def test_certificates_are_described_as_cucms_page_shows_them():
    leaf = certs.describe(der(LEAF))
    assert leaf.subject == "CN=cucm-sub.example.test" and leaf.issuer == "O=Example, CN=Example Root CA"
    assert leaf.names == ("cucm-sub.example.test",) and not leaf.ca and not leaf.self_signed
    assert leaf.not_before == "2026-11-23T01:44:09+00:00" and leaf.not_after == "2036-11-20T01:44:09+00:00"
    assert leaf.sha256 == LEAF_SHA256 and not leaf.expired
    own = certs.describe(der(SELF_SIGNED))
    assert own.self_signed and own.ca and own.sha256 == SELF_SIGNED_SHA256
    assert own.subject == "C=FR, O=Example, OU=Telephonie, CN=cucm-pub.example.test"
    assert own.names == ("cucm-pub.example.test", "cucm-pub")
    broken = certs.describe(b"\x30\x03\x02\x01\x01")
    assert not broken.readable and broken.subject == "?" and len(broken.sha256) == 95
    pem = certs.chain_pem([leaf, certs.describe(der(CA))])
    # Only the certificate the admin compared (CUCM's own, the first) is trusted: another one a
    # server sends is not checked to sign it, and could be someone else's.
    assert pem.count("-----BEGIN CERTIFICATE-----") == 1 and pem == leaf.pem.strip() + "\n"
    ssl.create_default_context(cadata=pem)  # loads as the CA certificate of CUCM's settings


def self_signed_pair(folder: Path) -> tuple[Path, Path]:
    """A self-signed certificate with SELF_SIGNED's subject and names, and its key, made by openssl in
    FOLDER: the repository keeps no key, not even a throwaway one."""
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("no openssl here")
    cert, key = folder / "cert.pem", folder / "key.pem"
    made = subprocess.run([openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                           "-nodes", "-days", "1", "-keyout", str(key), "-out", str(cert),
                           "-subj", "/C=FR/O=Example/OU=Telephonie/CN=cucm-pub.example.test",
                           "-addext", "subjectAltName=DNS:cucm-pub.example.test,DNS:cucm-pub"],
                          capture_output=True, text=True, timeout=120)
    if made.returncode != 0:
        pytest.skip(f"openssl cannot make a certificate here: {made.stderr.strip()[:200]}")
    return cert, key


def test_the_chain_is_read_from_a_tls_server_without_trusting_it(tmp_path):
    """A local TLS server (127.0.0.1) with a self-signed certificate: Cisco UMB reads it, untrusted."""
    cert_file, key_file = self_signed_pair(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_file, key_file)

    async def go():
        async def serve(reader, writer):
            try:
                await reader.read(100)
            except (ConnectionError, ssl.SSLError):
                pass
            writer.close()

        server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
        port = server.sockets[0].getsockname()[1]
        try:
            chain = await certs.presented_chain("127.0.0.1", port, timeout=5)
            with pytest.raises(certs.CertError, match="cannot connect"):
                await certs.presented_chain("127.0.0.1", 1, timeout=5)
        finally:
            server.close()
        return chain

    (cert,) = asyncio.run(go())
    sent = hashlib.sha256(der(cert_file.read_text(encoding="ascii"))).digest()
    assert cert.sha256 == ":".join(f"{byte:02X}" for byte in sent) and cert.self_signed
    assert cert.subject == "C=FR, O=Example, OU=Telephonie, CN=cucm-pub.example.test"
    assert cert.names == ("cucm-pub.example.test", "cucm-pub")


def test_names_only_typed_on_the_login_page_never_block_the_wizards_test(configured):
    """Second security review: two wrong logins typed as the API account's name
    (nothing sent to CUCM) used to block the recovery wizard's live test for 30 minutes."""
    from ciscoumb.cucm.admins import Admins

    t = configured
    t.state.admins = Admins({})  # recovery: CUCM readable, nobody useful in the admin list
    outsider = TestClient(t.client.app, base_url="https://testserver", follow_redirects=False,
                          headers={"X-Cisco-Umb-Https": "1", "X-Forwarded-For": "203.0.113.9"})
    for _ in range(3):
        assert outsider.post("/ui/login", data={"username": API_USER, "password": "x"},
                             headers=ORIGIN).status_code in (401, 429)
    assert t.cucm.requests == []  # nothing reached CUCM
    assert type_code(t).status_code == 303
    tested = post(t, "/ui/setup/cucm", **cucm_form())
    assert tested.status_code == 303 and t.cucm.requests  # tested live: not blocked


def test_a_newly_typed_password_is_tested_again_before_finish_can_save_it(fresh):
    """Second security review: a password typed after a good test, with a
    certificate fetch or a form error, could reach “Finish” untested."""
    assert type_code(fresh).status_code == 303
    assert post(fresh, "/ui/setup/cucm", **cucm_form()).status_code == 303  # tested: on to “Administrators”
    assert fresh.admin._wizard.cucm is not None
    # Back on “CUCM”: another password, with a field in error (nothing tested this time).
    post(fresh, "/ui/setup/cucm", **cucm_form(password="another-password", **{"cucm-axl-version": "x"}))
    assert fresh.admin._wizard.cucm is None  # the next steps need a live test with it again
    assert fresh.client.get("/ui/setup/admins").headers.get("location", "").endswith("/setup/cucm")

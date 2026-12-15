"""The config page (admins only): login through CUCM, sessions, CSRF."""

import asyncio
import dataclasses
import html
import re

import httpx
import pytest
from starlette.testclient import TestClient

from ciscoumb import config
from ciscoumb.cucm.admins import admins_from_rows
from ciscoumb.cucm.logins import ACCEPTED, REFUSED, LoginResult
from ciscoumb.cucm.uds import UdsClient, UdsError, UdsNoAccess, UdsUser, basic_auth_header, valid_userid
from ciscoumb.server import State, create_app
from ciscoumb.store import Store
from ciscoumb.web import sessions as sessions_module
from ciscoumb.web.sessions import LoginThrottle, SessionStore
from ciscoumb.web.views import COOKIE, MAX_UPLOAD, AdminViews
from tests.test_cli import EXAMPLE, EXAMPLE_SETTINGS

BASE = "https://testserver/ui"
ORIGIN = {"Origin": "https://testserver"}


def make_state(tmp_path, socket=False):
    """Cisco UMB's state, from the example file and the tests' config page settings, without
    clients: its database in `tmp_path`, listening on the socket (Apache's way in) or on TCP."""
    cfg = config.load(EXAMPLE, EXAMPLE_SETTINGS)
    cfg = dataclasses.replace(cfg, web=dataclasses.replace(cfg.web, listen_socket="/run/cisco-umb/http.sock" if socket else ""))
    return State(cfg, store=Store(tmp_path / "db"))


class FakeUds:
    def __init__(self, users=None, error=None):
        self.users = users or {"bjones": "secret"}
        self.error = error
        self.calls = 0
        self.asked = []
        self.delay = 0.0

    async def authenticate(self, userid, password):
        self.calls += 1
        self.asked.append(userid)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error == "no-access":
            raise UdsNoAccess(userid)
        if self.error == "unreachable":
            raise UdsError("no connection", delivered=False)
        if self.error:
            raise UdsError(self.error)  # e.g. a timeout after the request was sent
        if self.users.get(userid) == password:
            return UdsUser(userid, "Bob Jones")
        return None


class FakeAxlLogin:
    """Checks application users' passwords as CUCM's AXL would."""

    def __init__(self, passwords=None):
        self.passwords = passwords or {"axluser": "axl-secret"}
        self.calls = []
        self.outcome = None  # force an outcome (e.g. NO_ROLE)
        self.error = None

    async def check(self, userid, password):
        self.calls.append(userid)
        if self.error is not None:
            raise self.error
        if self.outcome is not None:
            return LoginResult(self.outcome)
        return LoginResult(ACCEPTED, "15.0.1") if self.passwords.get(userid) == password else LoginResult(REFUSED)


SUPER = "Standard CCM Super Users"
ADMIN_APP = [{"userid": "axluser", "groupname": SUPER}]
ADMIN_END = [{"userid": "bjones", "displayname": "Bob Jones", "groupname": SUPER}]


def set_admins(state, app=ADMIN_APP, end=ADMIN_END):
    """The admin list as Cisco UMB would have read it from CUCM a moment ago."""
    state.admins = admins_from_rows(app, end)


def make_admin(state, uds=None, axl=None):
    slept = []

    async def no_wait(seconds):
        slept.append(seconds)

    admin = AdminViews(state, uds or FakeUds(), axl or FakeAxlLogin(), sleep=no_wait)
    admin.slept = slept
    return admin


@pytest.fixture
def web(tmp_path):
    state = make_state(tmp_path, socket=True)
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, admin_base_url=BASE))
    set_admins(state)
    uds = FakeUds()
    admin = make_admin(state, uds)
    client = TestClient(
        create_app(state, run_jobs=False, admin=admin),
        base_url="https://testserver",
        headers={"X-Cisco-Umb-Https": "1"},
        follow_redirects=False,
    )
    yield client, state, uds, admin
    state.store.close()


def login(client, user="bjones", password="secret"):
    return client.post("/ui/login", data={"username": user, "password": password}, headers=ORIGIN)


def csrf_of(admin):
    (session,) = admin.sessions._sessions.values()
    return session.csrf


IDLE_SCRIPT_TAG = re.compile(r'<script src="https://testserver/ui/static/idle\.js\?v=[0-9a-f]{12}" defer></script>')


def no_inline_script(text):
    """The CSP allows one script, the inactivity box's, by its address (tests/test_inactivity.py):
    a page holds no other script, and nothing inline."""
    return "<script" not in IDLE_SCRIPT_TAG.sub("", text, count=1)


def new_form(admin):
    """A single-use form token, as a rendered page would carry."""
    (session,) = admin.sessions._sessions.values()
    return session.new_form()


def post(client, admin, path, token=None, **data):
    fields = {"csrf": csrf_of(admin), "form": token or new_form(admin), **data}
    return client.post(path, data=fields, headers=ORIGIN)


def page(client, path):
    """A page's status and text, unescaped, with its white space as one space (as it reads)."""
    response = client.get(path)
    return response.status_code, re.sub(r"\s+", " ", html.unescape(response.text))


def menu_of(text):
    return text[text.index('<nav class="menubar"'): text.index("</nav>")]


def test_plain_http_is_refused(web):
    client, *_ = web
    assert client.get("/ui/login", headers={"X-Cisco-Umb-Https": ""}).status_code == 403


def test_https_header_is_trusted_only_from_the_socket_or_a_proxy(tmp_path):
    state = make_state(tmp_path, socket=False)
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, admin_base_url=BASE))
    app = create_app(state, run_jobs=False, admin=AdminViews(state, FakeUds()))
    headers = {"X-Cisco-Umb-Https": "1"}
    outsider = TestClient(app, base_url="https://testserver", client=("192.0.2.9", 5000))
    assert outsider.get("/ui/login", headers=headers).status_code == 403
    proxy = TestClient(app, base_url="https://testserver", client=("127.0.0.1", 5000))
    assert proxy.get("/ui/login", headers=headers).status_code == 200
    state.store.close()


def test_login_and_session_cookie(web):
    client, _, uds, _ = web
    page = client.get("/ui/login")
    assert page.status_code == 200 and 'name="password"' in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["cache-control"] == "no-store"

    refused = login(client, password="wrong")
    assert refused.status_code == 401 and "Wrong username or password" in refused.text
    assert COOKIE not in refused.cookies

    ok = login(client)
    assert ok.status_code == 303 and ok.headers["location"] == BASE + "/about"  # CUCM's home page
    cookie = ok.headers["set-cookie"]
    assert COOKIE in cookie and "Secure" in cookie and "HttpOnly" in cookie
    assert "SameSite=strict" in cookie and "Path=/;" in cookie and cookie.startswith("__Host-cisco-umb=")

    home = client.get("/ui/about")
    assert home.status_code == 200 and "<b>Bob Jones</b>" in home.text
    assert uds.calls == 2


def test_login_from_another_site_is_refused(web):
    client, _, uds, _ = web
    response = client.post(
        "/ui/login", data={"username": "bjones", "password": "secret"}, headers={"Origin": "https://evil.example"}
    )
    assert response.status_code == 403 and uds.calls == 0


def test_failed_logins_are_throttled_before_ad_lockout(web):
    client, _, uds, _ = web
    for _ in range(sessions_module.USER_FAILURES):
        assert login(client, password="wrong").status_code == 401
    blocked = login(client)  # even the right password: CUCM is not asked again
    assert blocked.status_code == 429
    assert uds.calls == sessions_module.USER_FAILURES


def test_login_domain_is_added(web):
    client, state, uds, _ = web
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, login_domain="example.net"))
    set_admins(state, end=[{"userid": "bjones@example.net", "groupname": SUPER}])
    uds.users = {"bjones@example.net": "secret"}
    assert login(client).status_code == 303
    assert uds.asked == ["bjones@example.net"]


def test_cucm_unreachable_is_not_counted_as_a_failure(web):
    client, _, uds, admin = web
    uds.error = "unreachable"
    for _ in range(5):
        assert login(client).status_code == 503
    assert admin.throttle.wait("bjones", "testclient") == 0


def test_cucm_timeout_counts_as_a_failure(web):
    """The password reached CUCM, which may still check it against AD."""
    client, _, uds, _ = web
    uds.error = "read timeout"
    for _ in range(sessions_module.USER_FAILURES):
        assert login(client).status_code == 503
    assert login(client).status_code == 429
    assert uds.calls == sessions_module.USER_FAILURES


def test_pages_need_a_session(web):
    client, *_ = web
    response = client.get("/ui/admins")
    assert response.status_code == 303 and response.headers["location"] == BASE + "/login"


def test_forms_need_csrf_and_same_origin(web):
    client, state, _, admin = web
    login(client)
    csrf = csrf_of(admin)
    for path in ("/ui/settings/access/save", "/ui/settings/cucm/save", "/ui/settings/restart"):
        assert client.post(path, data={"web.timezone": "UTC"}, headers=ORIGIN).status_code == 403
        assert client.post(path, data={"csrf": "nope", "web.timezone": "UTC"}, headers=ORIGIN).status_code == 403
        other = client.post(path, data={"csrf": csrf, "web.timezone": "UTC"}, headers={"Origin": "https://evil.example"})
        assert other.status_code == 403
    assert state.store.settings() == {} and not state.restart_requested


def test_too_large_forms_are_refused(web):
    client, *_ = web
    login(client)
    for path in ("/ui/settings/cucm/save", "/ui/settings/access/save"):
        response = client.post(
            path,
            content=b"x",
            headers={**ORIGIN, "Content-Length": str(MAX_UPLOAD + 1), "Content-Type": "multipart/form-data; boundary=x"},
        )
        assert response.status_code == 413


def test_logout_ends_the_session(web):
    client, _, _, admin = web
    login(client)
    csrf = csrf_of(admin)
    assert client.post("/ui/logout", data={"csrf": csrf}, headers=ORIGIN).status_code == 303
    assert client.get("/ui/admins").status_code == 303
    assert admin.sessions._sessions == {}


def test_css_is_served(web):
    client, *_ = web
    response = client.get("/ui/static/cisco-umb.css")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/css")
    # Pages name the stylesheet with its version: a new one is not hidden by the browser's copy.
    page = client.get("/ui/login").text
    href = page.split('rel="stylesheet" href="', 1)[1].split('"', 1)[0]
    assert href.startswith(f"{BASE}/static/cisco-umb.css?v=") and len(href.rsplit("=", 1)[1]) == 12
    assert client.get(href.removeprefix("https://testserver")).content == response.content
    # CUCM's favicon, served from Cisco UMB like its other images.
    assert f'<link rel="icon" href="{BASE}/static/cucm/favicon.ico">' in page


def test_sessions_expire():
    now = [0.0]
    store = SessionStore(clock=lambda: now[0])
    session = store.create("bjones", "G")
    now[0] += sessions_module.IDLE_SECONDS - 1
    assert store.get(session.id) is session
    now[0] += sessions_module.IDLE_SECONDS + 1
    assert store.get(session.id) is None


def test_throttle_counts_like_ad():
    """Failures add up until QUIET_SECONDS pass without one, as AD's counter does,
    so slow guessing (one try every 5 minutes) cannot keep adding failures."""
    now = [0.0]
    throttle = LoginThrottle(clock=lambda: now[0])
    tried = 0
    for _ in range(8):  # one attempt every 5 minutes, from minute 0 to minute 35
        if throttle.wait("dupont", "10.0.0.1") == 0:
            throttle.failed("Dupont", "10.0.0.1")
            tried += 1
        now[0] += 5 * 60
    assert tried == sessions_module.USER_FAILURES  # minutes 0, 5 and 10; then blocked until minute 40
    last = 10 * 60  # the third failure
    assert throttle.wait("dupont", "10.0.0.9") == pytest.approx(last + sessions_module.QUIET_SECONDS - now[0])
    now[0] = last + sessions_module.QUIET_SECONDS + 1
    assert throttle.wait("dupont", "10.0.0.9") == 0
    throttle.failed("dupont", "10.0.0.9")  # the count started again
    assert throttle.wait("dupont", "10.0.0.9") == 0


def test_address_limit_counts_checks_in_progress():
    throttle = LoginThrottle(clock=lambda: 0.0)
    for i in range(sessions_module.IP_FAILURES - 1):
        throttle.failed(f"user{i}", "10.0.0.1")
    assert throttle.wait("someone", "10.0.0.1") == 0
    throttle.start("10.0.0.1")
    assert throttle.wait("someone", "10.0.0.1") > 0
    throttle.finish("10.0.0.1")
    assert throttle.wait("someone", "10.0.0.1") == 0


def test_admin_url_must_be_https(tmp_path):
    path = tmp_path / "c.toml"
    path.write_text('[web]\nadmin_base_url = "http://h/umb"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError, match="https"):
        config.load(path)
    assert config.load(EXAMPLE).web.admin_base_url == "https://svc.example.net/umb"


# ----- the UDS client ---------------------------------------------------------

USER_XML = b"""<?xml version="1.0" encoding="UTF-8"?><user uri="x" version="15.0.1"><id>1</id>
<userName>{name}</userName><firstName>Bob</firstName><lastName>Jones</lastName></user>"""


def uds_with(handler):
    return UdsClient("cucm.test", transport=httpx.MockTransport(handler))


def test_uds_accepts_and_refuses():
    seen = []

    def handler(request):
        seen.append((request.url.raw_path, request.headers.get("authorization", ""), request.headers.get("cookie")))
        if request.headers["authorization"] == basic_auth_header("b@example.net", "pw"):
            return httpx.Response(
                200, content=USER_XML.replace(b"{name}", b"b@example.net"), headers={"Set-Cookie": "JSESSIONID=abc"}
            )
        return httpx.Response(401)

    uds = uds_with(handler)
    user = asyncio.run(uds.authenticate("b@example.net", "pw"))
    assert user == UdsUser("b@example.net", "Bob Jones")
    assert asyncio.run(uds.authenticate("b@example.net", "bad")) is None
    assert seen[0][0] == b"/cucm-uds/user/b@example.net"  # "@" as is
    assert seen[1][2] is None  # the first login's session cookie is never sent again
    assert asyncio.run(uds.authenticate("", "pw")) is None and len(seen) == 2


def test_uds_answer_for_another_user_or_error():
    other = uds_with(lambda r: httpx.Response(200, content=USER_XML.replace(b"{name}", b"someone.else")))
    with pytest.raises(UdsError, match="different user"):
        asyncio.run(other.authenticate("b@example.net", "pw"))
    broken = uds_with(lambda r: httpx.Response(500))
    with pytest.raises(UdsError):
        asyncio.run(broken.authenticate("b@example.net", "pw"))


def test_forms_need_an_origin(web):
    client, _, uds, _ = web
    no_origin = client.post("/ui/login", data={"username": "bjones", "password": "secret"})
    assert no_origin.status_code == 403
    cross = client.post(
        "/ui/login",
        data={"username": "bjones", "password": "secret"},
        headers={**ORIGIN, "Sec-Fetch-Site": "cross-site"},
    )
    assert cross.status_code == 403 and uds.calls == 0
    same = client.post(
        "/ui/login",
        data={"username": "bjones", "password": "secret"},
        headers={**ORIGIN, "Sec-Fetch-Site": "same-origin"},
    )
    assert same.status_code == 303


def test_user_id_is_sent_in_cucm_spelling(web):
    client, _, uds, _ = web
    assert login(client, user="BJones").status_code == 303
    assert uds.asked == ["bjones"]  # the owner's spelling in CUCM


def test_missing_role_is_refused_like_a_wrong_password_and_counted(web):
    """Only "accepted" opens a session; the page does not say why (it would tell who is an admin)."""
    client, _, uds, admin = web
    uds.error = "no-access"
    for _ in range(sessions_module.USER_FAILURES):
        response = login(client)
        assert response.status_code == 401 and "Wrong username or password, or account not authorized" in html.unescape(response.text)
    assert login(client).status_code == 429 and uds.calls == sessions_module.USER_FAILURES


def test_user_ids_uds_cannot_take():
    assert valid_userid("b@example.net")
    for bad in ("", "a/b", "a:b", "a\\b", "a\nb", "x" * 300):
        assert not valid_userid(bad)


def test_basic_auth_is_latin1_when_possible():
    import base64

    assert base64.b64decode(basic_auth_header("léa", "été")[6:]) == "léa:été".encode("iso-8859-1")
    assert base64.b64decode(basic_auth_header("léa", "€uro")[6:]) == "léa:€uro".encode("utf-8")


def test_uds_403_means_no_access():
    uds = uds_with(lambda r: httpx.Response(403))
    with pytest.raises(UdsNoAccess):
        asyncio.run(uds.authenticate("b@example.net", "pw"))


def test_parallel_logins_from_one_address_are_limited(web):
    """Many logins at once from one address (user IDs that are not admins): none reaches CUCM,
    and the address is throttled after IP_FAILURES."""
    _, state, uds, admin = web
    uds.delay = 0.05
    app = create_app(state, run_jobs=False, admin=admin)

    async def burst():
        transport = httpx.ASGITransport(app=app, client=("203.0.113.7", 5000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            return await asyncio.gather(
                *(
                    client.post(
                        "/ui/login",
                        data={"username": f"user{i}", "password": "Not-A-Real-Pw1!"},
                        headers={**ORIGIN, "X-Cisco-Umb-Https": "1", "X-Forwarded-For": "203.0.113.7"},
                    )
                    for i in range(40)
                )
            )

    responses = asyncio.run(burst())
    assert uds.calls == 0 and admin.axl_login.calls == []
    assert sum(r.status_code == 401 for r in responses) == sessions_module.IP_FAILURES
    assert sum(r.status_code == 429 for r in responses) == 40 - sessions_module.IP_FAILURES


def test_parallel_admin_logins_from_one_address_are_limited(web):
    """Two admins' checks at most in progress per address."""
    _, state, uds, admin = web
    set_admins(state, end=[{"userid": f"user{i}", "groupname": SUPER} for i in range(10)])
    uds.delay = 0.05
    app = create_app(state, run_jobs=False, admin=admin)

    async def burst():
        transport = httpx.ASGITransport(app=app, client=("203.0.113.7", 5000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            return await asyncio.gather(
                *(
                    client.post(
                        "/ui/login",
                        data={"username": f"user{i}", "password": "Not-A-Real-Pw1!"},
                        headers={**ORIGIN, "X-Cisco-Umb-Https": "1", "X-Forwarded-For": "203.0.113.7"},
                    )
                    for i in range(10)
                )
            )

    responses = asyncio.run(burst())
    assert uds.calls <= sessions_module.MAX_PENDING_PER_IP
    assert sum(r.status_code == 429 for r in responses) >= 10 - sessions_module.MAX_PENDING_PER_IP


def test_double_click_gets_a_wait_message_not_a_lockout(web):
    _, state, uds, admin = web
    uds.delay = 0.1
    app = create_app(state, run_jobs=False, admin=admin)

    async def twice():
        transport = httpx.ASGITransport(app=app, client=("10.9.9.9", 5000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:
            post = lambda: client.post(  # noqa: E731
                "/ui/login",
                data={"username": "bjones", "password": "secret"},
                headers={**ORIGIN, "X-Cisco-Umb-Https": "1", "X-Forwarded-For": "10.9.9.9"},
            )
            return await asyncio.gather(post(), post())

    first, second = asyncio.run(twice())
    assert first.status_code == 303
    assert second.status_code == 429 and "already in progress" in second.text


def test_crafted_form_values_are_refused_not_crashing(web):
    client, state, _, admin = web
    login(client)
    assert client.post("/ui/settings/access/save", data={"csrf": "é", "web.timezone": "UTC"},
                       headers=ORIGIN).status_code == 403
    assert client.post("/ui/logout", data={"csrf": "é"}, headers=ORIGIN).status_code == 403
    for bad in ("n12", "settings_nope", "settings_", "²"):
        assert client.get("/ui/go", params={"to": bad}).headers["location"] == BASE + "/about"  # unknown: home
    assert state.store.settings() == {} and admin.sessions._sessions


def test_origin_is_normalized():
    from ciscoumb.web.views import public_origin

    assert public_origin("https://Voicemail.Example.NET:443/x") == "https://voicemail.example.net"
    assert public_origin("https://svc.example.net:8443") == "https://svc.example.net:8443"


def test_no_trailing_slash_redirects(web):
    client, *_ = web
    response = client.get("/ui/login/")
    assert response.status_code == 404  # never a redirect to the backend's own address


def test_what_starlette_answers_itself_has_the_security_headers_too(web):
    client, *_ = web
    login(client)
    for path in ("/ui/nothing", "/ui/login/", "/ui/static/other.css", "/nothing"):
        response = client.get(path)
        assert response.status_code == 404 and response.text == "Not Found", path
        assert response.headers["x-content-type-options"] == "nosniff", path
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"], path
        assert response.headers["cache-control"] == "no-store", path
    response = client.get("/ui/session/keepalive")
    assert response.status_code == 405 and response.headers["allow"] == "POST"
    assert response.headers["x-frame-options"] == "DENY"


def test_logout_does_not_clear_the_whole_domain(web):
    client, _, _, admin = web
    login(client)
    response = client.post("/ui/logout", data={"csrf": csrf_of(admin)}, headers=ORIGIN)
    assert "clear-site-data" not in response.headers


def test_ipv6_clients_count_per_64(tmp_path):
    state = make_state(tmp_path, socket=True)
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, admin_base_url=BASE))
    admin = AdminViews(state, FakeUds())

    class R:
        client = None

        def __init__(self, ip):
            from starlette.datastructures import Headers

            self.headers = Headers({"x-forwarded-for": ip})

    assert admin._ip(R("2001:db8:a:b::1")) == admin._ip(R("2001:db8:a:b:ffff::9")) == "2001:db8:a:b::/64"
    assert admin._ip(R("192.0.2.7")) == "192.0.2.7"
    state.store.close()


def test_a_check_sent_before_the_quiet_period_ends_continues_the_streak():
    now = [0.0]
    throttle = LoginThrottle(clock=lambda: now[0])
    throttle.failed("dupont", "10.0.0.1")
    throttle.failed("dupont", "10.0.0.1")
    now[0] = sessions_module.QUIET_SECONDS - 0.1
    started = throttle.now()  # sent just before the end of the quiet period...
    now[0] = sessions_module.QUIET_SECONDS + 0.3  # ...answered just after
    throttle.failed("dupont", "10.0.0.1", started=started)
    assert throttle.wait("dupont", "10.0.0.2") > 0  # 3 failures in one streak, as AD counted them


def test_overall_limit_on_checks_in_progress():
    throttle = LoginThrottle(clock=lambda: 0.0)
    for i in range(sessions_module.MAX_PENDING_TOTAL):
        throttle.start(f"10.0.0.{i}")
    assert throttle.busy("10.9.9.9")
    throttle.finish("10.0.0.0")
    assert not throttle.busy("10.9.9.9")


def test_admin_url_checks():
    from ciscoumb.config import ConfigError, _admin_url

    _admin_url("https://svc.example.net/umb")
    _admin_url("https://svc.example.net:8443")
    for bad in ("https://host:99999/x", "https://host:abc", "https://exemple-é.fr", "https://user@host/x"):
        with pytest.raises(ConfigError):
            _admin_url(bad)


# ----- Cisco UMB's address, CUCM's images, navigation, header, menus, toolbar ------------------------


def test_cisco_umbs_address_opens_the_login_page_then_about(web):
    """web.admin_base_url (/umb/ -> /ui/) is Cisco UMB's login page, as CUCM's administration's address
    leads to its home page through its login page; the host's root page, https://<host>/, is cisco-apps':
    Cisco UMB has no "Installed Applications" page of its own."""
    client, *_ = web
    for path in ("/ui/", "/ui"):
        response = client.get(path)
        assert response.status_code == 303 and response.headers["location"] == f"{BASE}/login", path
        assert response.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert client.get(path, headers={"X-Cisco-Umb-Https": ""}).status_code == 403, path  # HTTPS only
    assert client.get("/ui/login").status_code == 200
    login(client)
    assert client.get("/ui/").headers["location"] == f"{BASE}/login"
    assert client.get("/ui/login").headers["location"] == f"{BASE}/about"  # logged in: the home page
    assert "Installed Applications" not in client.get("/ui/about").text


def test_cisco_umb_serves_no_cucm_image_apache_does(web):
    """The pages name CUCM's images under <web.admin_base_url>/static/cucm/, which Apache serves from
    cisco-apps' folder (deploy/apache/cisco-umb-ssl.conf): Cisco UMB itself has no such route, and
    never asks CUCM for them."""
    client, _, _, admin = web
    login(client)
    page = client.get("/ui/about").text
    assert f'<link rel="icon" href="{BASE}/static/cucm/favicon.ico">' in page
    for path in ("/ui/static/cucm/Save24.gif", "/ui/static/cucm/favicon.ico", "/ui/static/cucm/ciscologo.gif"):
        assert client.get(path).status_code == 404, path
    assert not [route.path for route in admin.routes() if "/cucm/{" in route.path and "static" in route.path]
    assert not hasattr(admin, "theme")


def test_navigation_go_has_fixed_targets(web):
    client, state, *_ = web
    ccmadmin = client.get("/ui/go?to=ccmadmin")
    assert ccmadmin.status_code == 303
    assert ccmadmin.headers["location"] == f"https://{state.cfg.cucm.publisher}:8443/ccmadmin/"
    # Browsers check the menu's form redirect against form-action: CUCM's origin, and only it, is allowed.
    csp = ccmadmin.headers["content-security-policy"]
    assert f"form-action 'self' https://{state.cfg.cucm.publisher}:8443;" in csp
    assert client.get("/ui/go?to=settings_cucm").headers["location"] == f"{BASE}/settings/cucm"
    assert client.get("/ui/go?to=settings_access").headers["location"] == f"{BASE}/settings/access"
    # "Navigation" > Cisco Unified Messaging Bridge > Go: the home page, as CUCM's; anything else too,
    # Cisco PDM's own targets included.
    for target in ("home", "about", "selfcare", "lines", "shared", "servers", "https://evil.example",
                   "//evil.example", ""):
        assert client.get("/ui/go", params={"to": target}).headers["location"] == f"{BASE}/about"
    assert client.get("/ui/go?to=admins").headers["location"] == f"{BASE}/admins"
    assert client.get("/ui/go?to=ccmadmin", headers={"X-Cisco-Umb-Https": ""}).status_code == 403


def test_the_header_names_cisco_umb_and_cucm_only(web):
    """As CUCM's header: the product's name, and a "Navigation" menu of exactly two
    applications, itself and CUCM's administration (no Unity Connection: Cisco PDM lists only
    itself and CUCM). With a session: the user, About and Logout."""
    client, *_ = web
    login(client)
    _, text = page(client, "/ui/about")
    assert '<div class="hdr-title" role="heading" aria-level="1">Cisco Unified Messaging Bridge</div>' in text
    assert '<div class="hdr-subtitle">For Cisco Unified Communications Solutions</div>' in text
    jump = text[text.index('<select id="appNav" name="to">'):]
    jump = jump[:jump.index("</select>")]
    assert re.findall(r'<option value="(\w+)"[^>]*>([^<]+)</option>', jump) == [
        ("home", "Cisco Unified Messaging Bridge"), ("ccmadmin", "Cisco Unified CM Administration")]
    user = text[text.index('<div class="hdr-user">'):text.index("</header>")]
    assert re.findall(r"<b>([^<]+)</b>|>(About|Logout)<", user) == [("Bob Jones", ""), ("", "About"),
                                                                    ("", "Logout")]


def test_the_menus_are_system_then_help(web):
    """CUCM's order: System first, Help last; each item a noun that opens its page."""
    client, *_ = web
    login(client)
    _, text = page(client, "/ui/admins")
    menu = menu_of(text)
    assert re.findall(r'<span class="navbutton"[^>]*>(\w+)<', menu) == ["System", "Help"]
    assert re.findall(r'<a href="([^"]+)"[^>]*>([^<]+)</a>', menu) == [
        (f"{BASE}/admins", "Administrators"),
        (f"{BASE}/settings/cucm", "CUCM Settings"),
        (f"{BASE}/settings/access", "Configuration Site Access"),
        (f"{BASE}/help/", "Contents"),
        (f"{BASE}/help/administrators", "This Page"),
        (f"{BASE}/about", "About"),
    ]
    assert menu.count('target="HelpSystem"') == 2


def test_pages_have_no_inline_style(web):
    """The Content-Security-Policy (style-src 'self') would block inline styles, and allows one
    script only, the inactivity box's, by its address (tests/test_inactivity.py)."""
    client, *_ = web
    text = client.get("/ui/login").text
    assert " style=" not in text and "<script" not in text
    login(client)
    for path in ("/ui/admins", "/ui/about"):
        text = client.get(path).text
        assert " style=" not in text and no_inline_script(text) and IDLE_SCRIPT_TAG.search(text)


def test_times_are_shown_with_their_zone(web):
    import datetime as dt

    _, _, _, admin = web
    admin._tz = dt.timezone(dt.timedelta(hours=1), "CET")
    assert admin._when("2026-11-19T16:30:05+00:00") == "2026-11-19 17:30 CET"
    assert admin._when("2026-11-19T16:30:05") == "2026-11-19 17:30 CET"  # stored without zone = UTC
    assert admin._when(None) == "" and admin._when("garbage") == "garbage"


def test_timezone_setting_is_checked(tmp_path):
    from ciscoumb.config import ConfigError, load

    path = tmp_path / "c.toml"
    path.write_text("", encoding="utf-8")
    with pytest.raises(ConfigError, match="web.timezone"):
        load(path, {"web.timezone": "Mars/Olympus"})


def test_the_grey_toolbar_is_shown_only_with_items(web):
    """As CUCM's Find and List Cisco Unified CMs: no empty toolbar under the title bar."""
    client, *_ = web
    login(client)
    for path in ("/ui/admins", "/ui/about"):  # Administrators, the home page
        assert 'class="toolbar"' not in client.get(path).text, path
    for path in ("/ui/settings/cucm", "/ui/settings/access"):
        text = client.get(path).text
        assert text.count('class="toolbar"') == 1 and 'class="tb-item"' in text, path


def test_menu_titles_only_open_their_menu(web):
    """As in CUCM: clicking “System” or “Help” goes nowhere; the items do."""
    client, *_ = web
    login(client)
    text = client.get("/ui/admins").text
    titles = re.findall(r'<(\w+) class="navbutton"([^>]*)>', text)
    assert [t[0] for t in titles] == ["span", "span"]
    assert all("href" not in attrs and 'tabindex="0"' in attrs for _, attrs in titles)  # keyboard and taps still open it
    assert f'<a href="{BASE}/admins">Administrators</a>' in text


def test_a_click_cannot_leave_a_menu_open(web):
    """Menus open while the mouse is over them, or for the keyboard (Tab): never just because a
    title was clicked or its text selected, which would leave two menus open."""
    client, *_ = web
    css = client.get("/ui/static/cisco-umb.css").text
    assert ":focus-within" not in re.sub(r"/\*.*?\*/", "", css, flags=re.S)  # in rules, not comments
    assert ".udm > li:hover > ul, .udm > li:has(:focus-visible) > ul { display: block; }" in css
    rule = css[css.index(".udm > li > .navbutton {") :]
    assert "user-select: none" in rule[: rule.index("}")]


def test_the_login_page_counts_the_refusals_it_allows(web, monkeypatch):
    """“After 3 refused passwords …”: the number is the throttle's own (sessions.USER_FAILURES)."""
    from ciscoumb.web import views

    client, *_ = web
    _, text = page(client, "/ui/login")
    assert f"After {sessions_module.USER_FAILURES} refused passwords, Cisco UMB stops trying this account" in text
    assert "“sudo -u cisco-umb cisco-umb setup-code”" in text
    monkeypatch.setattr(views, "USER_FAILURES", 1)
    _, text = page(client, "/ui/login")
    assert "After 1 refused password, Cisco UMB stops" in text


def test_the_pages_carry_cisco_umbs_names_only(web):
    """The names of Cisco UMB: no page names Cisco PDM, its paths or its cookie."""
    client, *_ = web
    pages = [client.get("/ui/login").text]
    login(client)
    pages += [client.get(path).text for path in ("/ui/about", "/ui/admins")]
    for text in pages:
        for old in ("Cisco PDM", "Phone Directories", "cisco-pdm", "/pdm", "Pdm-Https", "RisPort"):
            assert old not in text, old

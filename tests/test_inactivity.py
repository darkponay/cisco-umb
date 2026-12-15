"""The inactivity box, copied from CUCM 15 (“Your Session is about to expire.”), with one
deliberate fix: “Continue” really extends the session. The server stays the authority:
GET /ui/session tells the time left without refreshing it, POST /ui/session/keepalive refreshes
it (Origin, CSRF token, admin re-check), MAX_AGE is never extended, and a request with the cookie
of an ended session goes to the login page, which says so."""

import hashlib
import html
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from ciscoumb.cucm import soap
from ciscoumb.web import sessions as sessions_module
from ciscoumb.web.sessions import IDLE_SECONDS, MAX_AGE_SECONDS, SessionStore
from ciscoumb.web.views import COOKIE, WARNING_SECONDS, csp_path
from tests.test_setup_web import fresh, type_code  # noqa: F401 - pytest fixture
from tests.test_web import (  # noqa: F401 - pytest fixture
    BASE,
    IDLE_SCRIPT_TAG,
    ORIGIN,
    csrf_of,
    login,
    no_inline_script,
    set_admins,
    web,
)

ROOT = Path(__file__).resolve().parents[1]
IDLE_JS = ROOT / "src" / "ciscoumb" / "web" / "static" / "idle.js"
EXPIRED_TEXT = "Your session has expired. Please log in again."
TITLE_EN = "Your Session is about to expire."
BODY_EN = ("For your security, this session is about to end due to inactivity. If you want to extend your session, "
           "please click the Continue button. If you click the Sign Out button or do not respond, your session will "
           "automatically close.")


def text(response):
    return html.unescape(response.text)


def clocked(admin):
    """The logged-in session, and a clock the session store now reads (seconds, settable)."""
    (session,) = admin.sessions._sessions.values()
    now = [session.seen]
    admin.sessions._clock = lambda: now[0]
    return session, now


def keepalive(client, csrf, headers=ORIGIN):
    return client.post("/ui/session/keepalive", headers={**headers, "X-CSRF-Token": csrf})


# ----- the server: peek, GET /ui/session, POST /ui/session/keepalive --------------------------


def test_peek_tells_the_time_left_without_refreshing():
    now = [100.0]
    store = SessionStore(clock=lambda: now[0])
    session = store.create("bjones", "G")
    now[0] += 600
    assert store.peek(session.id) == (IDLE_SECONDS - 600, MAX_AGE_SECONDS - 600)
    assert session.seen == 100.0  # asking is no activity
    assert store.get(session.id) is session and session.seen == 700.0  # a request is
    assert store.peek(session.id) == (IDLE_SECONDS, MAX_AGE_SECONDS - 600)
    now[0] += IDLE_SECONDS + 1
    assert store.peek(session.id) is None and store.peek(None) is None
    assert session.id not in store._sessions  # ended, as get() ends it


def test_asking_the_time_left_does_not_extend_the_session(web):
    client, _, _, admin = web
    login(client)
    session, now = clocked(admin)
    now[0] += 600
    response = client.get("/ui/session")
    assert response.status_code == 200 and response.json() == {"idle_left": IDLE_SECONDS - 600,
                                                                 "max_left": MAX_AGE_SECONDS - 600}
    assert response.headers["cache-control"] == "no-store" and response.headers["x-content-type-options"] == "nosniff"
    assert session.seen == now[0] - 600
    assert client.get("/ui/admins").status_code == 200  # a page is activity
    assert client.get("/ui/session").json()["idle_left"] == IDLE_SECONDS
    now[0] += IDLE_SECONDS - 1  # however often it is asked, the session still ends on time
    for _ in range(3):
        assert client.get("/ui/session").json()["idle_left"] == 1
    now[0] += 2
    gone = client.get("/ui/session")
    assert gone.status_code == 401 and gone.json() == {"login": BASE + "/login?expired=1"}
    assert f'{COOKIE}=""' in gone.headers["set-cookie"]  # the dead cookie is deleted
    assert client.get("/ui/session").json() == {"login": BASE + "/login"}  # no cookie any more


def test_the_time_left_is_refused_to_other_sites_and_over_http(web):
    client, *_ = web
    login(client)
    assert client.get("/ui/session", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert client.get("/ui/session", headers={"X-Cisco-Umb-Https": ""}).status_code == 403
    assert client.get("/ui/session", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_continue_extends_the_session(web):
    client, _, _, admin = web
    login(client)
    session, now = clocked(admin)
    now[0] += IDLE_SECONDS - WARNING_SECONDS  # the box is open
    response = keepalive(client, csrf_of(admin))
    assert response.status_code == 200
    assert response.json() == {"idle_left": IDLE_SECONDS, "max_left": MAX_AGE_SECONDS - (IDLE_SECONDS - WARNING_SECONDS)}
    assert session.seen == now[0]
    now[0] += IDLE_SECONDS - 1  # past the first end: still alive, thanks to “Continue”
    assert client.get("/ui/session").status_code == 200


def test_continue_needs_the_csrf_token_and_this_sites_origin(web):
    client, _, _, admin = web
    login(client)
    session, now = clocked(admin)
    seen = session.seen
    now[0] += 600
    csrf = csrf_of(admin)
    refused = [
        client.post("/ui/session/keepalive", headers=ORIGIN),  # no token
        keepalive(client, "forged"),
        keepalive(client, csrf, headers={}),  # no Origin
        keepalive(client, csrf, headers={"Origin": "https://evil.example"}),
        keepalive(client, csrf, headers={**ORIGIN, "Sec-Fetch-Site": "same-site"}),
        client.post("/ui/session/keepalive", data={"csrf": csrf}, headers=ORIGIN),  # a form field is not the header
    ]
    assert [r.status_code for r in refused] == [403] * len(refused)
    assert session.seen == seen  # a refused “Continue” extends nothing
    assert client.get("/ui/session/keepalive").status_code == 405


def test_continue_after_the_end_or_for_an_ex_admin_goes_to_the_login_page(web):
    client, state, _, admin = web
    login(client)
    session, now = clocked(admin)
    csrf = session.csrf
    now[0] += IDLE_SECONDS + 1
    response = keepalive(client, csrf)
    assert response.status_code == 401 and response.json() == {"login": BASE + "/login?expired=1"}
    assert f'{COOKIE}=""' in response.headers["set-cookie"]

    login(client)
    set_admins(state, end=[])  # removed from the group in CUCM meanwhile
    response = keepalive(client, csrf_of(admin))
    assert response.status_code == 401 and response.json() == {"login": BASE + "/login?ended=1"}
    assert admin.sessions._sessions == {}


def test_the_session_age_is_never_extended(web):
    client, _, _, admin = web
    login(client)
    session, now = clocked(admin)
    session.created = now[0] - (MAX_AGE_SECONDS - 100)  # logged in nearly 8 hours ago
    response = keepalive(client, csrf_of(admin))
    assert response.json() == {"idle_left": IDLE_SECONDS, "max_left": 100}
    assert client.get("/ui/session").json()["max_left"] == 100
    now[0] += 101
    assert keepalive(client, session.csrf).status_code == 401
    assert client.get("/ui/session").status_code == 401


# ----- an ended session: the login page says so -------------------------------------------------


def test_an_ended_sessions_cookie_leads_to_the_login_page_saying_so(web):
    client, _, _, admin = web
    login(client)
    _, now = clocked(admin)
    now[0] += IDLE_SECONDS + 1
    response = client.get("/ui/about")
    assert response.status_code == 303 and response.headers["location"] == BASE + "/login?expired=1"
    assert f'{COOKIE}=""' in response.headers["set-cookie"]  # deleted: said once
    assert client.get("/ui/admins").headers["location"] == BASE + "/login"
    page = client.get("/ui/login?expired=1")
    assert page.status_code == 200 and EXPIRED_TEXT in text(page)
    assert EXPIRED_TEXT not in text(client.get("/ui/login"))


def test_a_form_posted_after_the_end_leads_there_too(web):
    client, _, _, admin = web
    login(client)
    session, now = clocked(admin)
    now[0] += IDLE_SECONDS + 1
    response = client.post("/ui/settings/access/save", data={"csrf": session.csrf, "web-timezone": "UTC"},
                           headers=ORIGIN)
    assert response.status_code == 303 and response.headers["location"] == BASE + "/login?expired=1"


def test_logging_out_is_not_an_expiry(web):
    client, _, _, admin = web
    login(client)
    assert client.post("/ui/logout", data={"csrf": csrf_of(admin)}, headers=ORIGIN).status_code == 303
    assert client.get("/ui/admins").headers["location"] == BASE + "/login"  # the cookie went with the session


# ----- the page: CUCM's box, its script, the CSP -------------------------------------------------


def box(page):
    match = re.search(r'<div class="timeoutWarningDialog".*?\n</div>', page, re.S)
    return match.group(0) if match else None


def test_session_pages_carry_cucms_box(web):
    client, _, _, admin = web
    login(client)
    _, now = clocked(admin)
    page = client.get("/ui/admins").text
    dialog = box(html.unescape(page))
    assert dialog is not None and page.count('class="timeoutWarningDialog"') == 1
    assert 'role="alertdialog"' in dialog and 'aria-labelledby="timeoutWarningTitle"' in dialog
    assert 'aria-describedby="timeoutWarningText"' in dialog
    assert f'<div class="header" id="timeoutWarningTitle">{TITLE_EN}</div>' in dialog
    assert f'<p id="timeoutWarningText">{BODY_EN}</p>' in dialog
    assert '<button type="button" id="timeoutContinue">Continue</button>' in dialog
    assert '<button type="button" id="timeoutSignOut">Sign Out</button>' in dialog
    # The time left as the server counts it, the addresses it calls, where it goes at the end.
    for attribute in (f'data-idle-left="{IDLE_SECONDS}"', f'data-max-left="{MAX_AGE_SECONDS}"',
                      f'data-warning="{WARNING_SECONDS}"', f'data-session="{BASE}/session"',
                      f'data-keepalive="{BASE}/session/keepalive"', f'data-login="{BASE}/login"',
                      f'data-expired="{BASE}/login?expired=1"'):
        assert attribute in dialog, attribute
    assert 'id="logoutForm"' in page  # “Sign Out” is the header's Logout
    # Without scripts, the page still leaves once the session has ended.
    assert (f'<noscript><meta http-equiv="refresh" content="{IDLE_SECONDS + 2};url={BASE}/login?expired=1">'
            "</noscript>") in page
    # A page drawn later in the session says what is left then.
    now[0] += 60
    later = client.get("/ui/about").text
    assert f'data-idle-left="{IDLE_SECONDS}"' in later and f'data-max-left="{MAX_AGE_SECONDS - 60}"' in later


def test_no_box_without_a_session(web, fresh):  # noqa: F811
    client, *_ = web
    for page in (client.get("/ui/login").text, client.get("/ui/login?expired=1").text):
        assert "timeoutWarningDialog" not in page and "<script" not in page and 'http-equiv="refresh"' not in page
    # The setup wizard (its own session): no box either.
    page = fresh.client.get("/ui/setup").text
    assert "timeoutWarningDialog" not in page and "<script" not in page
    assert type_code(fresh).status_code == 303
    wizard = fresh.client.get("/ui/setup/cucm")
    assert wizard.status_code == 200 and "timeoutWarningDialog" not in wizard.text and "<script" not in wizard.text


def test_the_csp_allows_exactly_the_boxs_script_and_its_two_addresses(web):
    client, state, *_ = web
    login(client)
    cucm = f"https://{soap.url_host(state.cfg.cucm.publisher)}:8443"
    expected = (
        f"default-src 'none'; style-src 'self'; img-src 'self' data:; form-action 'self' {cucm}; "
        "frame-ancestors 'none'; base-uri 'none'; "
        f"script-src {BASE}/static/idle.js; connect-src {BASE}/session {BASE}/session/keepalive"
    )
    admins = client.get("/ui/admins")  # a session page: the one that carries the box's script
    assert admins.status_code == 200 and IDLE_SCRIPT_TAG.search(admins.text)
    for response in (admins, client.get("/ui/"), client.get("/ui/login"), client.get("/ui/session")):
        assert response.headers["content-security-policy"] == expected  # no 'self', nothing inline, no eval


def test_csp_paths_cannot_break_out_of_their_directive():
    assert csp_path("/umb/") == "/umb"
    assert csp_path("") == ""
    assert csp_path("/a;b,c d'e") == "/a%3Bb%2Cc%20d%27e"  # browsers compare CSP paths percent-decoded


def test_the_script_is_served_with_its_type_and_nosniff(web):
    client, *_ = web
    login(client)
    response = client.get("/ui/static/idle.js")
    assert response.status_code == 200 and response.content == IDLE_JS.read_bytes()
    assert response.headers["content-type"] == "text/javascript; charset=utf-8"
    assert response.headers["x-content-type-options"] == "nosniff"
    page = client.get("/ui/admins").text
    tag = IDLE_SCRIPT_TAG.search(page).group(0)
    assert f"?v={hashlib.sha256(IDLE_JS.read_bytes()).hexdigest()[:12]}" in tag  # a new version is fetched at once
    assert no_inline_script(page)
    assert '"static/*.js"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")  # installed with the package


def test_the_script_runs_nothing_it_builds():
    script = IDLE_JS.read_text(encoding="utf-8")
    for forbidden in ("eval(", "new Function", "innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                      "setTimeout(\"", "setTimeout('", "localStorage"):
        assert forbidden not in script, forbidden
    # Its fixed parts, as the box and the server expect them.
    for needed in ("timeoutWarningDialog", "timeoutContinue", "timeoutSignOut", "logoutForm", "X-CSRF-Token",
                   "performance.now()", "visibilitychange", "pageshow", 'redirect: "manual"'):
        assert needed in script, needed


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_script_is_valid_javascript():
    result = subprocess.run([shutil.which("node"), "--check", str(IDLE_JS)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_script_behaves_as_cucms_box_with_a_real_continue():
    """tests/idle_js_sim.js: opens 5 minutes before the end with the focus on “Continue”;
    “Continue” posts the keep-alive with the CSRF header and reopens 5 minutes before the new
    end; at the end it asks the server first (used in another tab: closes and waits; not used:
    the logout form; gone: the login page the server names, never another address); asks again
    every minute when the server cannot be reached; never reopens when the session's age is up."""
    sim = Path(__file__).with_name("idle_js_sim.js")
    result = subprocess.run([shutil.which("node"), str(sim), str(IDLE_JS)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and "all scenarios ok" in result.stdout, result.stderr + result.stdout


def test_the_idle_and_warning_times_are_cucms():
    assert sessions_module.IDLE_SECONDS == 30 * 60 and WARNING_SECONDS == 5 * 60


# ----- review fixes ---------------------------------------------------------------------------


def test_the_noscript_refresh_never_counts_as_activity(web):
    """With scripts off, the idle page loads /login?expired=1 at its end: a session still alive
    (used in another tab) gets a waiting page, and is not refreshed."""
    client, _, _, admin = web
    login(client)
    session, now = clocked(admin)
    now[0] += 600
    page = client.get("/ui/login?expired=1")
    assert page.status_code == 200 and 'http-equiv="refresh"' in page.text
    assert f"content=\"{IDLE_SECONDS - 600 + 2};url={BASE}/login?expired=1\"" in page.text
    assert session.seen == now[0] - 600  # not refreshed
    now[0] += IDLE_SECONDS
    assert "Your session has expired" in text(client.get("/ui/login?expired=1"))  # ended: the login page says so


def test_a_page_of_an_earlier_session_neither_extends_nor_ends_the_new_one(web):
    client, _, _, admin = web
    login(client)
    old = csrf_of(admin)
    admin.sessions._sessions.clear()  # logged out elsewhere, then in again: a new session, a new token
    login(client)
    session, now = clocked(admin)
    now[0] += 600
    stale = client.get("/ui/session", headers={"X-CSRF-Token": old})
    assert stale.status_code == 409 and stale.json() == {"stale": True}
    refused = client.post("/ui/logout", data={"csrf": old}, headers=ORIGIN)
    assert refused.status_code == 403 and session.seen == now[0] - 600  # nothing extended or ended
    assert client.get("/ui/session", headers={"X-CSRF-Token": session.csrf}).status_code == 200

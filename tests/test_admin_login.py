"""Admins only (admin-only step 3): who may log in, how the password is checked, sessions re-checked."""

import asyncio
import dataclasses
import html
import logging

import httpx
import pytest

from ciscoumb.cucm import soap
from ciscoumb.cucm.axl import AxlClient
from ciscoumb.cucm.logins import NO_ROLE, LoginError
from ciscoumb.server import ADMIN_MAX_AGE
from ciscoumb.web import sessions as sessions_module
from tests.test_web import BASE, ORIGIN, SUPER, login, no_inline_script, set_admins, web  # noqa: F401 - pytest fixture

REFUSED_TEXT = "Wrong username or password, or account not authorized."


def text(response):
    return html.unescape(response.text)


# ----- login -----------------------------------------------------------------------


def test_a_name_that_is_not_an_admin_never_reaches_cucm(web):
    client, _, uds, admin = web
    response = login(client, user="jdoe", password="secret")  # a CUCM user, but not an admin
    assert response.status_code == 401 and REFUSED_TEXT in text(response)
    assert uds.calls == 0 and admin.axl_login.calls == []
    assert admin.slept and abs(sum(admin.slept) - sessions_module.MIN_REFUSAL_SECONDS) < 0.5  # padded
    admin.slept.clear()
    wrong = login(client, password="wrong")  # an admin, wrong password: the same answer
    assert wrong.status_code == 401 and REFUSED_TEXT in text(wrong)
    # At the same time too, though CUCM was asked: the timing must not tell who is an admin.
    assert admin.slept and abs(sum(admin.slept) - sessions_module.MIN_REFUSAL_SECONDS) < 0.5


def test_unknown_names_are_counted_too(web):
    """Otherwise the 429 after 3 tries would tell an admin's name from any other."""
    client, _, uds, _ = web
    for _ in range(sessions_module.USER_FAILURES):
        assert login(client, user="mallory", password="x").status_code == 401
    assert login(client, user="mallory", password="x").status_code == 429
    assert uds.calls == 0


def test_an_application_admin_is_checked_by_axl_only(web):
    client, _, uds, admin = web
    response = login(client, user="AxlUser", password="axl-secret")
    assert response.status_code == 303 and response.headers["location"] == BASE + "/about"
    assert admin.axl_login.calls == ["axluser"] and uds.calls == 0  # CUCM's spelling, one check
    (session,) = admin.sessions._sessions.values()
    assert (session.userid, session.kind) == ("axluser", "application")
    page = text(client.get("/ui/about"))
    assert "<b>axluser</b>" in page and "(application user)" not in page  # as CUCM's header: the ID alone


def test_an_end_user_admin_is_checked_by_uds_only(web):
    client, _, uds, admin = web
    assert login(client).status_code == 303
    assert uds.asked == ["bjones"] and admin.axl_login.calls == []
    (session,) = admin.sessions._sessions.values()
    assert session.kind == "end" and session.display_name == "Bob Jones"


@pytest.mark.parametrize("outcome", ["refused", NO_ROLE])
def test_axl_refusals_are_counted_and_answered_alike(web, outcome):
    client, _, _, admin = web
    admin.axl_login.outcome = outcome
    for _ in range(sessions_module.USER_FAILURES):
        response = login(client, user="axluser", password="axl-secret")
        assert response.status_code == 401 and REFUSED_TEXT in text(response)
    assert login(client, user="axluser", password="axl-secret").status_code == 429
    assert len(admin.axl_login.calls) == sessions_module.USER_FAILURES


def test_axl_errors_count_only_when_the_password_may_have_reached_cucm(web):
    client, _, _, admin = web
    admin.axl_login.error = LoginError("no connection", delivered=False)
    for _ in range(5):
        assert login(client, user="axluser", password="axl-secret").status_code == 503
    assert admin.throttle.wait("axluser", "testclient") == 0
    admin.axl_login.error = LoginError("read timeout")
    for _ in range(sessions_module.USER_FAILURES):
        response = login(client, user="axluser", password="axl-secret")
        assert response.status_code == 503 and "unavailable" in text(response)
    assert login(client, user="axluser", password="axl-secret").status_code == 429


def test_cisco_umbs_own_account_gets_fewer_tries(web):
    """axluser is also Cisco UMB's AXL account: its lockout would stop Cisco UMB's CUCM reads."""
    client, state, _, admin = web
    state.cfg = dataclasses.replace(state.cfg, cucm=dataclasses.replace(state.cfg.cucm, api_user="AxlUser"))
    for _ in range(sessions_module.API_USER_FAILURES):
        assert login(client, user="axluser", password="wrong").status_code == 401
    assert login(client, user="axluser", password="axl-secret").status_code == 429
    assert len(admin.axl_login.calls) == sessions_module.API_USER_FAILURES == 2


def test_nobody_logs_in_while_the_admin_list_is_unknown(web, monkeypatch):
    client, state, uds, admin = web
    state.admins = None  # never read
    response = login(client)
    assert response.status_code == 503 and "list of administrators" in text(response)
    set_admins(state)
    clock = state.admins.loaded_at
    monkeypatch.setattr("ciscoumb.server.time.monotonic", lambda: clock + ADMIN_MAX_AGE + 1)
    assert login(client).status_code == 503
    assert uds.calls == 0 and admin.throttle.wait("bjones", "testclient") == 0  # nothing sent, nothing counted


def test_a_name_not_in_the_list_makes_cisco_umb_read_it_again(web):
    """Someone added to the group in CUCM a moment ago need not wait for the next read."""
    client, state, uds, _ = web
    reloads = []

    async def reload_admins():
        reloads.append(1)
        set_admins(state, end=[{"userid": "bjones", "groupname": SUPER}, {"userid": "cwhite", "groupname": SUPER}])

    state.reload_admins = reload_admins
    uds.users["cwhite"] = "pw"
    assert login(client, user="cwhite", password="pw").status_code == 303
    assert reloads == [1]
    login(client)  # found at once: no read
    assert reloads == [1]


def test_values_cucm_cannot_take_are_refused_without_sending(web):
    client, _, uds, admin = web
    for user, password in (("bjones", "a\x01b"), ("bjones", "x" * 300), ("b:jones", "secret")):
        assert login(client, user=user, password=password).status_code == 401
    assert uds.calls == 0 and admin.axl_login.calls == []


def test_passwords_and_unknown_names_are_never_logged(web, caplog):
    client, *_ = web
    caplog.set_level(logging.DEBUG)
    login(client, user="Hunter2-typed-in-the-wrong-field", password="Not-A-Real-Pw1!")
    login(client, password="Not-A-Real-Pw1!")
    login(client)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "Not-A-Real-Pw1!" not in logged and "secret" not in logged
    assert "Hunter2" not in logged and "not an admin account" in logged
    assert "admin login bjones (end, Standard CCM Super Users, UDS)" in logged


# ----- sessions are re-checked ----------------------------------------------------------


def test_removed_from_the_group_in_cucm_ends_the_session_at_the_next_click(web):
    client, state, *_ = web
    login(client)
    assert client.get("/ui/admins").status_code == 200
    set_admins(state, end=[])  # the next read of CUCM's groups
    response = client.get("/ui/about")
    assert response.status_code == 303 and response.headers["location"] == BASE + "/login?ended=1"
    assert "no longer a member of a Cisco UMB administration group" in text(client.get("/ui/login?ended=1"))
    set_admins(state)  # back in the group: the old session is gone all the same
    assert client.get("/ui/admins").status_code == 303


def test_a_session_is_kept_but_refused_while_the_list_is_too_old(web, monkeypatch):
    client, state, *_ = web
    login(client)
    clock = state.admins.loaded_at
    monkeypatch.setattr("ciscoumb.server.time.monotonic", lambda: clock + ADMIN_MAX_AGE + 1)
    response = client.get("/ui/admins")
    assert response.status_code == 503 and "The rights cannot be checked" in response.text
    monkeypatch.setattr("ciscoumb.server.time.monotonic", lambda: clock + 1)
    assert client.get("/ui/admins").status_code == 200  # CUCM read again: the same session works


def test_the_same_id_as_another_kind_is_not_the_same_admin(web):
    client, state, *_ = web
    login(client)
    set_admins(state, app=[{"userid": "bjones", "groupname": SUPER}], end=[])
    assert client.get("/ui/admins").status_code == 303


def test_the_admins_page_shows_who_may_log_in(web):
    client, state, *_ = web
    login(client)
    page = text(client.get("/ui/admins"))
    assert "Cisco UMB Administrators" in page and "axluser" in page and "Bob Jones" in page
    assert "Application User" in page and "End User" in page
    assert "Standard CCM Super Users" in page and "2 administrators" in page
    assert " style=" not in page and no_inline_script(page)
    assert 'href="https://testserver/ui/admins"' in text(client.get("/ui/about"))  # “System” menu


# ----- Cisco UMB's own CUCM account: paused, then retried ----------------------------


def _axl(handler, clock):
    guard = soap.AuthGuard(retry_seconds=35 * 60, clock=lambda: clock[0])
    return AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(handler), retry_delay=0, guard=guard)


def test_a_refused_api_password_is_tried_again_once_after_the_pause():
    """Cisco UMB adds at most one failure per 35 minutes: CUCM (5 in 30 min) never locks the account."""
    clock = [1000.0]
    answers = [401, 401, 200]
    calls = []

    ok = (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
        "<ns:executeSQLQueryResponse xmlns:ns=\"http://www.cisco.com/AXL/API/15.0\"><return/>"
        "</ns:executeSQLQueryResponse></soapenv:Body></soapenv:Envelope>"
    )

    def handler(request):
        calls.append(1)
        status = answers.pop(0)
        return httpx.Response(status, text=ok if status == 200 else "")

    async def go():
        axl = _axl(handler, clock)
        try:
            with pytest.raises(soap.CucmAuthError) as exc:
                await axl.sql("SELECT 1 FROM device")
            assert exc.value.retry_in == 35 * 60
            clock[0] += 34 * 60
            with pytest.raises(soap.CucmAuthError, match="not sent again for 1 minute"):
                await axl.sql("SELECT 1 FROM device")
            assert len(calls) == 1
            clock[0] += 61
            with pytest.raises(soap.CucmAuthError):  # the one try: refused again, a new pause
                await axl.sql("SELECT 1 FROM device")
            with pytest.raises(soap.CucmAuthError, match="not sent again"):
                await axl.sql("SELECT 1 FROM device")
            clock[0] += 35 * 60
            await axl.sql("SELECT 1 FROM device")  # the lock ended: accepted, back to normal
            assert axl._guard.refused is None
        finally:
            await axl.aclose()

    asyncio.run(go())
    assert len(calls) == 3


def test_jobs_pause_on_a_refused_cucm_password_and_resume(tmp_path):
    from tests.test_web import make_state

    state = make_state(tmp_path)
    runs = []

    async def job():
        runs.append(1)
        if len(runs) == 1:
            raise soap.CucmAuthError("HTTP 401: CUCM refused the API user", retry_in=0.01)
        raise asyncio.CancelledError  # stop the loop after the retry

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(state._every("admins", 0.01, job))
    assert runs == [1, 1]  # paused, then tried again (no restart needed)
    assert state.jobs["admins"]["paused"] is True and "stopped" not in state.jobs["admins"]
    health = state.health()
    assert health["ready"] is False
    assert health["paused (CUCM refused the password, retried every 35 minutes)"] == ["admins"]
    state.store.close()


# ----- found by the review of step 3 -------------------------------------------------


def _concurrent(state, admin, users, monkeypatch, pad=0.2):
    """Logins posted together from one address, with a real (short) refusal padding."""
    from ciscoumb.server import create_app
    from ciscoumb.web import views as views_module

    monkeypatch.setattr(views_module, "MIN_REFUSAL_SECONDS", pad)
    admin._sleep = asyncio.sleep
    app = create_app(state, run_jobs=False, admin=admin)

    async def burst():
        transport = httpx.ASGITransport(app=app, client=("198.51.100.4", 5000))
        async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as client:

            async def post(user, delay):
                await asyncio.sleep(delay)
                return await client.post(
                    "/ui/login",
                    data={"username": user, "password": "wrong"},
                    headers={**ORIGIN, "X-Cisco-Umb-Https": "1", "X-Forwarded-For": "198.51.100.4"},
                )

            return await asyncio.gather(*(post(u, i * 0.03) for i, u in enumerate(users)))

    return sorted(r.status_code for r in asyncio.run(burst()))


def test_two_logins_at_once_answer_alike_for_an_admin_and_another_name(web, monkeypatch):
    """The second of two simultaneous attempts gets “already in progress” whether the name is an admin or not."""
    _, state, uds, admin = web
    uds.delay = 0.1
    assert _concurrent(state, admin, ["bjones", "bjones"], monkeypatch) == [401, 429]
    assert _concurrent(state, admin, ["mallory", "mallory"], monkeypatch) == [401, 429]


def test_a_third_login_from_a_busy_address_answers_alike(web, monkeypatch):
    _, state, uds, admin = web
    set_admins(state, end=[{"userid": u, "groupname": SUPER} for u in ("a1", "a2", "a3")])
    uds.delay = 0.1
    assert _concurrent(state, admin, ["a1", "a2", "a3"], monkeypatch) == [401, 401, 429]
    assert _concurrent(state, admin, ["n1", "n2", "n3"], monkeypatch) == [401, 401, 429]


def test_a_slow_reread_of_the_list_does_not_delay_a_refusal(web, monkeypatch):
    import time

    client, state, *_ = web

    async def slow_reload():
        await asyncio.sleep(3)

    state.reload_admins = slow_reload
    from ciscoumb.web import views as views_module

    monkeypatch.setattr(views_module, "MIN_REFUSAL_SECONDS", 0.2)
    started = time.monotonic()
    assert login(client, user="mallory", password="x").status_code == 401
    assert time.monotonic() - started < 1.5  # not the 3 s of the read


def test_logout_works_while_the_admin_list_is_too_old(web, monkeypatch):
    from tests.test_web import csrf_of

    client, state, _, admin = web
    login(client)
    csrf = csrf_of(admin)
    clock = state.admins.loaded_at
    monkeypatch.setattr("ciscoumb.server.time.monotonic", lambda: clock + ADMIN_MAX_AGE + 1)
    response = client.post("/ui/logout", data={"csrf": csrf}, headers=ORIGIN)
    assert response.status_code == 303 and response.headers["location"] == BASE + "/login"
    assert admin.sessions._sessions == {}
    monkeypatch.setattr("ciscoumb.server.time.monotonic", lambda: clock + 1)
    assert client.get("/ui/admins").status_code == 303  # the session is really gone


class RefusedAxl:
    """Cisco UMB's own AXL client while CUCM refuses its password."""

    def __init__(self, retry_in=600.0):
        self.retry_in = retry_in

    def auth_retry_in(self):
        return self.retry_in

    async def aclose(self):
        pass


def test_pages_say_when_cisco_umb_will_try_cucm_again(web, monkeypatch):
    client, state, *_ = web
    login(client)
    state.axl = RefusedAxl()
    page = text(client.get("/ui/admins"))
    assert "CUCM refuses the password of" in page and "will try again at" in page
    clock = state.admins.loaded_at
    monkeypatch.setattr("ciscoumb.server.time.monotonic", lambda: clock + ADMIN_MAX_AGE + 1)
    stale = client.get("/ui/admins")
    assert stale.status_code == 503 and "will try again at" in stale.text and "in a minute" not in stale.text
    client.cookies.clear()
    refused = login(client)
    assert refused.status_code == 503 and "will try again at" in text(refused)


def test_paused_is_cleared_once_cucm_no_longer_refuses(tmp_path):
    from tests.test_web import make_state

    state = make_state(tmp_path)
    runs = []

    async def job():
        runs.append(1)
        if len(runs) == 1:
            raise soap.CucmAuthError("HTTP 401", retry_in=0.01)
        if len(runs) == 2:
            raise soap.CucmRateLimited("HTTP 503: throttling")  # the retry: not a refusal any more
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(state._every("admins", 0.01, job))
    assert "paused" not in state.jobs["admins"] and "throttling" in state.jobs["admins"]["error"]
    assert state.health()["paused (CUCM refused the password, retried every 35 minutes)"] == []
    state.store.close()


def test_a_403_after_a_refusal_means_cucm_accepts_the_password_again(caplog):
    clock = [1000.0]
    answers = [401, 403]

    def handler(request):
        return httpx.Response(answers.pop(0))

    async def go():
        axl = _axl(handler, clock)
        try:
            with pytest.raises(soap.CucmAuthError):
                await axl.sql("SELECT 1 FROM device")
            clock[0] += 35 * 60 + 1
            with pytest.raises(soap.CucmForbidden):
                await axl.sql("SELECT 1 FROM device")
            assert axl._guard.refused is None and axl.auth_retry_in() is None
        finally:
            await axl.aclose()

    caplog.set_level(logging.INFO, logger="ciscoumb.cucm.soap")
    asyncio.run(go())
    logged = [r.getMessage() for r in caplog.records]
    assert any("nothing is sent before" in m for m in logged)  # the refusal, with the next try
    assert any("accepts the API user's password again" in m for m in logged)

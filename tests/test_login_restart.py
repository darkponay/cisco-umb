"""Step 14: the config page's failed logins that CUCM saw survive a restart."""

import time

import pytest

from ciscoumb.store import Store
from ciscoumb.web import sessions as sessions_module
from ciscoumb.web.sessions import LoginThrottle
from tests.test_web import FakeUds, login, make_admin, web  # noqa: F401 - pytest fixture

QUIET = sessions_module.QUIET_SECONDS


def test_the_store_keeps_streaks_and_forgets_old_ones(tmp_path):
    store = Store(tmp_path / "db")
    now = time.time()
    store.record_login_failure("BJones", 2, now - 60)
    store.record_login_failure("bjones", 3, now - 30)  # the same account: replaced
    store.record_login_failure("old", 3, now - QUIET - 1)
    assert store.login_failures(now - QUIET) == [("bjones", 3, now - 30)]
    assert store.login_failures(0) == [("bjones", 3, now - 30)]  # the old one was deleted
    store.clear_login_failure("BJONES")
    assert store.login_failures(0) == []
    version = store.data_version()
    store.record_login_failure("x", 1, now)
    assert store.data_version() == version  # nothing phones see
    store.close()


def test_a_new_throttle_starts_from_the_stored_streaks():
    now = [1000.0]
    throttle = LoginThrottle(clock=lambda: now[0])
    wall = time.time()
    loaded = throttle.load([("bjones", 3, wall - 60), ("ended", 3, wall - QUIET), ("future", 3, wall + 3600)], wall)
    assert loaded == 2
    assert throttle.wait("BJones", "10.0.0.1") == pytest.approx(QUIET - 60)  # still blocked
    assert throttle.wait("ended", "10.0.0.1") == 0
    assert throttle.wait("future", "10.0.0.1") == pytest.approx(QUIET)  # the clock went back: counts as now
    count, last = throttle.streak("bjones", wall)
    assert count == 3 and last == pytest.approx(wall - 60)
    assert throttle.streak("nobody", wall) is None


def test_three_refusals_then_a_restart_keep_the_account_blocked(web):  # noqa: F811
    client, state, uds, _ = web
    for _ in range(sessions_module.USER_FAILURES):
        assert login(client, "bjones", "wrong").status_code == 401
    assert uds.calls == sessions_module.USER_FAILURES
    ((userid, count, _),) = state.store.login_failures(0)
    assert (userid, count) == ("bjones", sessions_module.USER_FAILURES)
    restarted = make_admin(state, uds)  # a new service process on the same database
    assert restarted.throttle.wait("bjones", "10.9.9.9") > QUIET - 60
    from ciscoumb.server import create_app
    from starlette.testclient import TestClient

    again = TestClient(create_app(state, run_jobs=False, admin=restarted), base_url="https://testserver",
                       headers={"X-Cisco-Umb-Https": "1"}, follow_redirects=False)
    assert login(again, "bjones", "secret").status_code == 429  # not even the right password is sent
    assert uds.calls == sessions_module.USER_FAILURES


def test_names_typed_are_never_stored_and_a_success_ends_the_streak(web):  # noqa: F811
    client, state, uds, _ = web
    assert login(client, "my-password-typed-here", "x").status_code == 401  # not an admin: nothing sent
    assert state.store.login_failures(0) == [] and uds.calls == 0
    assert login(client, "bjones", "wrong").status_code == 401
    assert [r[:2] for r in state.store.login_failures(0)] == [("bjones", 1)]
    assert login(client, "bjones", "secret").status_code == 303
    assert state.store.login_failures(0) == []


def test_a_check_that_never_reached_cucm_is_not_stored(tmp_path):
    from tests.test_web import make_state
    from tests.test_web import BASE, set_admins
    import dataclasses
    from ciscoumb.server import create_app
    from starlette.testclient import TestClient

    state = make_state(tmp_path, socket=True)
    state.cfg = dataclasses.replace(state.cfg, web=dataclasses.replace(state.cfg.web, admin_base_url=BASE))
    set_admins(state)
    client = TestClient(create_app(state, run_jobs=False, admin=make_admin(state, FakeUds(error="unreachable"))),
                        base_url="https://testserver", headers={"X-Cisco-Umb-Https": "1"}, follow_redirects=False)
    assert login(client, "bjones", "secret").status_code == 503
    assert state.store.login_failures(0) == []
    state.store.close()

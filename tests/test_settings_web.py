"""The settings pages (System > CUCM Settings, Configuration Site Access): every setting of
config.PAGE_SETTINGS with its value and its origin (“database” or “default”), checked as at
start, CUCM's connection tested live and the admin groups read live before anything is saved,
only what changed written, “Revert to the Default Value”, a page saved over newer settings
refused (409), and “Restart Cisco UMB to Apply”. CUCM's password is write-only: every response and
log record is searched for it."""

from __future__ import annotations

import html
import logging
import re
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from ciscoumb import cli
from ciscoumb.config import PAGE_SETTINGS
from ciscoumb.server import State, create_app
from ciscoumb.store import Store
from ciscoumb.web import certs, settings
from ciscoumb.web.sessions import API_USER_FAILURES
from ciscoumb.web.views import COOKIE, AdminViews
from tests.test_setup_web import (
    API_USER,
    BASE,
    CA,
    LEAF,
    LEAF_SHA256,
    ORIGIN,
    OTHER_PASSWORD,
    PASSWORD,
    PUBLISHER,
    SUPER,
    FakeCucm,
    der,
    status_box,
    text_of,
    under_a_field,
    words,
)
from tests.test_web import FakeAxlLogin, FakeUds, set_admins

OLD = "2026-01-01T00:00:00+00:00"  # "a while ago": before the service started


class RowsAxl:
    """The service's own AXL client as the admin reads use it (FakeCucm's rows, by group)."""

    def __init__(self, cucm: FakeCucm):
        self.cucm = cucm
        self.queries = []

    async def sql_all(self, query, page_size=2000, *, key=None):
        self.queries.append(query)
        return self.cucm.rows_for(query)

    async def aclose(self):
        pass


# What the setup wizard saved (with CUCM's password), and a login domain set since: the other
# settings have their default.
SET_UP = {"cucm.publisher": PUBLISHER, "cucm.api_user": API_USER, "web.login_domain": "example.test"}
SETUP_BY = "setup (192.0.2.1)"


def config_file(tmp_path):
    """The bootstrap file, as the installer writes it."""
    path = tmp_path / "config.toml"
    path.write_text(f"""
[web]
admin_base_url = "{BASE}"
listen_socket = "/run/cisco-umb/http.sock"
[database]
path = "{(tmp_path / 'cisco-umb.db').as_posix()}"
""", encoding="utf-8")
    return path


def without(*keys):
    """SET_UP without these settings."""
    return {k: v for k, v in SET_UP.items() if k not in keys}


@pytest.fixture
def site(tmp_path, monkeypatch, caplog):
    """Cisco UMB, configured by the setup wizard (its settings and CUCM's password in the
    database), and bjones logged in. Every response is kept, and searched for the passwords
    at the end."""
    caplog.set_level(logging.DEBUG)
    path = config_file(tmp_path)
    store = Store(tmp_path / "cisco-umb.db")
    store.set_settings(SET_UP, by=SETUP_BY, secrets={"cucm_password": PASSWORD})
    with store._write(bump=False) as db:
        db.execute("UPDATE secret SET set_at = ?", (OLD,))
        db.execute("UPDATE setting SET set_at = ?", (OLD,))
    cfg = cli.effective_config(path)
    state = State(cfg, store=store)
    cucm = FakeCucm().install(monkeypatch)
    state.axl = RowsAxl(cucm)
    set_admins(state)
    restarts = []
    state.on_restart = lambda: restarts.append(True)

    async def no_wait(seconds):
        pass

    admin = AdminViews(state, FakeUds(), FakeAxlLogin(), sleep=no_wait)
    client = TestClient(create_app(state, run_jobs=False, admin=admin), base_url="https://testserver",
                        headers={"X-Cisco-Umb-Https": "1", "X-Forwarded-For": "192.0.2.10"}, follow_redirects=False)
    seen = []
    real = client.request

    def request(*args, **kwargs):
        response = real(*args, **kwargs)
        seen.append(response)
        return response

    monkeypatch.setattr(client, "request", request)
    assert client.post("/ui/login", data={"username": "bjones", "password": "secret"}, headers=ORIGIN
                       ).status_code == 303
    yield SimpleNamespace(client=client, state=state, store=store, admin=admin, cucm=cucm, restarts=restarts,
                          path=path)
    assert seen
    for response in seen:
        shown = response.text + "".join(f"{k}: {v}\n" for k, v in response.headers.items())
        assert PASSWORD not in shown and OTHER_PASSWORD not in shown, response.request.url
    records = [r for when in ("setup", "call", "teardown") for r in caplog.get_records(when)]
    for record in records:
        logged = record.getMessage() + repr(record.args) + (record.exc_text or "")
        assert PASSWORD not in logged and OTHER_PASSWORD not in logged, f"a password in a log of {record.name}"
    store.close()


def form_of(response):
    """What a browser would send with “Save”: the page form's fields as shown."""
    page = response.text
    start = page.index('<form method="post" action="')
    start = page.index('id="pageform"', start)
    inner = page[start:page.index("</form>", start)]
    data: dict[str, object] = {}
    for tag in re.findall(r"<input [^>]*>", inner) + re.findall(r'<input [^>]*form="pageform"[^>]*>', page):
        name = re.search(r'name="([^"]+)"', tag)
        if name is None or 'type="checkbox"' in tag and " checked" not in tag:
            continue
        value = re.search(r'value="([^"]*)"', tag)
        data[name.group(1)] = html.unescape(value.group(1)) if value else ""
    for name, options in re.findall(r'<select id="[^"]+" name="([^"]+)" form="pageform"[^>]*>(.*?)</select>', page,
                                    re.S):
        chosen = re.search(r'<option value="([^"]*)" selected>', options)
        data[name] = chosen.group(1) if chosen else re.search(r'<option value="([^"]*)"', options).group(1)
    for name, text in re.findall(r'<textarea id="[^"]+" name="([^"]+)"[^>]*form="pageform"[^>]*>(.*?)</textarea>',
                                 page, re.S):
        data[name] = html.unescape(text)
    data.pop("action", None)
    return data


def save(t, page, **changes):
    """“Save” on a settings page, as shown now, with `changes`."""
    shown = t.client.get(f"/ui/settings/{page}")
    assert shown.status_code == 200
    return t.client.post(f"/ui/settings/{page}/save", data={**form_of(shown), **changes}, headers=ORIGIN)


def menu_of(text):
    return text[text.index('<nav class="menubar"'): text.index("</nav>")]


# ----- the menu and the pages ----------------------------------------------------------------------


def test_the_system_menu_offers_the_two_settings_pages(site):
    page = site.client.get("/ui/admins").text
    menu = menu_of(page)
    assert len(re.findall(r'class="navbutton"', menu)) == 2  # System, Help
    system = menu[menu.index(">System<"):]
    for path, label in (("/settings/cucm", "CUCM Settings"), ("/settings/access", "Configuration Site Access"),
                        ("/admins", "Administrators")):
        assert f'<a href="{BASE}{path}">{label}</a>' in system, label
    for target, path in (("settings_cucm", "/settings/cucm"), ("settings_access", "/settings/access")):
        assert site.client.get(f"/ui/go?to={target}").headers["location"] == BASE + path


def test_every_setting_is_on_one_page():
    keys = [k for page in settings.PAGES.values() for k in page.keys]
    assert sorted(keys) == sorted(PAGE_SETTINGS) and len(keys) == len(set(keys))


def test_each_page_has_its_own_password_certificate_and_connection_settings():
    cucm, access = settings.PAGES["cucm"], settings.PAGES["access"]
    assert (cucm.password, cucm.password_label) == ("cucm_password", "AXL Account Password")
    assert (cucm.cert_key, cucm.cert_host_key, cucm.cert_port, cucm.server) == ("cucm.ca_pem", "cucm.publisher",
                                                                                 8443, "CUCM")
    assert cucm.connection_keys == ("cucm.publisher", "cucm.api_user", "cucm.axl_version", "cucm.ca_pem")
    assert not access.password and not access.cert_key and access.connection_keys == () and access.server == ""
    assert settings.PASSWORDS == ("cucm_password",) and cli.CUCM_PASSWORD == settings.CUCM_PASSWORD


def test_each_page_shows_its_settings_values_and_origins(site):
    cucm = site.client.get("/ui/settings/cucm")
    text = words(cucm)
    assert cucm.status_code == 200 and "CUCM Publisher" in text and "CUCM Certificate" in text
    assert f'value="{PUBLISHER}"' in cucm.text
    assert re.search(r"CUCM Publisher .*?Value: database \(set \S+ \S+ \S+ by setup \(192\.0\.2\.1\)\)", text)
    assert re.search(r"AXL Version .*?Value: default", text) and 'value="15.0"' in cucm.text
    assert "Password: set in the database on 2026-01-01" in text and "by setup (192.0.2.1)" in text
    assert '<label for="password">AXL Account Password</label>' in cucm.text  # the page's password, under its account
    assert text.index("Cisco UMB AXL Account") < text.index("AXL Account Password") < text.index("AXL Version")
    assert "Use the Certificate Presented by CUCM" in text and "presents on port 8443" in text
    assert "is tested in CUCM before being saved (AXL and the list of administrators)" in text
    assert "RisPort70" not in text
    assert "Settings to Apply" not in text  # nothing saved since the start
    access = site.client.get("/ui/settings/access")
    assert "Administration Groups" in words(access) and SUPER in access.text
    assert re.search(r"Login Domain .*?Value: database", words(access))
    assert 'type="password"' not in access.text and "Use the Certificate" not in access.text  # no password, no CA
    assert "Test Connection" not in words(access)
    site.store.set_settings({"web.admin_refresh_seconds": 120}, by="jdoe")
    again = site.client.get("/ui/settings/access")
    text = words(again)
    assert re.search(r"Administrator Refresh \(seconds\) .*?Value: database \(set \S+ \S+ \S+ by jdoe\)", text)
    assert "in use until the restart: 60" in text  # the running service still has the old value
    assert "Revert to the Default Value (the default: 60)" in text
    assert 'value="120"' in again.text
    assert "Saved, not yet applied: Administrator Refresh (seconds)" in text  # and the restart button
    assert 'action="https://testserver/ui/settings/restart"' in again.text
    assert ("Email to voicemail waits a few seconds (Stalwart tries again later), and a notification missed "
            "meanwhile is caught by the next listing.") in text


def test_no_value_is_taken_from_the_file(site):
    """The settings come from the database or their default only: no page offers to take
    the file's values, and no route does."""
    for page in ("cucm", "access"):
        shown = site.client.get(f"/ui/settings/{page}")
        assert "Take Over" not in words(shown) and "from the File" not in words(shown)
        assert site.client.post(f"/ui/settings/{page}/file", data=form_of(shown),
                                headers=ORIGIN).status_code in (404, 405)
    assert set(site.store.setting_info()) == set(SET_UP) and site.restarts == []


# ----- “Save” ---------------------------------------------------------------------------


def test_only_what_changed_is_saved_and_applies_at_the_restart(site, caplog):
    unchanged = save(site, "access")
    assert unchanged.status_code == 303 and site.store.settings() == SET_UP
    box = status_box(site.client.get("/ui/settings/access"))
    assert "Update successful" in box and "Nothing changed." in box
    saved = save(site, "access", **{"web-login-domain": "example.net", "web-admin-refresh-seconds": "120"})
    assert saved.status_code == 303 and saved.headers["location"] == BASE + "/settings/access"
    assert site.store.settings() == {**SET_UP, "web.login_domain": "example.net", "web.admin_refresh_seconds": 120}
    assert {k: v[1] for k, v in site.store.setting_info().items()} == {
        **{k: SETUP_BY for k in SET_UP}, "web.login_domain": "bjones", "web.admin_refresh_seconds": "bjones"}
    page = site.client.get("/ui/settings/access")
    assert "Settings saved (2): they will apply when Cisco UMB restarts" in status_box(page)
    assert "Saved, not yet applied: Login Domain, Administrator Refresh (seconds)" in words(page)
    assert site.cucm.requests == [] and site.state.axl.queries == []  # nothing that needs CUCM
    assert any("bjones saved “Configuration Site Access”: web.login_domain = 'example.net'" in r.getMessage()
               for r in caplog.records)  # logs: English
    assert site.state.cfg.web.login_domain == "example.test"  # the running service: until the restart


def test_values_are_checked_as_at_start_with_a_message_under_the_field(site):
    for page, changes, message in (
        ("access", {"web-timezone": "Mars/Olympus"}, "An IANA time zone like Europe/Paris"),
        ("access", {"web-admin-refresh-seconds": "400"}, "A number of seconds from 30 to 300."),
        ("access", {"web-admin-refresh-seconds": "10"}, "A number of seconds from 30 to 300."),
        ("access", {"web-admin-refresh-seconds": "soon"}, "A number of seconds from 30 to 300."),
        ("access", {"web-login-domain": "not a domain"}, "A domain name like example.net"),
        ("access", {"web-admin-groups": 'say "hi"'}, "without quotation marks"),
        ("cucm", {"cucm-publisher": "https://cucm.example.test/"}, "without https://, port or path"),
        ("cucm", {"cucm-api-user": "phone:dir"}, "Type the user ID of a CUCM application user"),
        ("cucm", {"cucm-axl-version": "15"}, "The AXL version is written like 15.0"),
        ("cucm", {"cucm-ca-pem": "not a certificate"}, "Paste one or more certificates in PEM format"),
        ("cucm", {"cucm-ca-pem": "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"},
         "is not a readable PEM certificate"),
    ):
        response = save(site, page, **changes)
        assert response.status_code == 400 and under_a_field(response, message), (changes, status_box(response))
        assert "Nothing was saved." in status_box(response)
    assert site.store.settings() == SET_UP and site.cucm.requests == [] and site.state.axl.queries == []


def test_a_setting_goes_back_to_its_default(site):
    site.store.set_settings({"cucm.axl_version": "14.0"}, by="jdoe")
    response = save(site, "access", revert="web.login_domain")
    assert response.status_code == 303
    # The other page's setting stays.
    assert site.store.settings() == {**without("web.login_domain"), "cucm.axl_version": "14.0"}
    text = words(site.client.get("/ui/settings/access"))
    assert re.search(r"Login Domain .*?Value: default ; in use until the restart: example\.test", text)
    assert site.cucm.requests == []
    # A connection setting back to its default is tested live first (with the password set for
    # this publisher and account).
    reverted = save(site, "cucm", revert="cucm.axl_version")
    assert reverted.status_code == 303, status_box(reverted)
    assert site.store.settings() == without("web.login_domain")
    assert site.cucm.sent()[0] == ("axl", "getCCMVersion", API_USER, PUBLISHER)


def test_a_page_saved_over_newer_settings_is_refused_with_the_fresh_values(site):
    shown = site.client.get("/ui/settings/access")
    site.store.set_settings({"web.login_domain": "example.org"}, by="jdoe")  # another admin, meanwhile
    response = site.client.post("/ui/settings/access/save",
                                data={**form_of(shown), "web-admin-refresh-seconds": "120"}, headers=ORIGIN)
    assert response.status_code == 409
    assert "These settings were changed meanwhile by jdoe: nothing was saved." in \
        status_box(response)
    assert re.search(r'id="web-login-domain" name="web-login-domain" type="text" value="example\.org"', response.text)
    assert site.store.settings() == {**SET_UP, "web.login_domain": "example.org"}
    assert save(site, "access", **{"web-admin-refresh-seconds": "120"}).status_code == 303  # from the fresh page
    assert site.store.settings() == {**SET_UP, "web.login_domain": "example.org", "web.admin_refresh_seconds": 120}


def test_the_service_must_be_able_to_start_with_what_is_saved(site):
    response = save(site, "cucm", **{"cucm-publisher": ""})
    assert response.status_code == 400 and under_a_field(response, "Type the publisher's name (FQDN) or IP address")
    # Its default is empty: going back to it would leave it empty.
    shown = site.client.get("/ui/settings/cucm")
    assert "Revert to the Default Value (the default: (empty))" in words(shown)
    reverted = site.client.post("/ui/settings/cucm/save", data={**form_of(shown), "revert": "cucm.publisher"},
                                headers=ORIGIN)
    assert reverted.status_code == 400 and "The CUCM publisher and Cisco UMB's AXL account must stay set" in \
        status_box(reverted)
    assert "Cisco UMB would restart in setup mode" in status_box(reverted)
    assert site.store.settings() == SET_UP and site.cucm.requests == []


def test_forms_need_a_session_their_origin_and_their_tokens(site):
    shown = site.client.get("/ui/settings/access")
    data = {**form_of(shown), "web-admin-refresh-seconds": "120"}
    assert site.client.post("/ui/settings/access/save", data=data,
                            headers={"Origin": "https://evil.example"}).status_code == 403
    assert site.client.post("/ui/settings/access/save", data={**data, "csrf": "nope"},
                            headers=ORIGIN).status_code == 403
    assert site.client.post("/ui/settings/access/save", data=data, headers=ORIGIN).status_code == 303
    resent = site.client.post("/ui/settings/access/save", data=data, headers=ORIGIN)  # a double click
    assert resent.status_code == 303 and site.store.setting_info()["web.admin_refresh_seconds"][1] == "bjones"
    anonymous = TestClient(site.client.app, base_url="https://testserver", headers={"X-Cisco-Umb-Https": "1"},
                           follow_redirects=False)
    assert anonymous.get("/ui/settings/cucm").headers["location"] == BASE + "/login"
    assert anonymous.post("/ui/settings/restart", data={}, headers=ORIGIN).headers["location"] == BASE + "/login"
    assert site.restarts == []


# ----- “CUCM Settings”: tested live ---------------------------------------------------------


def test_a_new_cucm_address_needs_the_password_typed_and_is_tested_before_it_is_saved(site):
    moved = save(site, "cucm", **{"cucm-publisher": "cucm-new.example.test"})
    assert moved.status_code == 400 and under_a_field(moved, "type the password again")
    assert site.cucm.requests == []  # the stored password never goes to another host
    saved = save(site, "cucm", **{"cucm-publisher": "cucm-new.example.test", "password": PASSWORD})
    assert saved.status_code == 303, status_box(saved)
    assert [r[:2] for r in site.cucm.requests][:1] == [("axl", "getCCMVersion")]
    assert {r[3] for r in site.cucm.requests} == {"cucm-new.example.test"}
    assert any(r[1] == "executeSQLQuery" for r in site.cucm.requests)  # who would be an admin, read with it
    assert site.store.settings() == {**SET_UP, "cucm.publisher": "cucm-new.example.test"}
    assert site.store.secret("cucm_password") == PASSWORD and site.store.secret_info("cucm_password")[1] == "bjones"
    page = site.client.get("/ui/settings/cucm")
    box = status_box(page)
    assert "Settings saved (1)" in box and settings.PASSWORD_SAVED in box
    assert "2 accounts will be able to log in to the configuration site." in box
    assert "AXL Account Password" in words(page).split("Saved, not yet applied:")[1]


def test_a_refused_password_saves_nothing_and_is_counted(site):
    for _ in range(API_USER_FAILURES):
        refused = save(site, "cucm", password=OTHER_PASSWORD)
        assert refused.status_code == 400 and "CUCM refuses the account cisco-umb-api or its password" in \
            status_box(refused)
        assert under_a_field(refused, "CUCM refuses the account") and "Nothing was saved." in status_box(refused)
    blocked = save(site, "cucm", password=PASSWORD)
    assert blocked.status_code == 429 and "Too many refused passwords" in status_box(blocked)
    assert len(site.cucm.requests) == API_USER_FAILURES
    assert site.store.secret("cucm_password") == PASSWORD and site.store.secret_info("cucm_password")[1] == \
        "setup (192.0.2.1)"
    # The same count as the login page's: the account is also an admin login.
    assert site.admin.throttle.wait(API_USER, "192.0.2.99", limit=API_USER_FAILURES) > 0


def test_a_new_password_alone_is_tested_and_saved(site, caplog):
    site.cucm.accounts[API_USER] = OTHER_PASSWORD  # changed in CUCM
    response = save(site, "cucm", password=OTHER_PASSWORD)
    assert response.status_code == 303, status_box(response)
    assert site.store.secret("cucm_password") == OTHER_PASSWORD and site.store.settings() == SET_UP
    assert all(r[3] == PUBLISHER for r in site.cucm.requests)
    page = site.client.get("/ui/settings/cucm")
    assert "Saved, not yet applied: AXL Account Password" in words(page)
    assert "Password: set in the database on" in words(page) and "by bjones" in words(page)
    assert any("bjones saved “CUCM Settings”: a new AXL Account Password" in r.getMessage() for r in caplog.records)


def test_the_password_is_write_only(site, monkeypatch):
    page = site.client.get("/ui/settings/cucm")
    field = re.search(r'<input id="password"[^>]*>', page.text).group(0)
    assert 'type="password"' in field and "value=" not in field and 'autocomplete="new-password"' in field
    refused = save(site, "cucm", password=OTHER_PASSWORD, **{"cucm-axl-version": "x"})  # refused for another field
    assert refused.status_code == 400 and "The password typed was not kept" in text_of(refused)
    with site.store._write(bump=False) as db:
        db.execute("DELETE FROM secret")
    monkeypatch.setenv("CISCO_UMB_CUCM_PASSWORD", PASSWORD)  # an environment variable: never read
    assert "Password: not set" in words(site.client.get("/ui/settings/cucm"))
    needed = save(site, "cucm", **{"cucm-axl-version": "14.0"})
    assert needed.status_code == 400 and under_a_field(needed, settings.PASSWORD_NEEDED)


def test_settings_that_need_no_test_are_saved_without_asking_cucm(site):
    response = save(site, "access", **{"web-admin-refresh-seconds": "300", "web-login-domain": ""})
    assert response.status_code == 303 and site.cucm.requests == [] and site.state.axl.queries == []
    assert site.store.settings() == {**SET_UP, "web.admin_refresh_seconds": 300, "web.login_domain": ""}


@pytest.mark.parametrize("fail, field, message", [
    ({"axl": 403}, "cucm-api-user", "give the account the roles “Standard AXL API Users”"),
    ({"sql": "fault"}, "cucm-api-user", "refuses its reading of the groups"),
])
def test_a_cucm_test_that_fails_saves_nothing(site, fail, field, message):
    site.cucm.fail = fail
    response = save(site, "cucm", **{"cucm-axl-version": "14.0"})
    assert response.status_code == 400 and message in status_box(response) and under_a_field(response, message)
    assert site.store.settings() == SET_UP


def test_test_connection_saves_nothing(site):
    response = save(site, "cucm", action="test", **{"cucm-publisher": "cucm-new.example.test", "password": PASSWORD})
    assert response.status_code == 200, status_box(response)
    assert "Connection to CUCM successful" in status_box(response) and "Nothing was saved." in status_box(response)
    assert "Bob Jones" in response.text  # who could log in, with these settings
    assert site.store.settings() == SET_UP and site.store.secret_info("cucm_password")[1] == SETUP_BY
    assert 'value="cucm-new.example.test"' in response.text  # what was typed, to save it now


def test_nobody_would_be_an_admin_with_that_cucm(site):
    site.cucm.app, site.cucm.end = [], []
    response = save(site, "cucm", **{"cucm-axl-version": "14.0"})
    assert response.status_code == 400 and settings.NOBODY in status_box(response)
    assert site.store.settings() == SET_UP


def test_the_admin_saving_is_warned_when_that_cucm_would_not_let_them_in(site):
    site.cucm.end = []  # bjones is not an admin on that CUCM
    response = save(site, "cucm", **{"cucm-axl-version": "14.0"})
    assert response.status_code == 303
    assert settings.LOCKOUT_AFTER.format(user="bjones") in status_box(site.client.get("/ui/settings/cucm"))
    assert site.store.settings() == {**SET_UP, "cucm.axl_version": "14.0"}


def test_the_certificate_presented_by_cucm_is_put_in_the_field(site, monkeypatch):
    async def presented(host, port=8443, timeout=10):
        assert host == "cucm-sub.example.test"
        return [certs.describe(der(LEAF)), certs.describe(der(CA))]

    monkeypatch.setattr(certs, "presented_chain", presented)
    response = save(site, "cucm", action="fetch", **{"cucm-publisher": "cucm-sub.example.test"})
    assert response.status_code == 200 and LEAF_SHA256 in response.text
    assert "Compare the SHA-256 fingerprint of the first line below" in status_box(response)
    assert "it is the only one Cisco UMB trusts" in status_box(response)
    assert "Certificates Presented by cucm-sub.example.test (Not Yet Trusted)" in words(response)
    field = re.search(r'<textarea id="cucm-ca-pem"[^>]*>(.*?)</textarea>', response.text, re.S).group(1)
    # CUCM's own certificate only (the one compared): not saved, not tested yet
    assert field.count("BEGIN CERTIFICATE") == 1 and site.store.settings() == SET_UP and site.cucm.requests == []
    saved = site.client.post("/ui/settings/cucm/save", data={**form_of(response), "password": PASSWORD},
                             headers=ORIGIN)
    assert saved.status_code == 303, status_box(saved)
    assert site.store.settings()["cucm.ca_pem"].count("BEGIN CERTIFICATE") == 1  # CUCM's own certificate only
    assert site.store.settings()["cucm.publisher"] == "cucm-sub.example.test"
    verify = site.cucm.built[0][2]["verify"]
    # CUCM's own certificate is trusted as itself: no CA in the store (the CA it sent is not trusted).
    assert verify.get_ca_certs() == [] and verify.cert_store_stats()["x509"] == 1


def test_a_page_without_a_certificate_or_a_password_ignores_those_actions(site):
    fetched = save(site, "access", action="fetch", **{"web-admin-refresh-seconds": "120"})
    assert fetched.status_code == 303  # saved instead: the page has no certificate to fetch
    tested = save(site, "access", action="test", password=OTHER_PASSWORD)
    assert tested.status_code == 303  # no password on this page: nothing tested, nothing kept
    assert site.store.settings() == {**SET_UP, "web.admin_refresh_seconds": 120}
    assert site.cucm.requests == [] and site.store.secret("cucm_password") == PASSWORD


# ----- “Configuration Site Access”: the groups read live ------------------------------------


def test_admin_groups_are_read_in_cucm_before_they_are_saved(site):
    nobody = save(site, "access", **{"web-admin-groups": "Empty Group"})
    assert nobody.status_code == 400 and settings.NOBODY in status_box(nobody)
    assert "No account: nobody could log in." in text_of(nobody)
    empty = save(site, "access", **{"web-admin-groups": "", "web-admin-users": ""})
    assert empty.status_code == 400 and "nobody could log in" in status_box(empty)
    site.cucm.end.append({"mapid": "3", "userid": "jdoe", "displayname": "J. Doe",
                          "groupname": "Cisco UMB Admins"})
    both = save(site, "access", **{"web-admin-groups": f"{SUPER}\nCisco UMB Admins"})
    assert both.status_code == 303
    assert site.store.settings() == {**SET_UP, "web.admin_groups": [SUPER, "Cisco UMB Admins"]}
    assert "3 accounts will be able to log in" in status_box(site.client.get("/ui/settings/access"))
    assert any("'standard ccm super users', 'cisco umb admins'" in q for q in site.state.axl.queries)  # read as typed


def test_an_admin_who_would_lose_access_is_warned_first(site):
    site.cucm.end.append({"mapid": "3", "userid": "jdoe", "displayname": "J. Doe",
                          "groupname": "Cisco UMB Admins"})
    warned = save(site, "access", **{"web-admin-groups": "Cisco UMB Admins"})
    assert warned.status_code == 200 and site.store.settings() == SET_UP
    assert settings.LOCKOUT.format(user="bjones") in status_box(warned) and "J. Doe" in warned.text
    assert 'name="confirm_lockout" value="1"' in warned.text
    confirmed = site.client.post("/ui/settings/access/save", data=form_of(warned), headers=ORIGIN)
    assert confirmed.status_code == 303
    assert site.store.settings() == {**SET_UP, "web.admin_groups": ["Cisco UMB Admins"]}


def test_admin_groups_cannot_be_read_without_axl(site):
    site.state.axl = None
    response = save(site, "access", **{"web-admin-users": "jdoe"})
    assert response.status_code == 400 and settings.NO_AXL in status_box(response)
    assert site.store.settings() == SET_UP
    other = save(site, "access", **{"web-login-domain": "example.net"})  # no admin change: nothing to read
    assert other.status_code == 303 and site.store.settings() == {**SET_UP, "web.login_domain": "example.net"}


# ----- “Restart Cisco UMB to Apply” ------------------------------------------------------


def restart(t, page):
    shown = t.client.get(f"/ui/settings/{page}")
    token = re.search(r'action="https://testserver/ui/settings/restart".*?name="form" value="([^"]+)"', shown.text,
                      re.S).group(1)
    csrf = re.search(r'name="csrf" value="([^"]+)"', shown.text).group(1)
    return t.client.post("/ui/settings/restart", data={"csrf": csrf, "form": token, "back": f"/settings/{page}"},
                         headers=ORIGIN)


def test_the_restart_applies_the_settings_and_logs_everyone_out(site, caplog):
    assert save(site, "access", **{"web-admin-refresh-seconds": "120"}).status_code == 303
    response = restart(site, "access")
    assert response.status_code == 200 and site.restarts == [True]
    text = words(response)
    assert "Cisco UMB is restarting to apply the saved settings" in text
    assert "Every session is closed, yours too" in text and "journalctl -u cisco-umb" in text
    assert f'{COOKIE}=""' in response.headers["set-cookie"]
    assert site.client.get("/ui/admins").headers["location"] == BASE + "/login"
    assert any("bjones asked for a restart" in r.getMessage() for r in caplog.records)


def test_a_restart_that_cannot_happen_here_says_how(site):
    site.state.on_restart = None
    assert save(site, "access", **{"web-admin-refresh-seconds": "120"}).status_code == 303
    response = restart(site, "access")
    assert response.status_code == 303 and response.headers["location"] == BASE + "/settings/access"
    assert "systemctl restart cisco-umb" in status_box(site.client.get("/ui/settings/access"))
    assert site.client.get("/ui/admins").status_code == 200  # still logged in


def test_the_page_says_when_the_saved_settings_cannot_be_read(site):
    site.store.set_settings({"web.admin_groups": [], "web.admin_users": []})
    page = site.client.get("/ui/settings/access")
    assert page.status_code == 200 and "do not give a valid configuration" in status_box(page)
    assert "The administration groups and accounts are both empty" in status_box(page)  # the page's words
    assert "web.admin_groups and web.admin_users" not in status_box(page)  # not config.py's

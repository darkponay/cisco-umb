"""Who may use the config page: read from CUCM's access control groups (step 1 of the admin-only design)."""

import argparse
import asyncio
import dataclasses
import logging

import pytest

from ciscoumb import cli, config
from ciscoumb.cucm import admins as adm
from ciscoumb.cucm import soap
from ciscoumb.server import ADMIN_MAX_AGE, State
from ciscoumb.store import Store
from tests.test_cli import EXAMPLE, EXAMPLE_SETTINGS, FakeContext

SUPER = "Standard CCM Super Users"

APP_ROWS = [
    {"mapid": "1", "userid": "axluser", "groupname": SUPER},
    {"mapid": "2", "userid": "svcAXL", "groupname": SUPER},
    {"mapid": "3", "userid": "axluser", "groupname": "Cisco UMB Admins"},
]
END_ROWS = [
    {"mapid": "4", "userid": "JDupont@Example.net", "firstname": "Jean", "lastname": "Dupont",
     "displayname": None, "groupname": "Cisco UMB Admins"},
]


class AdminAxl:
    """Answers the admin queries; records every query it is asked."""

    def __init__(self, app=APP_ROWS, end=END_ROWS, groups=(SUPER, "Cisco UMB Admins"), named_app=(), named_end=(),
                 roles=(), error=None):
        self.app, self.end, self.groups = list(app), list(end), list(groups)
        self.named_app, self.named_end, self.roles = list(named_app), list(named_end), list(roles)
        self.error = error
        self.queries = []

    async def sql_all(self, query, page_size=2000, *, key=None):
        self.queries.append(query)
        await asyncio.sleep(0)  # like a real request: other tasks run meanwhile
        if self.error is not None:
            raise self.error
        if "functionrole" in query:  # rows may say which query returns them ("_kind")
            kind = "application" if "FROM applicationuserdirgroupmap m" in query else "end"
            return [r for r in self.roles if r.get("_kind", kind) == kind]
        if "FROM applicationuserdirgroupmap" in query:
            return self.app
        if "FROM enduserdirgroupmap" in query:
            return self.end
        if "FROM dirgroup" in query:
            return [{"pk": str(i), "groupname": g} for i, g in enumerate(self.groups)]
        if "FROM applicationuser" in query:
            return self.named_app
        if "FROM enduser" in query:
            return self.named_end
        raise AssertionError(query)


# ----- names in the configuration and in SQL ------------------------------------


def test_sql_names_are_lower_cased_quoted_and_checked_again():
    assert adm.sql_names(["Standard CCM Super Users", "Cisco UMB Admins"]) == (
        "'standard ccm super users', 'cisco umb admins'"
    )
    for bad in ("x' OR '1'='1", 'a"b', "a\\b", "a\nb", "a\x7fb", "", "x" * 129):
        with pytest.raises(ValueError):
            adm.sql_names([bad])
    with pytest.raises(ValueError):
        adm.sql_names([])


def test_queries_are_paged_ordered_by_a_unique_key_and_never_formatted():
    for query in (adm.APP_ADMINS_SQL, adm.END_ADMINS_SQL, adm.APP_NAMED_SQL, adm.END_NAMED_SQL, adm.GROUPS_SQL,
                  adm.APP_ROLES_SQL, adm.END_ROLES_SQL):
        assert "SELECT {paging}" in query
        assert "pkid" in query.strip().splitlines()[-1] and "ORDER BY" in query
    assert "eu.status = 1" in adm.END_ADMINS_SQL and "eu.status = 1" in adm.END_NAMED_SQL  # active users only
    filled = adm._sql(adm.APP_ADMINS_SQL, "{groups}", [SUPER])
    assert "{paging}" in filled and "IN ('standard ccm super users')" in filled


def _load(tmp_path, settings=None, web_lines=""):
    """The bootstrap file's [web] `web_lines`, with the config page's `settings`."""
    path = tmp_path / "c.toml"
    path.write_text("[web]\n" + web_lines, encoding="utf-8")
    return config.load(path, {"cucm.publisher": "p", "cucm.api_user": "x", **(settings or {})})


def test_config_defaults_and_checks(tmp_path):
    web = _load(tmp_path).web
    assert web.admin_groups == (SUPER,) and web.admin_users == () and web.admin_refresh_seconds == 60
    web = _load(tmp_path, {"web.admin_groups": ["A", "a", " B "], "web.admin_users": ["axluser"]}).web
    assert web.admin_groups == ("A", "B") and web.admin_users == ("axluser",)  # duplicates ignoring case
    with pytest.raises(config.ConfigError, match="web.admin_groups.*quotes"):
        _load(tmp_path, {"web.admin_groups": ["x' OR 1=1 --"]})
    with pytest.raises(config.ConfigError, match="web.admin_users.*quotes"):
        _load(tmp_path, {"web.admin_users": ["a\\b"]})
    with pytest.raises(config.ConfigError, match="nobody could log in"):
        _load(tmp_path, {"web.admin_groups": []}, 'admin_base_url = "https://h.example.net/umb"\n')
    assert _load(tmp_path, {"web.admin_groups": []}).web.admin_groups == ()  # no config page: allowed
    with pytest.raises(config.ConfigError, match="admin_refresh_seconds must be at least 30"):
        _load(tmp_path, {"web.admin_refresh_seconds": 10})
    assert _load(tmp_path, {"web.admin_refresh_seconds": 300}).web.admin_refresh_seconds == 300
    with pytest.raises(config.ConfigError, match="at most 300: without a read of the admin list for 15 minutes"):
        _load(tmp_path, {"web.admin_refresh_seconds": 301})  # the list would go stale between reads
    assert config.load(EXAMPLE).web.admin_groups == (SUPER,)


# ----- building the list ----------------------------------------------------------


def test_rows_become_admins_of_both_kinds_with_their_groups():
    admins = adm.admins_from_rows(APP_ROWS, END_ROWS, groups=[SUPER, "Cisco UMB Admins"], now=0)
    assert [(a.kind, a.userid) for a in admins] == [
        ("application", "axluser"), ("application", "svcAXL"), ("end", "JDupont@Example.net")]
    axluser = admins.get("AXLUSER")
    assert axluser.groups == ("Cisco UMB Admins", "Standard CCM Super Users") and axluser.check == "AXL"
    jdupont = admins.get("jdupont@example.net")
    assert jdupont.userid == "JDupont@Example.net"  # CUCM's spelling is kept
    assert jdupont.display_name == "Jean Dupont" and jdupont.check == "UDS"
    assert admins.notes == ()


def test_an_id_of_both_kinds_is_left_out_and_noted():
    end = [*END_ROWS, {"mapid": "9", "userid": "AxlUser", "displayname": "Faux", "groupname": SUPER}]
    admins = adm.admins_from_rows(APP_ROWS, end, now=0)
    assert admins.get("axluser") is None and admins.get("svcaxl") is not None
    assert "axluser: exists as both an application user and an end user" in admins.notes[0]


def test_find_matches_exactly_first_then_adds_the_login_domain_for_end_users():
    admins = adm.admins_from_rows(APP_ROWS, END_ROWS, now=0)
    assert admins.find("AxlUser", "example.net").userid == "axluser"  # no domain appended to an app user
    assert admins.find("jdupont", "example.net").userid == "JDupont@Example.net"
    assert admins.find("jdupont", "") is None
    assert admins.find("jdupont@example.net", "example.org").userid == "JDupont@Example.net"
    # "name@domain" only designates an end user: an application user named like that is not matched
    app = [{"mapid": "1", "userid": "svc@example.net", "groupname": SUPER}]
    assert adm.admins_from_rows(app, [], now=0).find("svc", "example.net") is None


def test_named_accounts_and_missing_groups_are_reported():
    named_app = [{"pk": "1", "userid": "ccmadministrator"}]
    named_end = [{"pk": "2", "userid": "JDupont@Example.net", "displayname": "Jean Dupont"}]
    admins = adm.admins_from_rows(
        APP_ROWS, END_ROWS, named_app, named_end,
        groups=[SUPER, "Typo Group"], users=["CCMAdministrator", "JDupont@example.net", "gone"],
        group_rows=[{"groupname": SUPER}], now=0,
    )
    assert admins.get("ccmadministrator").named and admins.get("ccmadministrator").groups == ()
    both = admins.get("jdupont@example.net")
    assert both.named and both.groups == ("Cisco UMB Admins",)  # named AND in a group: one entry
    assert admins.notes == (
        "web.admin_users: 'gone' is not an active CUCM user",
        "web.admin_groups: CUCM has no access control group 'Typo Group': nobody can log in through it",
    )


def test_load_skips_queries_it_does_not_need():
    axl = AdminAxl()
    admins = asyncio.run(adm.load_admins(axl, (SUPER,), ()))
    assert len(admins) == 3 and len(axl.queries) == 3  # app members, end members, group check
    axl = AdminAxl(named_app=[{"pk": "1", "userid": "axluser"}])
    admins = asyncio.run(adm.load_admins(axl, (), ("axluser",)))
    assert [a.userid for a in admins] == ["axluser"] and len(axl.queries) == 2
    assert all("'axluser'" in q for q in axl.queries)


def test_roles_are_read_by_configured_names_never_by_ids_from_cucm():
    """A CUCM user ID may contain an apostrophe or a backslash: it must not go into SQL."""
    end = [{"mapid": "4", "userid": "o'brien@example.net", "displayname": "Pat O'Brien", "groupname": SUPER},
           {"mapid": "5", "userid": "DOM\\jdoe", "displayname": "J Doe", "groupname": SUPER}]
    roles = [
        {"_kind": "end", "userid": "o'brien@example.net", "rolename": "Standard CCM End Users"},
        {"_kind": "end", "userid": "DOM\\jdoe", "rolename": "Standard CCM End Users"},
        {"_kind": "end", "userid": "axluser", "rolename": "Standard CCM End Users"},  # end-user row, app admin: ignored
        {"_kind": "application", "userid": "axluser", "rolename": "Standard AXL API Access"},
        {"_kind": "application", "userid": "someone-else", "rolename": "Standard AXL API Access"},  # not an admin
    ]
    axl = AdminAxl(end=end, roles=roles)
    admins = asyncio.run(adm.load_admins(axl, (SUPER,), ("ccmadministrator",)))
    axl.queries.clear()
    found = asyncio.run(adm.admin_roles(axl, admins, (SUPER,), ("ccmadministrator",)))
    assert found["o'brien@example.net"] == ("Standard CCM End Users",)
    assert found["dom\\jdoe"] == ("Standard CCM End Users",)
    assert "someone-else" not in found
    assert found["axluser"] == ("Standard AXL API Access",)  # the end-user query does not give app users roles
    assert len(axl.queries) == 2
    for query in axl.queries:
        assert "brien" not in query and "jdoe" not in query  # only configured names in the SQL
        assert "LOWER(g2.name) IN ('standard ccm super users')" in query and "'ccmadministrator'" in query
    assert "eu.status = 1" in axl.queries[1]


def test_role_warnings_are_hints_only():
    admins = adm.admins_from_rows(APP_ROWS, END_ROWS, now=0)
    axluser, jdupont = admins.get("axluser"), admins.get("jdupont@example.net")
    assert adm.role_warning(axluser, ("Standard AXL API Access", "Standard CCMADMIN Administration")) is None
    assert adm.role_warning(axluser, ("Standard AXL Read Only API Access",)) is None
    assert "no AXL role" in adm.role_warning(axluser, ("Standard CCMADMIN Administration",))
    assert adm.role_warning(jdupont, ("Standard CCM End Users",)) is None
    assert "Standard CCM End Users" in adm.role_warning(jdupont, ())


def test_changes_for_the_log():
    old = adm.admins_from_rows(APP_ROWS, END_ROWS, now=0)
    new = adm.admins_from_rows(APP_ROWS[:1], [*END_ROWS, {"mapid": "5", "userid": "cwhite", "groupname": SUPER}], now=0)
    assert adm.changes(old, new) == "added cwhite; removed svcAXL"
    assert adm.changes(old, old) is None
    assert adm.changes(None, old).startswith("added axluser")


# ----- the service keeps the list -----------------------------------------------


def _state(tmp_path, axl, groups=(SUPER, "Cisco UMB Admins")):
    cfg = config.load(EXAMPLE, EXAMPLE_SETTINGS)
    web = config.WebConfig(**{**cfg.web.__dict__, "admin_groups": groups})
    cfg = dataclasses.replace(cfg, web=web, database=config.DatabaseConfig(tmp_path / "db"))
    return State(cfg, store=Store(tmp_path / "db"), axl=axl)


def test_state_admin_is_stale_until_read_and_after_max_age(tmp_path, monkeypatch):
    state = _state(tmp_path, AdminAxl())
    assert state.admin("axluser") is adm.STALE and not state.admin("axluser")  # never read: nobody
    asyncio.run(state.load_admins())
    assert state.admin("axluser").kind == "application"
    assert state.admin("axluser", "end") is None  # same ID, other kind: not that admin
    assert state.admin("nobody") is None
    clock = state.admins.loaded_at
    monkeypatch.setattr("ciscoumb.server.time.monotonic", lambda: clock + ADMIN_MAX_AGE + 1)
    assert state.admin("axluser") is adm.STALE
    state.store.close()


def test_a_failed_read_keeps_the_last_list(tmp_path):
    axl = AdminAxl()
    state = _state(tmp_path, axl)
    asyncio.run(state.load_admins())
    axl.error = soap.CucmRateLimited("throttled")
    with pytest.raises(soap.CucmRateLimited):
        asyncio.run(state.load_admins())
    assert len(state.admins) == 3
    state.store.close()


def _clock(monkeypatch, start=1000.0):
    now = [start]
    monkeypatch.setattr("ciscoumb.server.time.monotonic", lambda: now[0])
    monkeypatch.setattr("ciscoumb.cucm.admins.time.monotonic", lambda: now[0])
    return now


def test_callers_arriving_together_share_one_read_and_all_see_its_result(tmp_path, monkeypatch):
    """Three logins of an admin just added in CUCM: one read, and none of them is refused."""
    axl = AdminAxl()
    state = _state(tmp_path, axl)
    now = _clock(monkeypatch)
    asyncio.run(state.load_admins())
    now[0] += 11
    axl.end = [*END_ROWS, {"mapid": "5", "userid": "cwhite", "groupname": SUPER}]
    before = len(axl.queries)

    async def login():
        await state.reload_admins()
        return state.admin("cwhite")

    async def three_at_once():
        return await asyncio.gather(login(), login(), login())

    seen = asyncio.run(three_at_once())
    assert len(axl.queries) == before + 3  # one read (3 queries), not three reads
    assert all(a is not None and a.userid == "cwhite" for a in seen)
    state.store.close()


def test_reloads_are_rate_limited_and_failures_are_not_repeated(tmp_path, monkeypatch):
    axl = AdminAxl()
    state = _state(tmp_path, axl)
    now = _clock(monkeypatch)
    asyncio.run(state.reload_admins())
    assert len(axl.queries) == 3
    asyncio.run(state.reload_admins())
    assert len(axl.queries) == 3  # read less than 10 s ago
    axl.error = soap.CucmRateLimited("throttled")
    now[0] += 11
    asyncio.run(state.reload_admins())  # fails quietly, keeps the list
    asyncio.run(state.reload_admins())  # and is not repeated at once
    assert len(axl.queries) == 4 and len(state.admins) == 3
    state.store.close()


def test_a_reload_waiting_for_the_jobs_failing_read_does_not_read_again(tmp_path, monkeypatch):
    """CUCM down: a login that misses must not add a second slow read after the job's."""
    axl = AdminAxl(error=soap.CucmRateLimited("throttled"))
    state = _state(tmp_path, axl)
    _clock(monkeypatch)

    async def job_and_login():
        job = asyncio.create_task(state.load_admins())
        await asyncio.sleep(0)  # the job holds the lock and is reading
        await state.reload_admins()
        with pytest.raises(soap.CucmRateLimited):
            await job

    asyncio.run(job_and_login())
    assert len(axl.queries) == 1
    state.store.close()


def test_changes_and_notes_are_logged_once(tmp_path, caplog):
    axl = AdminAxl(groups=[SUPER])  # "Cisco UMB Admins" missing in CUCM
    state = _state(tmp_path, axl)
    caplog.set_level(logging.INFO, logger="ciscoumb.server")
    asyncio.run(state.load_admins())
    asyncio.run(state.load_admins())
    messages = [r.getMessage() for r in caplog.records]
    assert sum("3 account(s) may use the config page" in m for m in messages) == 1
    assert sum("no access control group 'Cisco UMB Admins'" in m for m in messages) == 1
    axl.app = APP_ROWS[:1]
    asyncio.run(state.load_admins())
    assert "admins: removed svcAXL" in caplog.records[-1].getMessage()
    state.store.close()


def test_the_job_runs_only_with_the_config_page(tmp_path):
    state = _state(tmp_path, AdminAxl())
    started = []

    async def fake_every(name, seconds, job, wake=None):
        started.append(name)

    async def run_once(s):
        s._every = fake_every
        await s.run()

    asyncio.run(run_once(state))
    assert "admins" in started  # the example config has admin_base_url
    cfg = state.cfg
    off = dataclasses.replace(cfg, web=config.WebConfig(**{**cfg.web.__dict__, "admin_base_url": ""}))
    state.store.close()
    state2 = State(off, store=Store(tmp_path / "db2"), axl=AdminAxl())
    started.clear()
    asyncio.run(run_once(state2))
    assert "admins" not in started
    state2.store.close()


# ----- command line ---------------------------------------------------------------


class AdminContext(FakeContext):
    def __init__(self, cfg, db, axl):
        super().__init__(cfg, db)
        self._axl = axl


def test_cisco_umb_admins_lists_accounts_check_method_and_warnings(tmp_path, capsys):
    cfg = config.load(EXAMPLE, EXAMPLE_SETTINGS)
    web = config.WebConfig(**{**cfg.web.__dict__, "admin_groups": (SUPER, "Typo Group"), "admin_users": ("gone",)})
    cucm = config.CucmConfig(**{**cfg.cucm.__dict__, "api_user": "axluser"})
    cfg = dataclasses.replace(cfg, cucm=cucm, web=web, database=config.DatabaseConfig(tmp_path / "db"))
    roles = [
        {"userid": "axluser", "rolename": "Standard AXL API Access"},
        {"userid": "JDupont@Example.net", "rolename": "Standard CCM End Users"},
    ]
    axl = AdminAxl(groups=[SUPER], roles=roles)
    ctx = AdminContext(cfg, tmp_path / "db", axl)

    async def go():
        try:
            return await cli.cmd_admins(cfg, argparse.Namespace(), ctx)
        finally:
            await ctx.aclose()

    assert asyncio.run(go()) == 0
    out = capsys.readouterr().out
    assert "Groups    Standard CCM Super Users, Typo Group" in out
    assert "axluser\n    application user, password checked by AXL" in out
    assert "NOTE: also Cisco UMB's own CUCM account" in out
    assert "svcAXL\n    application user, password checked by AXL, admin through: Standard CCM Super Users\n"\
        "    WARNING: no AXL role" in out
    assert "JDupont@Example.net  Jean Dupont\n    end user, password checked by UDS" in out
    assert "WARNING: web.admin_users: 'gone' is not an active CUCM user" in out
    assert "WARNING: web.admin_groups: CUCM has no access control group 'Typo Group'" in out


def test_cisco_umb_admins_still_lists_admins_when_roles_cannot_be_read(tmp_path, capsys):
    cfg = config.load(EXAMPLE, EXAMPLE_SETTINGS)
    cfg = dataclasses.replace(cfg, database=config.DatabaseConfig(tmp_path / "db"))

    class NoRoles(AdminAxl):
        async def sql_all(self, query, page_size=2000, *, key=None):
            if "functionrole" in query:
                raise soap.CucmFault("SOAP fault: Column (fkfunctionrole) not found")
            return await super().sql_all(query, page_size)

    ctx = AdminContext(cfg, tmp_path / "db", NoRoles(groups=[SUPER]))

    async def go():
        try:
            return await cli.cmd_admins(cfg, argparse.Namespace(), ctx)
        finally:
            await ctx.aclose()

    assert asyncio.run(go()) == 0
    out = capsys.readouterr().out
    assert "roles could not be read, so no role hints" in out
    assert "axluser\n    application user, password checked by AXL" in out and "no AXL role" not in out


def test_parser_knows_admins():
    args = cli._parser().parse_args(["admins"])
    assert args.func is cli.cmd_admins

"""Settings set on the config page (kept in the database; config.toml holds only the bootstrap
ones), CUCM's password from the database, the setup wizard's one-time code, setup mode and
the restart that applies saved settings."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import pytest

from ciscoumb import cli
from ciscoumb import config as config_mod
from ciscoumb.conditions import Unavailable
from ciscoumb.config import BOOTSTRAP, PAGE_SETTINGS, ConfigError
from ciscoumb.cucm import soap
from ciscoumb.secrets import SecretError, SecretRefused
from ciscoumb.server import LOG_REPEAT_SECONDS, RESTART_EXIT, State
from ciscoumb.store import Store, StoreError

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"


# CUCM as the setup wizard sets it on the config page (in the database).
CUCM = {"cucm.publisher": "cucm-pub.example.test", "cucm.api_user": "cisco-umb-api"}


def bootstrap(tmp_path):
    """A bootstrap file as the installer writes it (no CUCM setting: setup mode)."""
    path = tmp_path / "config.toml"
    path.write_text(f"""
[web]
admin_base_url = "https://svc.example.test/umb"
listen_socket = ""
[database]
path = "{(tmp_path / 'cisco-umb.db').as_posix()}"
""", encoding="utf-8")
    return path


def test_the_page_settings_and_the_bootstrap_ones_do_not_overlap():
    assert not set(PAGE_SETTINGS) & set(BOOTSTRAP)
    assert set(BOOTSTRAP) == {"database.path", "web.listen_socket", "web.listen_host", "web.listen_port",
                              "web.trusted_proxies", "web.admin_base_url"}
    assert "cucm.publisher" in PAGE_SETTINGS and "web.admin_groups" in PAGE_SETTINGS


def test_settings_come_from_the_database_and_say_where_they_come_from(tmp_path):
    path = bootstrap(tmp_path)
    cfg = config_mod.load(path, {"cucm.publisher": "cucm2.example.test", "web.admin_refresh_seconds": 120})
    assert cfg.cucm.publisher == "cucm2.example.test" and cfg.web.admin_refresh_seconds == 120
    assert cfg.origins["cucm.publisher"] == "database" and cfg.origins["cucm.api_user"] == "default"
    assert cfg.origins["web.timezone"] == "default"
    with pytest.raises(ConfigError, match="web.timezone: unknown time zone"):  # validated as at start
        config_mod.load(path, {"web.timezone": "Mars/Olympus"})
    with pytest.raises(ConfigError, match="may not set: database.path"):  # bootstrap settings stay in the file
        config_mod.load(path, {"database.path": "/tmp/x"})


def test_a_new_install_parses_without_cucm(tmp_path):
    cfg = config_mod.load(bootstrap(tmp_path))
    assert not cfg.cucm_set and cfg.cucm.publisher == "" and cfg.origins["cucm.publisher"] == "default"


def test_a_pasted_ca_certificate_is_checked(tmp_path):
    path = bootstrap(tmp_path)
    with pytest.raises(ConfigError, match="PEM certificates"):
        config_mod.load(path, {"cucm.ca_pem": "not a certificate"})


def test_the_store_keeps_settings_and_secrets_together(tmp_path):
    store = Store(tmp_path / "cisco-umb.db")
    try:
        store.set_settings({"cucm.publisher": "a.example.test", "web.admin_groups": ["G1"]}, by="setup",
                           secrets={"cucm_password": "pw"})
        assert store.settings() == {"cucm.publisher": "a.example.test", "web.admin_groups": ["G1"]}
        assert store.secret("cucm_password") == "pw" and store.setting_info()["cucm.publisher"][1] == "setup"
        store.set_settings({"cucm.publisher": None})  # back to the default
        assert "cucm.publisher" not in store.settings()
        with pytest.raises(StoreError):
            store.set_settings({}, secrets={"cucm_password": ""})
    finally:
        store.close()


def test_the_effective_configuration_reads_the_database(tmp_path):
    path = bootstrap(tmp_path)
    assert cli.effective_config(path).cucm.publisher == ""  # no database yet: the defaults
    store = Store(tmp_path / "cisco-umb.db")
    store.set_settings({"cucm.publisher": "other.example.test"})
    store.close()
    cfg = cli.effective_config(path)
    assert cfg.cucm.publisher == "other.example.test" and cfg.origins["cucm.publisher"] == "database"


def test_cucms_password_comes_from_the_database_only(tmp_path, monkeypatch):
    """Not from the environment, a systemd credential or a secrets folder: none of them is
    ever read."""
    path = bootstrap(tmp_path)
    cfg = config_mod.load(path, CUCM)
    old = tmp_path / "secrets"
    old.mkdir()
    (old / "cucm_password").write_text("from-file\n", encoding="utf-8")
    monkeypatch.setenv("CISCO_UMB_CUCM_PASSWORD", "from-env")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(old))
    store = Store(tmp_path / "cisco-umb.db")
    try:
        assert cli.cucm_password_origin(cfg, store) == "" and cli.setup_needs(cfg, store) == ["its password"]
        with pytest.raises(SecretError, match="set nowhere: Cisco UMB is in setup mode") as refused:
            cli.cucm_password(cfg, store)
        assert "secret" not in str(refused.value) and "from-" not in str(refused.value)
        assert cli.password_origin_text(cfg, store) == "not set"
        store.set_secret("cucm_password", "from-page", by="admin")
        assert cli.cucm_password(cfg, store) == "from-page" and cli.cucm_password_origin(cfg, store) == "database"
        assert cli.password_origin_text(cfg, store).startswith("set on the config page ")
        assert cli.password_origin_text(cfg, store).endswith(" by admin")
        with pytest.raises(ConfigError, match="setup-code"):  # CUCM not set up: no password to look for
            cli.cucm_password(config_mod.load(path), store)
    finally:
        store.close()


def test_a_setup_code_works_once_for_an_hour_and_wrong_ones_never_end_it(tmp_path):
    store = Store(tmp_path / "cisco-umb.db")
    try:
        assert not store.check_setup_code("anything") and not store.setup_code_valid()
        code = store.new_setup_code()
        assert len(code) == 19 and code.count("-") == 3 and store.setup_code_valid()
        assert store.check_setup_code(code.upper().replace("-", " "))  # case, spaces, dashes do not matter
        assert store.check_setup_code(code)  # still valid until the wizard ends
        store.use_setup_code()
        assert not store.check_setup_code(code)
        code = store.new_setup_code()
        for _ in range(20):  # wrong codes change nothing (the wizard limits them per address)
            assert not store.check_setup_code("wrong")
        assert store.check_setup_code(code) and store.setup_code_valid()
        code = store.new_setup_code(seconds=-1)  # expired
        assert not store.check_setup_code(code) and not store.setup_code_valid()
        first = store.new_setup_code()
        second = store.new_setup_code()
        assert not store.check_setup_code(first) and store.check_setup_code(second)  # one code at a time
        raw = store._read("SELECT digest FROM setup_code")[0]["digest"]
        assert second not in raw and second.replace("-", "") not in raw  # only its digest is kept
    finally:
        store.close()


def test_setup_mode_is_not_ready_and_runs_no_cucm_job(tmp_path):
    cfg = config_mod.load(bootstrap(tmp_path))
    store = Store(tmp_path / "cisco-umb.db")
    try:
        state = State(cfg, store=store, setup_mode=True)
        info = state.health()
        assert info["ready"] is False and info["setup_mode"] is True

        async def go():
            task = asyncio.create_task(state.run())
            await asyncio.sleep(0.2)
            task.cancel()

        asyncio.run(go())
        assert state.jobs == {}  # no job at all: each of them needs CUCM
    finally:
        store.close()


def test_a_restart_asked_for_by_the_config_page(tmp_path):
    cfg = config_mod.load(bootstrap(tmp_path), CUCM)
    store = Store(tmp_path / "cisco-umb.db")
    try:
        state = State(cfg, store=store)
        assert state.request_restart() is False  # nothing can restart it here (no serve())
        stopped = []
        state.on_restart = lambda: stopped.append(True)
        assert state.request_restart() is True and stopped and state.restart_requested
        assert RESTART_EXIT == 75
    finally:
        store.close()


def test_serve_starts_in_setup_mode_without_cucm(tmp_path, monkeypatch):
    import uvicorn

    from ciscoumb import server as server_module

    built = {}

    class Server:
        def __init__(self, config):
            self.should_exit = False

        def run(self):
            built["state"].request_restart()  # as the wizard's “Finish”

    def create_app(state, *, admin=None):
        built["state"], built["admin"] = state, admin
        return object()

    monkeypatch.setattr(server_module, "create_app", create_app)
    monkeypatch.setattr(uvicorn, "Server", Server)
    cfg = cli.effective_config(bootstrap(tmp_path))
    try:
        assert cli.serve(cfg) == RESTART_EXIT  # systemd starts it again, now set up
        assert built["state"].setup_mode and built["state"].axl is None and built["admin"] is not None
    finally:
        built["state"].store.close()


def test_the_example_configuration_still_loads():
    cfg = config_mod.load(EXAMPLE)  # the bootstrap settings only: CUCM is set by the setup wizard
    assert not cfg.cucm_set and all(cfg.origins[k] == "default" for k in PAGE_SETTINGS) and cfg.notes == ()


def test_refuse_root_only_for_a_database_of_another_user(tmp_path, monkeypatch):
    import os

    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    owned = tmp_path / "db"
    owned.mkdir()

    class Stat:
        st_uid = 1001

    real_stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda self, *a, **k: Stat() if self == owned else real_stat(self, *a, **k))
    with pytest.raises(ConfigError, match="not as root"):
        cli.refuse_root(owned / "cisco-umb.db")
    cli.refuse_root(tmp_path / "missing" / "cisco-umb.db")  # not there yet: nothing to spoil
    assert time.time() > 0


# ----- the jobs: a refused password, a server that cannot serve, a failure that lasts -----


class Stop(SecretRefused):  # a refusal with no safe time to try again: ends the job's loop
    pass


def job_state(tmp_path):
    cfg = config_mod.load(bootstrap(tmp_path), CUCM)
    return State(cfg, store=Store(tmp_path / "cisco-umb.db"))


def run_job(state, outcomes, *, seconds=0.01, during=None):
    """Run job "x" through State._every: each run raises the next of `outcomes` (None: it works),
    until Stop. The job wakes itself, so a wait after a refusal or an Unavailable ends at once.
    `during(state, i)` looks at the state before run i."""
    runs = []

    async def go():
        wake = asyncio.Event()

        async def job():
            i = len(runs)
            runs.append(i)
            if during is not None:
                during(state, i)
            wake.set()
            outcome = outcomes[i]
            if outcome is not None:
                raise outcome

        await asyncio.wait_for(state._every("x", seconds, job, wake=wake, wake_paused=True), timeout=10)

    asyncio.run(go())
    return runs


def messages(caplog, level=None):
    return [r.getMessage() for r in caplog.records if r.name == "ciscoumb.server" and (level is None or r.levelno == level)]


def test_a_job_waits_while_a_server_cannot_serve_and_says_so_once_per_reason(tmp_path, caplog):
    state = job_state(tmp_path)
    seen = {}

    def during(state, i):
        seen[i] = (dict(state.jobs.get("x", {})), state.health()["ready"])

    caplog.set_level(logging.INFO, logger="ciscoumb.server")
    outcomes = [Unavailable(0, "Unity Connection does not answer"), Unavailable(0, "Unity Connection does not answer"),
                Unavailable(0, "the mailbox store is dismounted"), None, Stop("refused")]
    try:
        assert run_job(state, outcomes, during=during) == [0, 1, 2, 3, 4]
    finally:
        state.store.close()
    info, ready = seen[1]
    assert info["waiting"] is True and info["reason"] == "Unity Connection does not answer" and ready is False
    assert "error" not in info and "paused" not in info  # waiting is not a failure, nor a refused password
    assert seen[3][0]["reason"] == "the mailbox store is dismounted"
    assert messages(caplog, logging.WARNING) == ["x refresh waiting: Unity Connection does not answer",
                                                 "x refresh waiting: the mailbox store is dismounted"]
    assert messages(caplog, logging.INFO) == ["x refresh works again"]
    assert "waiting" not in seen[4][0] and seen[4][1] is True  # it worked: ready again


def test_a_failing_job_is_logged_when_it_fails_when_the_failure_changes_and_then_hourly(tmp_path, caplog):
    state = job_state(tmp_path)

    def during(state, i):
        if i == 5:  # an hour has passed since the last line about it
            key, at = state._failing["x"]
            state._failing["x"] = (key, at - LOG_REPEAT_SECONDS - 1)

    caplog.set_level(logging.INFO, logger="ciscoumb.server")
    outcomes = [soap.CucmRateLimited(f"throttled, retry in {n}.{n} s") for n in range(3)]  # texts that change
    outcomes += [ValueError("bad answer"), ValueError("bad answer again"), ValueError("bad answer still"), Stop("x")]
    try:
        run_job(state, outcomes, during=during)
        failed = dict(state.jobs["x"])
    finally:
        state.store.close()
    assert messages(caplog, logging.WARNING) == [
        "x refresh failed: throttled, retry in 0.0 s",  # the first failure
        "x refresh failed: bad answer",  # another failure
        "x refresh still failing (6 times): bad answer still",  # an hour later
    ]
    assert failed["stopped"] is True and "failures" not in failed


def test_a_job_counts_its_failures_and_forgets_them_once_it_works(tmp_path):
    state = job_state(tmp_path)
    seen = {}

    def during(state, i):
        seen[i] = dict(state.jobs.get("x", {}))

    try:
        run_job(state, [ValueError("a"), ValueError("b"), None, Stop("x")], during=during)
    finally:
        state.store.close()
    assert seen[1]["failures"] == 1 and seen[2]["failures"] == 2 and seen[2]["error"] == "b"
    assert "failures" not in seen[3] and "error" not in seen[3] and "ok_at" in seen[3]


def test_a_refused_password_says_who_refused_it_and_health_lists_the_job_by_it(tmp_path):
    state = job_state(tmp_path)
    seen = {}

    def during(state, i):
        seen[i] = (dict(state.jobs.get("x", {})), state.health())

    try:
        run_job(state, [soap.CucmAuthError("refused", retry_in=0.0), Stop("x")], during=during)
    finally:
        state.store.close()
    info, health = seen[1]
    assert info["paused"] is True and info["refused_by"] == "cucm"
    assert health["paused (CUCM refused the password, retried every 35 minutes)"] == ["x"]
    assert health["ready"] is False

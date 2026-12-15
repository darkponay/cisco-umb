import os
import sqlite3
import stat

import pytest

from ciscoumb.store import MIGRATIONS, Store, StoreError


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "cisco-umb.db")
    yield s
    s.close()


def test_a_new_database_has_the_tables_of_migration_1(store):
    """Until the first install there is exactly one migration (edited in place), and it makes
    the generic tables only: the settings, the passwords, the setup code and the logins."""
    db = store._db
    assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) == 1
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    assert {name: [r[1] for r in db.execute(f"PRAGMA table_info({name})")] for name in tables} == {
        "last_login": ["userid", "at", "address"],
        "login_failure": ["userid", "count", "last_at"],
        "meta": ["key", "value"],
        "secret": ["name", "value", "set_at", "set_by"],
        "setting": ["key", "value", "set_at", "set_by"],
        "setup_code": ["id", "digest", "expires_at", "tries_left"],
    }
    assert store.data_version() == 0


def test_only_the_writes_the_service_reloads_bump_the_version(store):
    """Settings, passwords, the setup code and logins apply at a restart, or are read when
    needed: they never bump data_version (the running service reloads on it)."""
    store.set_settings({"web.timezone": "Europe/Paris"}, by="bjones", secrets={"cucm_password": "pw"})
    store.set_secret("cucm_password", "pw2")
    store.check_setup_code(store.new_setup_code())
    store.use_setup_code()
    store.record_login_failure("BJones", 1, 2e9)
    store.clear_login_failure("bjones")
    store.record_login("bjones", "2026-11-30T08:00:00+00:00", "192.0.2.7")
    assert store.data_version() == 0
    with store._write():
        pass
    assert store.data_version() == 1


def test_reopen_keeps_data(tmp_path):
    path = tmp_path / "cisco-umb.db"
    s = Store(path)
    s.set_settings({"web.timezone": "Europe/Paris"}, secrets={"cucm_password": "pw"})
    s.close()
    s = Store(path)
    assert s.settings() == {"web.timezone": "Europe/Paris"} and s.secret("cucm_password") == "pw"
    s.close()


def test_failed_write_changes_nothing(store):
    store.set_settings({"cucm.publisher": "a.example.test"})
    with pytest.raises(StoreError, match="cannot be empty"):
        store.set_settings({"cucm.publisher": "b.example.test", "web.timezone": "UTC"},
                           secrets={"cucm_password": ""})
    assert store.settings() == {"cucm.publisher": "a.example.test"} and store.secret("cucm_password") is None


def test_logins_and_failure_streaks_are_kept_by_casefolded_user_id(store):
    assert store.record_login("BJones", "2026-11-30T08:00:00+00:00", "192.0.2.7") is None  # the first one
    assert store.record_login("bjones", "2026-11-30T09:00:00+00:00", "192.0.2.8") == (
        "2026-11-30T08:00:00+00:00", "192.0.2.7")  # the one before
    store.record_login_failure("JDoe", 1, 100.0)
    store.record_login_failure("jdoe", 2, 200.0)
    store.record_login_failure("asmith", 1, 50.0)
    assert sorted(store.login_failures(0)) == [("asmith", 1, 50.0), ("jdoe", 2, 200.0)]
    assert store.login_failures(100.0) == [("jdoe", 2, 200.0)]  # older streaks are deleted
    assert store._read("SELECT COUNT(*) FROM login_failure")[0][0] == 1
    store.clear_login_failure("JDOE")
    assert store.login_failures(0) == []


def test_two_stores_on_one_new_file_migrate_once(tmp_path):
    a, b = Store(tmp_path / "x.db"), Store(tmp_path / "x.db")
    a.set_settings({"web.timezone": "Europe/Paris"})
    assert b.settings() == {"web.timezone": "Europe/Paris"}
    a.close()
    b.close()


def test_concurrent_first_opens(tmp_path):
    import threading

    errors = []

    def open_and_close(path):
        try:
            Store(path).close()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    for n in range(10):
        path = tmp_path / f"c{n}.db"
        threads = [threading.Thread(target=open_and_close, args=(path,)) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []


def test_database_folder_that_cannot_be_created(tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    with pytest.raises(StoreError, match="cannot create the database folder"):
        Store(blocker / "cisco-umb.db")


def test_the_database_is_readable_by_cisco_umb_only(tmp_path):
    path = tmp_path / "cisco-umb.db"
    Store(path).close()
    os.chmod(path, 0o644)
    s = Store(path)  # opened again: made private (it holds passwords)
    try:
        if os.name == "posix":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        s.close()


def test_a_database_of_a_newer_version_is_refused_and_left_as_it_is(tmp_path):
    path = tmp_path / "cisco-umb.db"
    Store(path).close()
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
    db.close()
    with pytest.raises(StoreError, match="created by a newer version of Cisco UMB"):
        Store(path)
    db = sqlite3.connect(path)
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS) + 1
    finally:
        db.close()

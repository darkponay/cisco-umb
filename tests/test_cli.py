import argparse
import asyncio
import dataclasses
from pathlib import Path

from ciscoumb import cli, config

EXAMPLE = Path(__file__).resolve().parents[1] / "config.example.toml"
# The settings the tests' Cisco UMB has on its config page (the database's): the example file
# holds only the bootstrap settings.
EXAMPLE_SETTINGS = {
    "cucm.publisher": "cucm-pub.example.net",
    "cucm.api_user": "cisco-umb-api",
}


class FakeAxl:
    """CUCM's AXL as the commands read it: every SQL query is recorded, and answered with `rows`
    (none by default)."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.queries = []

    async def sql_all(self, query, page_size=2000, *, key=None):
        self.queries.append(query)
        return list(self.rows)


class FakeContext(cli.Context):
    def __init__(self, cfg, db):
        super().__init__(cfg)
        self._axl = FakeAxl()
        self._db = db

    def cucm_missing(self):
        return []  # CUCM is the fake one: set up (no password needed)

    async def aclose(self):
        if self._store is not None:
            self._store.close()


def make(tmp_path):
    cfg = config.load(EXAMPLE, EXAMPLE_SETTINGS)
    cfg = dataclasses.replace(cfg, database=config.DatabaseConfig(tmp_path / "db"))
    return cfg, FakeContext(cfg, tmp_path / "db")


def run(func, cfg, ctx, **kw):
    async def go():
        try:
            return await func(cfg, argparse.Namespace(**kw), ctx)
        finally:
            await ctx.aclose()

    return asyncio.run(go())


def test_main_reports_config_errors(tmp_path, capsys):
    bad = tmp_path / "c.toml"
    bad.write_text('[web]\nadmin_base_url = "http://svc.example.net/umb"\n', encoding="utf-8")
    assert cli.main(["-c", str(bad), "check"]) == 2
    assert "web.admin_base_url must be an https:// address" in capsys.readouterr().err

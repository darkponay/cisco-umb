"""Checking an application user's password: one AXL request as that account (admin-only step 2)."""

import argparse
import asyncio
import base64
import dataclasses

import httpx
import pytest

from ciscoumb import cli, config
from ciscoumb.cucm import logins
from ciscoumb.cucm.logins import ACCEPTED, INVALID, NO_ROLE, REFUSED, AxlLogin, LoginError
from ciscoumb.cucm.uds import UdsNoAccess, UdsUser
from tests.test_admins import APP_ROWS, SUPER, AdminAxl, AdminContext
from tests.test_cli import EXAMPLE, EXAMPLE_SETTINGS

VERSION_OK = (
    '<?xml version="1.0"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
    "<soapenv:Body><ns:getCCMVersionResponse xmlns:ns=\"http://www.cisco.com/AXL/API/15.0\"><return>"
    "<componentVersion><version>15.0.1.13900(52)</version></componentVersion>"
    "</return></ns:getCCMVersionResponse></soapenv:Body></soapenv:Envelope>"
)


class Cucm:
    """A fake AXL endpoint: answers with `respond(request)` and records every request."""

    def __init__(self, respond):
        self.respond = respond
        self.requests = []

    def transport(self):
        def handler(request):
            self.requests.append(request)
            return self.respond(request)

        return httpx.MockTransport(handler)

    def login(self):
        return AxlLogin("cucm.test", version="15.0", transport=self.transport())


def check(cucm, userid="axluser", password="s3cret"):
    return asyncio.run(cucm.login().check(userid, password))


def test_200_with_a_version_is_accepted():
    cucm = Cucm(lambda r: httpx.Response(200, text=VERSION_OK))
    result = check(cucm)
    assert result.outcome == ACCEPTED and result.accepted and result.cucm_version == "15.0.1.13900(52)"
    assert len(cucm.requests) == 1


def test_the_request_is_getccmversion_as_the_typed_account():
    cucm = Cucm(lambda r: httpx.Response(200, text=VERSION_OK))
    check(cucm, "axluser", "pässwörd")  # CUCM's Tomcat reads Basic credentials as ISO-8859-1
    request = cucm.requests[0]
    assert str(request.url) == "https://cucm.test:8443/axl/" and request.method == "POST"
    assert request.headers["Authorization"] == "Basic " + base64.b64encode("axluser:pässwörd".encode("latin-1")).decode()
    assert request.headers["SOAPAction"] == '"CUCM:DB ver=15.0 getCCMVersion"'
    assert request.headers["Content-Type"] == "text/xml; charset=utf-8"
    body = request.content.decode()
    assert "<ns:getCCMVersion>" in body and 'xmlns:ns="http://www.cisco.com/AXL/API/15.0"' in body
    assert "pässwörd" not in body and "s3cret" not in body


@pytest.mark.parametrize(
    ("status", "outcome"),
    [(401, REFUSED), (403, NO_ROLE)],
)
def test_401_is_refused_and_403_is_no_role(status, outcome):
    cucm = Cucm(lambda r: httpx.Response(status))
    result = check(cucm)
    assert result.outcome == outcome and not result.accepted and result.sent
    assert len(cucm.requests) == 1


@pytest.mark.parametrize("status", [404, 500, 503, 302])
def test_other_answers_are_errors_delivered_and_never_retried(status):
    headers = {"Location": "https://cucm.test:8443/ccmadmin/"} if status == 302 else {}
    cucm = Cucm(lambda r: httpx.Response(status, headers=headers))
    with pytest.raises(LoginError) as exc:
        check(cucm)
    assert exc.value.delivered and str(status) in str(exc.value)
    assert len(cucm.requests) == 1  # no retry (AxlClient retries 404 and 503: not used here)


@pytest.mark.parametrize(
    "text", ["not xml", "<?xml version='1.0'?><Envelope><Body><nothing/></Body></Envelope>",
             "<?xml version='1.0'?><Envelope><Body><version>  </version></Body></Envelope>"]
)
def test_an_unclear_200_is_never_accepted(text):
    cucm = Cucm(lambda r: httpx.Response(200, text=text))
    with pytest.raises(LoginError) as exc:
        check(cucm)
    assert exc.value.delivered and len(cucm.requests) == 1


def test_no_connection_means_not_delivered_but_a_timeout_after_sending_means_delivered():
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    def silent(request):
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(LoginError) as exc:
        check(Cucm(refuse))
    assert exc.value.delivered is False
    cucm = Cucm(silent)
    with pytest.raises(LoginError) as exc:
        check(cucm)
    assert exc.value.delivered is True and len(cucm.requests) == 1


@pytest.mark.parametrize(
    ("userid", "password"),
    [("", "x"), ("a:b", "x"), ("a/b", "x"), ("a\x00b", "x"), ("x" * 257, "x"),
     ("axluser", ""), ("axluser", "a\nb"), ("axluser", "\x7f"), ("axluser", "x" * 257)],
)
def test_invalid_ids_or_passwords_send_nothing(userid, password):
    cucm = Cucm(lambda r: httpx.Response(200, text=VERSION_OK))
    result = check(cucm, userid, password)
    assert result.outcome == INVALID and not result.sent and not result.accepted
    assert cucm.requests == []


def test_each_check_uses_a_new_client_without_cookies():
    """No AXL session cookie from one person's check is ever sent with another's."""
    cucm = Cucm(lambda r: httpx.Response(200, text=VERSION_OK, headers={"Set-Cookie": "JSESSIONID=abc; Path=/axl"}))
    login = cucm.login()

    async def two():
        await login.check("axluser", "one")
        await login.check("svcAXL", "two")

    asyncio.run(two())
    assert len(cucm.requests) == 2 and "cookie" not in cucm.requests[1].headers


def test_valid_password():
    assert logins.valid_password("Exemple de mot-de-passe 9 é")
    assert not logins.valid_password("") and not logins.valid_password("a\tb") and not logins.valid_password("x" * 257)


# ----- cisco-umb admins test USERID -----------------------------------------------


class FakeAxlLogin:
    def __init__(self, outcome=ACCEPTED):
        self.outcome = outcome
        self.calls = []

    async def check(self, userid, password):
        self.calls.append((userid, password))
        return logins.LoginResult(self.outcome, "15.0.1" if self.outcome == ACCEPTED else None)


class FakeUds:
    def __init__(self, user=None, no_access=False):
        self.user, self.no_access = user, no_access
        self.calls = []

    async def authenticate(self, userid, password):
        self.calls.append((userid, password))
        if self.no_access:
            raise UdsNoAccess(userid)
        return self.user


END_ADMIN = [{"mapid": "4", "userid": "jdupont@example.net", "displayname": "Jean Dupont", "groupname": SUPER}]


def run_test(monkeypatch, tmp_path, userid, checker, password="s3cret", tty=True, end=(), app=APP_ROWS):
    cfg = config.load(EXAMPLE, EXAMPLE_SETTINGS)
    web = config.WebConfig(**{**cfg.web.__dict__, "login_domain": "example.net"})
    cucm = config.CucmConfig(**{**cfg.cucm.__dict__, "api_user": "axluser"})
    cfg = dataclasses.replace(cfg, cucm=cucm, web=web, database=config.DatabaseConfig(tmp_path / "db"))
    asked = []

    def fake_getpass(prompt):
        asked.append(prompt)
        return password

    monkeypatch.setattr(cli.getpass, "getpass", fake_getpass)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: tty, raising=False)
    monkeypatch.setattr(cli, "_password_checker", lambda cfg, kind: checker)
    ctx = AdminContext(cfg, tmp_path / "db", AdminAxl(app=app, end=list(end), groups=[SUPER]))

    async def go():
        try:
            return await cli.cmd_admins_test(cfg, argparse.Namespace(userid=userid), ctx)
        finally:
            await ctx.aclose()

    return asyncio.run(go()), asked


def test_cli_checks_an_application_admin_by_axl_once(monkeypatch, tmp_path, capsys):
    axl = FakeAxlLogin()
    code, asked = run_test(monkeypatch, tmp_path, "AXLUSER", axl)
    out = capsys.readouterr().out
    assert code == 0 and axl.calls == [("axluser", "s3cret")]  # CUCM's spelling, once
    assert asked == ["Password of axluser (empty: cancel): "]
    assert "password checked by AXL" in out and "counts as a" in out and "Cisco UMB's own CUCM account" in out
    assert "accepted by CUCM, CUCM 15.0.1" in out


@pytest.mark.parametrize(
    ("outcome", "text"),
    [(REFUSED, "refused by CUCM"), (NO_ROLE, '"Standard AXL API Access"')],
)
def test_cli_reports_a_refusal(monkeypatch, tmp_path, capsys, outcome, text):
    code, _ = run_test(monkeypatch, tmp_path, "svcAXL", FakeAxlLogin(outcome))
    assert code == 1 and text in capsys.readouterr().out


def test_cli_checks_an_end_user_admin_by_uds_with_the_login_domain(monkeypatch, tmp_path, capsys):
    uds = FakeUds(UdsUser("jdupont@example.net", "Jean Dupont"))
    code, _ = run_test(monkeypatch, tmp_path, "jdupont", uds, end=END_ADMIN)
    out = capsys.readouterr().out
    assert code == 0 and uds.calls == [("jdupont@example.net", "s3cret")]
    assert "password checked by UDS" in out and "accepted by CUCM (Jean Dupont)" in out
    uds = FakeUds(no_access=True)
    code, _ = run_test(monkeypatch, tmp_path, "jdupont", uds, end=END_ADMIN)
    assert code == 1 and '"Standard CCM End Users"' in capsys.readouterr().out


def test_cli_warnings_depend_on_the_kind_and_the_roles(monkeypatch, tmp_path, capsys):
    run_test(monkeypatch, tmp_path, "axluser", FakeAxlLogin())  # the fake CUCM gives no roles at all
    out = capsys.readouterr().out
    assert "WARNING: no AXL role" in out and "credential policy" in out and "AD or LDS" not in out
    run_test(monkeypatch, tmp_path, "jdupont", FakeUds(UdsUser("jdupont@example.net", "J")), end=END_ADMIN)
    out = capsys.readouterr().out
    assert "with the directory (AD or LDS)" in out and "5 failures" not in out


@pytest.mark.parametrize(
    ("userid", "end"),
    [("corp\\jdupont", [{"mapid": "4", "userid": "corp\\jdupont", "groupname": SUPER}]), ("svc:cisco-umb", ())],
)
def test_cli_asks_nothing_for_an_id_cisco_umb_cannot_check(monkeypatch, tmp_path, capsys, userid, end):
    """Such an ID is refused by the checks before sending: say so instead of 'refused by CUCM'."""
    checker = FakeAxlLogin()
    app = [*APP_ROWS, {"mapid": "8", "userid": "svc:cisco-umb", "groupname": SUPER}]
    code, asked = run_test(monkeypatch, tmp_path, userid, checker, end=end, app=app)
    assert code == 1 and asked == [] and checker.calls == []
    assert "Cisco UMB cannot check this CUCM user ID" in capsys.readouterr().err


def test_cisco_umb_admins_warns_about_an_id_cisco_umb_cannot_check(tmp_path, capsys):
    cfg = config.load(EXAMPLE, EXAMPLE_SETTINGS)
    cfg = dataclasses.replace(cfg, database=config.DatabaseConfig(tmp_path / "db"))
    end = [{"mapid": "4", "userid": "corp\\jdupont", "displayname": "J Dupont", "groupname": SUPER}]
    ctx = AdminContext(cfg, tmp_path / "db", AdminAxl(end=end, groups=[SUPER]))

    async def go():
        try:
            return await cli.cmd_admins(cfg, argparse.Namespace(), ctx)
        finally:
            await ctx.aclose()

    asyncio.run(go())
    block = capsys.readouterr().out.split("corp\\jdupont  J Dupont\n", 1)[1]
    assert "WARNING: Cisco UMB cannot check this CUCM user ID" in block.split("\n\n")[0]


def test_cli_asks_no_password_for_a_non_admin(monkeypatch, tmp_path, capsys):
    axl = FakeAxlLogin()
    code, asked = run_test(monkeypatch, tmp_path, "mallory", axl)
    assert code == 1 and asked == [] and axl.calls == []
    assert "not an admin" in capsys.readouterr().err


def test_cli_sends_nothing_when_cancelled_or_invalid(monkeypatch, tmp_path, capsys):
    axl = FakeAxlLogin()
    code, _ = run_test(monkeypatch, tmp_path, "axluser", axl, password="")
    assert code == 1 and axl.calls == [] and "cancelled: nothing sent" in capsys.readouterr().out
    code, _ = run_test(monkeypatch, tmp_path, "axluser", axl, password="a\x01b")
    assert code == 1 and axl.calls == [] and "not sent" in capsys.readouterr().out


def test_cli_needs_a_terminal(monkeypatch, tmp_path):
    with pytest.raises(config.ConfigError, match="terminal"):
        run_test(monkeypatch, tmp_path, "axluser", FakeAxlLogin(), tty=False)


def test_parser_knows_admins_test():
    args = cli._parser().parse_args(["admins", "test", "axluser"])
    assert args.func is cli.cmd_admins_test and args.userid == "axluser"
    assert cli._parser().parse_args(["admins"]).func is cli.cmd_admins

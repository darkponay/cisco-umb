"""A password that CUCM refuses is never sent again at once: each refused attempt
counts toward the account's lockout (the account may also be an admin's login)."""

import asyncio

import httpx
import pytest

from ciscoumb.cucm import soap
from ciscoumb.cucm.axl import AxlClient
from ciscoumb.secrets import SecretRefused
from tests.test_web import make_state


def cucm_pair(handler):
    """Two AXL clients of the same API user, sharing one AuthGuard."""
    guard = soap.AuthGuard()
    transport = httpx.MockTransport(handler)
    axl = AxlClient("cucm.test", "u", "p", transport=transport, retry_delay=0, guard=guard)
    other = AxlClient("cucm.test", "u", "p", transport=transport, retry_delay=0, guard=guard)
    return axl, other


def test_cucm_refusal_stops_every_client_of_the_guard():
    calls = []

    def handler(request: httpx.Request):
        calls.append(request.url.path)
        return httpx.Response(401)

    async def go():
        axl, other = cucm_pair(handler)
        try:
            with pytest.raises(soap.CucmAuthError):
                await axl.sql("SELECT 1 FROM device")
            with pytest.raises(soap.CucmAuthError, match="not sent again"):
                await axl.sql("SELECT 1 FROM device")
            with pytest.raises(soap.CucmAuthError, match="not sent again"):
                await other.ccm_version()
        finally:
            await axl.aclose()
            await other.aclose()

    asyncio.run(go())
    assert calls == ["/axl/"]  # one refused request in all


def test_requests_running_together_send_one_refused_password():
    calls = []

    async def handler(request: httpx.Request):
        calls.append(request.url.path)
        await asyncio.sleep(0.1)  # all requests are started before the first answer
        return httpx.Response(401)

    async def go():
        axl, other = cucm_pair(handler)
        try:
            results = await asyncio.gather(
                axl.sql("SELECT 1 FROM device"),
                other.sql("SELECT 1 FROM device"),
                other.ccm_version(),
                return_exceptions=True,
            )
        finally:
            await axl.aclose()
            await other.aclose()
        return results

    results = asyncio.run(go())
    assert all(isinstance(r, soap.CucmAuthError) for r in results)
    assert len(calls) == 1


def test_missing_role_is_not_a_refused_password():
    calls = []

    def handler(request: httpx.Request):
        calls.append(1)
        return httpx.Response(403)

    async def go():
        axl, other = cucm_pair(handler)
        try:
            for _ in range(2):
                with pytest.raises(soap.CucmForbidden) as info:
                    await axl.sql("SELECT 1 FROM device")
                assert not isinstance(info.value, SecretRefused)
        finally:
            await axl.aclose()
            await other.aclose()

    asyncio.run(go())
    assert len(calls) == 2  # retried: the password was accepted


def test_job_stops_on_refused_password_and_health_says_so(tmp_path):
    state = make_state(tmp_path)
    runs = []

    class Refused(SecretRefused):  # a refusal with no safe time to try again
        pass

    async def job():
        runs.append(1)
        raise Refused("the server refused the password of x")

    assert state.health()["ready"] is True
    asyncio.run(asyncio.wait_for(state._every("x", 0.01, job), timeout=2))  # returns instead of looping
    assert runs == [1]
    assert state.jobs["x"]["stopped"] is True and "refused" in state.jobs["x"]["error"]
    health = state.health()
    assert health["ready"] is False and health["stopped (password refused, restart needed)"] == ["x"]
    state.store.close()

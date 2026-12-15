import asyncio

import httpx
import pytest

from ciscoumb.cucm import soap
from ciscoumb.cucm.axl import AxlClient

SQL_RESPONSE = b"""<?xml version="1.0" encoding="UTF-8"?>
<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">
 <soapenv:Body>
  <ns:executeSQLQueryResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0">
   <return>
    <row><devicename>SEP001122334455</devicename><dnpattern>7115</dnpattern><e164mask>+33199007115</e164mask></row>
    <row><devicename>SEP001122334455</devicename><dnpattern>7116</dnpattern><e164mask/></row>
   </return>
  </ns:executeSQLQueryResponse>
 </soapenv:Body>
</soapenv:Envelope>"""

VERSION_RESPONSE = b"""<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>
<ns:getCCMVersionResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0"><return><componentVersion>
<version>15.0.1.13901(2)</version></componentVersion></return></ns:getCCMVersionResponse></soapenv:Body></soapenv:Envelope>"""

FAULT_RESPONSE = b"""<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>
<soapenv:Fault><faultcode>soapenv:Server</faultcode><faultstring>Column (foo) not found</faultstring></soapenv:Fault>
</soapenv:Body></soapenv:Envelope>"""


def client(handler, **kw):
    return AxlClient("cucm.test", "u", "p", transport=httpx.MockTransport(handler), retry_delay=0, **kw)


def test_sql_request_and_rows():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["action"] = request.headers["SOAPAction"]
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = request.content.decode()
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            return await axl.sql("SELECT a FROM b WHERE c < 1")

    rows = asyncio.run(go())
    assert seen["url"] == "https://cucm.test:8443/axl/"
    assert seen["action"] == '"CUCM:DB ver=15.0 executeSQLQuery"'
    assert seen["auth"].startswith("Basic ")
    assert "http://www.cisco.com/AXL/API/15.0" in seen["body"]
    assert "<sql>SELECT a FROM b WHERE c &lt; 1</sql>" in seen["body"]  # SQL is XML-escaped
    assert rows == [
        {"devicename": "SEP001122334455", "dnpattern": "7115", "e164mask": "+33199007115"},
        {"devicename": "SEP001122334455", "dnpattern": "7116", "e164mask": None},
    ]


def test_version():
    async def go():
        async with client(lambda r: httpx.Response(200, content=VERSION_RESPONSE)) as axl:
            return await axl.ccm_version()

    assert asyncio.run(go()) == "15.0.1.13901(2)"


def test_fault_is_reported():
    async def go():
        async with client(lambda r: httpx.Response(500, content=FAULT_RESPONSE)) as axl:
            await axl.sql("SELECT foo FROM device")

    with pytest.raises(soap.CucmError, match="Column \\(foo\\) not found"):
        asyncio.run(go())


def test_bad_credentials():
    async def go():
        async with client(lambda r: httpx.Response(401, text="Unauthorized")) as axl:
            await axl.sql("SELECT 1 FROM device")

    with pytest.raises(soap.CucmAuthError):
        asyncio.run(go())


def test_throttling_is_retried():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(503)
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            return await axl.sql("SELECT 1 FROM device")

    assert len(asyncio.run(go())) == 2
    assert len(calls) == 3


def sql_rows(n, start=0):
    rows = "".join(f"<row><devicename>SEP{i:012d}</devicename></row>" for i in range(start, start + n))
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
        '<ns:executeSQLQueryResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0">'
        f"<return>{rows}</return></ns:executeSQLQueryResponse></soapenv:Body></soapenv:Envelope>"
    ).encode()


def fault(message):
    return (
        '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
        f"<soapenv:Fault><faultcode>soapenv:Server</faultcode><faultstring>{message}</faultstring>"
        "</soapenv:Fault></soapenv:Body></soapenv:Envelope>"
    ).encode()


def test_sql_all_pages_until_a_short_page():
    import re

    queries = []

    def handler(request):
        sql = re.search(r"<sql>(.*)</sql>", request.content.decode()).group(1)
        queries.append(sql)
        skip, first = map(int, re.search(r"SKIP (\d+) FIRST (\d+)", sql).groups())
        total = 5
        return httpx.Response(200, content=sql_rows(max(0, min(first, total - skip)), skip))

    async def go():
        async with client(handler) as axl:
            return await axl.sql_all("SELECT {paging} d.name AS devicename FROM device d ORDER BY d.name", page_size=2)

    rows = asyncio.run(go())
    assert [r["devicename"] for r in rows] == [f"SEP{i:012d}" for i in range(5)]
    assert [q.split(" d.name")[0] for q in queries] == [
        "SELECT SKIP 0 FIRST 2",
        "SELECT SKIP 2 FIRST 2",
        "SELECT SKIP 4 FIRST 2",
    ]


def _changing_table(table, change):
    """A CUCM whose rows (`table`, mapid values) change after the requests `change` names (index -> fn)."""
    import re

    asked = []

    def handler(request):
        sql = re.search(r"<sql>(.*)</sql>", request.content.decode()).group(1)
        skip, first = map(int, re.search(r"SKIP (\d+) FIRST (\d+)", sql).groups())
        asked.append(skip)
        page = table[skip:skip + first]
        change(len(asked), table)
        rows = "".join(f"<row><mapid>{m}</mapid></row>" for m in page)
        return httpx.Response(200, content=(
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/"><soapenv:Body>'
            '<ns:executeSQLQueryResponse xmlns:ns="http://www.cisco.com/AXL/API/15.0">'
            f"<return>{rows}</return></ns:executeSQLQueryResponse></soapenv:Body></soapenv:Envelope>").encode())

    return handler, asked


def _read(handler, **kw):
    async def go():
        async with client(handler) as axl:
            return await axl.sql_all("SELECT {paging} m.pkid AS mapid FROM m ORDER BY m.pkid", page_size=2, **kw)

    return [r["mapid"] for r in asyncio.run(go())]


def test_sql_all_with_a_key_reads_again_when_rows_change_between_pages():
    """Pages are separate requests: a row removed before the next page's start shifts it, and a row
    still there (m2) would be skipped. With a key, pages overlap by one row and must follow each other."""
    def remove_m0_after_the_first_page(n, table):
        if n == 1:
            table.remove("m0")

    handler, asked = _changing_table([f"m{i}" for i in range(5)], remove_m0_after_the_first_page)
    assert _read(handler) == ["m0", "m1", "m3", "m4"]  # without a key: m2 lost
    handler, asked = _changing_table([f"m{i}" for i in range(5)], remove_m0_after_the_first_page)
    assert _read(handler, key="mapid") == ["m1", "m2", "m3", "m4"]
    assert asked == [0, 1, 0, 1, 2, 3]  # the second page did not follow: read again, pages overlapping


def test_sql_all_with_a_key_gives_up_when_the_rows_keep_changing():
    def remove_one_each_time(n, table):
        table.pop(0)

    handler, asked = _changing_table([f"m{i:02d}" for i in range(40)], remove_one_each_time)
    with pytest.raises(soap.CucmError, match="kept changing"):
        _read(handler, key="mapid")
    assert len(asked) == 2 * 3  # three reads, each stopped at its second page


def test_sql_all_shrinks_pages_when_axl_says_too_large():
    import re

    sizes = []

    def handler(request):
        first = int(re.search(r"FIRST (\d+)", request.content.decode()).group(1))
        sizes.append(first)
        if first > 300:
            return httpx.Response(
                500,
                content=fault("Query request too large. Total rows matched: 2816 rows. Suggestive Row Fetch: less than 300 rows"),
            )
        return httpx.Response(200, content=sql_rows(10))

    async def go():
        async with client(handler) as axl:
            return await axl.sql_all("SELECT {paging} x FROM device ORDER BY x", page_size=2000)

    assert len(asyncio.run(go())) == 10
    assert sizes == [2000, 300]


def test_axl_memory_fault_is_retried():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(500, content=fault("Maximum AXL Memory Allocation Consumed. Please retry once requests in progress have completed"))
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            return await axl.sql("SELECT 1 FROM device")

    assert len(asyncio.run(go())) == 2 and len(calls) == 2


def test_expired_session_drops_cookies_and_retries():
    calls = []

    def handler(request):
        calls.append(request.headers.get("Cookie"))
        if len(calls) == 1:
            return httpx.Response(200, content=SQL_RESPONSE, headers={"Set-Cookie": "JSESSIONIDSSO=abc; Path=/"})
        if len(calls) == 2:
            return httpx.Response(404)
        return httpx.Response(200, content=SQL_RESPONSE)

    async def go():
        async with client(handler) as axl:
            await axl.sql("SELECT 1 FROM device")
            await axl.sql("SELECT 1 FROM device")

    asyncio.run(go())
    assert calls[1] == "JSESSIONIDSSO=abc"  # cookie reused
    assert calls[2] is None  # cookie dropped after the 404

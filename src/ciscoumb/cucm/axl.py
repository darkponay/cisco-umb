"""AXL client: the operations the service needs.

- executeSQLQuery: read who is an administrator (access control groups, their
  members and roles).
- getCCMVersion: connectivity check.

Cisco asks AXL clients to send one request at a time, reuse the session cookie,
and back off when throttled; this client does all three.
"""

from __future__ import annotations

import asyncio
import ssl
from xml.sax.saxutils import escape

import httpx

from ciscoumb.cucm import soap

# sql_all(key=...): reads of a query whose rows changed between two pages, before giving up.
PAGED_READS = 3


class AxlClient:
    def __init__(
        self,
        host: str,
        user: str,
        password: str,
        *,
        version: str = "15.0",
        verify: ssl.SSLContext | bool = True,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        retry_delay: float = 5.0,
        guard: soap.AuthGuard | None = None,
    ) -> None:
        self.url = f"https://{soap.url_host(host)}:8443/axl/"
        self._guard = guard or soap.AuthGuard()
        self.version = version
        self._ns = f"http://www.cisco.com/AXL/API/{version}"
        self._retry_delay = retry_delay
        self._lock = asyncio.Lock()
        self._http = httpx.AsyncClient(
            auth=httpx.BasicAuth(user, password),
            verify=verify,
            timeout=timeout,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def auth_retry_in(self) -> float | None:
        """Seconds before the next request may try the refused password again (None: not refused)."""
        return self._guard.retry_in()

    async def __aenter__(self) -> AxlClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _call(self, operation: str, inner_xml: str):
        body = soap.envelope(f"<ns:{operation}>{inner_xml}</ns:{operation}>", {"ns": self._ns})
        action = f'"CUCM:DB ver={self.version} {operation}"'
        async with self._lock:  # one AXL request at a time
            attempts = 3
            for attempt in range(1, attempts + 1):
                try:
                    return await self._guard.post(self._http, self.url, action, body)
                except soap.CucmSessionExpired:
                    if attempt == attempts:
                        raise soap.CucmError("AXL keeps answering HTTP 404: is the AXL service active?")
                    self._http.cookies.clear()  # log in again with Basic auth
                except soap.CucmRateLimited:
                    if attempt == attempts:
                        raise
                    await asyncio.sleep(self._retry_delay * attempt)
        raise AssertionError("unreachable")

    async def sql(self, query: str) -> list[dict[str, str | None]]:
        """Run a read-only SQL query. Each row is {column alias: text or None}."""
        body = await self._call("executeSQLQuery", f"<sql>{escape(query)}</sql>")
        result = soap.find(body, "return")
        if result is None:
            return []
        rows = []
        for row in soap.children(result, "row"):
            rows.append({soap.local(col.tag): _text(col.text) for col in row})
        return rows

    async def sql_all(
        self, query: str, page_size: int = 2000, *, key: str | None = None
    ) -> list[dict[str, str | None]]:
        """Run a query page by page, to stay under AXL's response size limit.

        The query must contain "{paging}" right after SELECT and end with an
        ORDER BY that gives a stable order; "{paging}" becomes "SKIP n FIRST m".
        If AXL still finds a page too large, the page size is reduced.

        Each page is a request of its own, not one snapshot: a row removed before
        the next page's start meanwhile shifts that page by one, and a row that is
        still there is skipped. With `key` (a column unique per row, the ORDER BY's),
        pages overlap by one row and each must start with the row the previous one
        ended with; otherwise the read starts again (at most PAGED_READS reads in
        all), then fails (soap.CucmError): a caller that keeps its previous result
        on an error never gets a list with someone missing who never left.
        """
        if "{paging}" not in query:
            raise ValueError("query needs a {paging} placeholder after SELECT")
        size = page_size
        for _ in range(PAGED_READS if key is not None else 1):
            rows: list[dict[str, str | None]] = []
            while True:
                overlap = 1 if key is not None and rows else 0
                try:
                    page = await self.sql(query.replace("{paging}", f"SKIP {len(rows) - overlap} FIRST {size}"))
                except soap.CucmQueryTooLarge as exc:
                    smaller = min(exc.suggested_rows or size // 2, size // 2)
                    if smaller < 50:
                        raise
                    size = smaller
                    continue
                if overlap and (not page or page[0].get(key) != rows[-1].get(key)):
                    break  # the rows changed between two pages: read them all again
                rows.extend(page[overlap:])
                if len(page) < size:
                    return rows
        raise soap.CucmError(f"the rows kept changing while they were read page by page ({PAGED_READS} reads)")

    async def ccm_version(self) -> str:
        body = await self._call("getCCMVersion", "<processNodeName></processNodeName>")
        version = soap.find(body, "version")
        if version is None or not version.text:
            raise soap.CucmError("getCCMVersion returned no version")
        return version.text.strip()


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None

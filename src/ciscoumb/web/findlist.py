"""CUCM's Find and List pages, for every list of the config page: the search row (one field,
one operator, one text), the sort by a column header, "Rows per Page" and the pages, and the
session's memory of them.

As CUCM's:
- a column header is a link that sorts the list by that column, ascending; a second click on
  the sorted column sorts it descending; the sorted column shows CUCM's arrow;
- "Rows per Page" offers CUCM's own choices (ROWS_PER_PAGE), 50 by default (PAGE_ROWS);
- the last search, sort and rows per page of each list are kept for the session (CUCM keeps a
  list's search until it changes or the browser closes: its Administration Guide, "Finding an IP
  Phone Service"), so the list opened again (from the menu, "Back To Find/List", after a delete)
  shows them.

The search works as CUCM's Find: one field, one operator, one text, without case (matches).

No script: every choice is a GET link (a header, a page) or the search row's form, which the
"Rows per Page" drop-down joins (form="findform"). Every address these pages build names at
least one of KEYS, so it is never taken for "the list as last seen" (a bare list address).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from ciscoumb.clean import clean_text

PAGE_ROWS = 50  # rows per page, as CUCM's default (each list's "Rows per Page")
ROWS_PER_PAGE = (25, 50, 100, 150, 200, 250)  # CUCM's "Rows per Page" choices
DIRECTIONS = ("asc", "desc")
KEYS = ("field", "op", "q", "sort", "dir", "rows", "p")  # a list's own query parameters
SEARCH_KEYS = ("field", "op", "q")
SEARCH_OPS = {  # CUCM's own
    "begins": "begins with",
    "contains": "contains",
    "ends": "ends with",
    "exact": "is exactly",
    "empty": "is empty",
    "notempty": "is not empty",
}
SEARCH_MAX = 64


@dataclass
class Listing:
    """One list as a page shows it: its search, sort, rows per page and page, and (after
    show()) the counts of its title row and pager."""

    path: str  # the list's address under web.admin_base_url: "/admins", "/um/services"...
    field: str
    op: str
    query: str
    searched: bool  # a search was asked (else the list is shown whole, as first opened)
    sort: str
    dir: str
    rows: int
    page: int = 1
    default_field: str = ""
    default_sort: str = ""
    pages: int = 1
    total: int = 0  # rows before the search
    found: int = 0  # rows the search keeps
    first: int = 0  # the first row shown (1-based; 0: none)
    last: int = 0
    choices: tuple[int, ...] = ROWS_PER_PAGE

    # ----- addresses (each names a list parameter: see the module's docstring) -----

    def _query(self, *, search: bool = True, sort: str | None = None, direction: str | None = None,
               page: int | None = None, always_sort: bool = False) -> dict[str, str]:
        params: dict[str, str] = {}
        if search and self.searched:
            params.update(field=self.field, op=self.op, q=self.query)
        sort = self.sort if sort is None else sort
        direction = self.dir if direction is None else direction
        if always_sort or sort != self.default_sort or direction != "asc":
            params.update(sort=sort, dir=direction)
        if self.rows != PAGE_ROWS:
            params["rows"] = str(self.rows)
        if page is not None:
            params["p"] = str(page)
        return params

    def page_url(self, page: int) -> str:
        """This list at another page."""
        return f"{self.path}?{urlencode(self._query(page=page))}"

    def sort_url(self, column: str) -> str:
        """A column header's link: sorted by it, ascending; the sorted column's link sorts it
        the other way. Back to the first page, as CUCM's."""
        direction = "desc" if column == self.sort and self.dir == "asc" else "asc"
        return f"{self.path}?{urlencode(self._query(sort=column, direction=direction, always_sort=True))}"

    def clear_url(self) -> str:
        """“Clear Filter”: the whole list, in the same sort and rows per page."""
        return f"{self.path}?{urlencode({'q': '', **self._query(search=False)})}"

    # ----- the rows -------------------------------------------------------------------

    def show(self, rows: list, keep: Callable[[Any], bool], keys: Mapping[str, Callable[[Any], Any]]) -> list:
        """The rows of the page to show: those the search keeps (`keep`), sorted by the column
        (`keys`: a sort key per column; ties keep the rows' own order), then this page."""
        self.total = len(rows)
        found = [r for r in rows if keep(r)] if self.searched else list(rows)
        key = keys.get(self.sort)
        if key is not None:
            found.sort(key=key, reverse=self.dir == "desc")
        self.found = len(found)
        shown, self.page, self.pages = page_of(found, self.page, self.rows)
        self.first = (self.page - 1) * self.rows + 1 if shown else 0
        self.last = self.first + len(shown) - 1 if shown else 0
        return shown


def text_key(value: object) -> tuple[bool, str]:
    """A text column's sort key: without case; an empty cell after the others."""
    text = str(value or "").casefold()
    return (not text, text)


def listing(
    params: Mapping[str, str],
    memory: MutableMapping[str, dict[str, Any]],
    name: str,
    *,
    path: str,
    fields: Iterable[str],
    default_field: str,
    sorts: Iterable[str],
    default_sort: str,
) -> Listing:
    """A list's state for this request: from the address when it names one of KEYS (then kept
    in `memory`, the session's, under `name`), else the one last kept for this list in the
    session, else the list as first opened (no search, sorted by `default_sort`, 50 rows)."""
    fields, sorts = tuple(fields), tuple(sorts)
    explicit = any(k in params for k in KEYS)
    source: Mapping[str, Any] = params if explicit else memory.get(name, {})
    field_ = source.get("field") if source.get("field") in fields else default_field
    op = source.get("op") if source.get("op") in SEARCH_OPS else "begins"
    query = clean_text(str(source.get("q") or ""))[:SEARCH_MAX]
    searched = any(k in source for k in SEARCH_KEYS) if explicit else bool(source.get("searched"))
    sort = source.get("sort") if source.get("sort") in sorts else default_sort
    dir_ = source.get("dir") if source.get("dir") in DIRECTIONS else "asc"
    rows = next((n for n in ROWS_PER_PAGE if str(source.get("rows")) == str(n)), PAGE_ROWS)
    page = page_number(params.get("p")) if explicit else 1
    if explicit:
        memory[name] = {"field": field_, "op": op, "q": query, "searched": searched, "sort": sort, "dir": dir_,
                        "rows": rows}
    return Listing(
        path=path, field=field_, op=op, query=query, searched=searched, sort=sort, dir=dir_, rows=rows, page=page,
        default_field=default_field, default_sort=default_sort,
    )


def matches(values: Iterable[str], op: str, query: str) -> bool:
    """CUCM's Find operators, without case. Several values (e.g. a row's groups): one matching
    is enough."""
    values = [v.casefold() for v in values]
    if op == "empty":
        return not any(values)
    if op == "notempty":
        return any(values)
    query = query.casefold()
    if not query:
        return True
    test = {
        "begins": str.startswith,
        "contains": str.__contains__,
        "ends": str.endswith,
        "exact": str.__eq__,
    }[op]
    return any(test(v, query) for v in values)


PAGE_RE = re.compile(r"^[0-9]{1,9}$")  # ASCII digits only: str.isdigit() also takes "²", which int() refuses


def page_number(text: str | None) -> int:
    """The ?p= of a list: a page number, or 1 for anything else (page_of clamps it)."""
    return int(text) if text and PAGE_RE.match(text) else 1


def page_of(rows: list, page: int, size: int | None = None) -> tuple[list, int, int]:
    """(the rows of that page, the page actually shown, the number of pages), `size` rows a
    page (PAGE_ROWS by default; the list's "Rows per Page")."""
    size = size or PAGE_ROWS
    pages = max(1, -(-len(rows) // size))
    page = min(max(1, page), pages)
    return rows[(page - 1) * size : page * size], page, pages

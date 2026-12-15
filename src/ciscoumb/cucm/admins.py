"""Who may use Cisco UMB's config pages: CUCM decides, Cisco UMB only reads.

An admin is a CUCM account, application user (such as the cluster's own
administrator) or end user (synced from LDAP), that belongs to one of the access
control groups listed in web.admin_groups, or that web.admin_users names. The
list is read with Cisco UMB's own read-only AXL account, never with a password
typed on the login page, and it is kept in memory only: removing someone from
the group in CUCM removes them from Cisco UMB at the next read.

How the password of an admin is checked (at login, later) depends on the kind:
UDS knows end users only, so application users are checked by one AXL request.
Roles are read only to explain that on the command line ("cisco-umb admins");
login never depends on role names, which vary between CUCM versions and
custom roles.

SQL details:
- the only text put into SQL is the configured group names and user IDs,
  lower-cased and quoted by sql_names(), which refuses quotes and control
  characters again; values read back from CUCM never go into a query (a CUCM
  user ID may well contain an apostrophe), they are matched in Python;
- every query is paged (sql_all) and ordered by a unique pkid;
- enduser.status 1 = active; LDAP users no longer in the directory become
  inactive (2) and are left out.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # no runtime import: config.py uses name_problem() from here
    from ciscoumb.cucm.axl import AxlClient

log = logging.getLogger(__name__)

APPLICATION = "application"
END = "end"
KIND_NAMES = {APPLICATION: "application user", END: "end user"}

MAX_NAME = 128  # CUCM's limit for group names and user IDs

# Without a successful read for this long, nobody is let in: someone removed from
# the group in CUCM must not keep access while CUCM cannot be read.
ADMIN_MAX_AGE = 15 * 60
# web.admin_refresh_seconds may not exceed this, so that a few failed reads in a
# row still fit before ADMIN_MAX_AGE.
MAX_REFRESH_SECONDS = ADMIN_MAX_AGE // 3

APP_ADMINS_SQL = """
SELECT {paging} m.pkid AS mapid, au.name AS userid, g.name AS groupname
FROM applicationuserdirgroupmap m
INNER JOIN applicationuser au ON au.pkid = m.fkapplicationuser
INNER JOIN dirgroup g ON g.pkid = m.fkdirgroup
WHERE LOWER(g.name) IN ({groups})
ORDER BY m.pkid
"""

END_ADMINS_SQL = """
SELECT {paging} m.pkid AS mapid, eu.userid AS userid, eu.firstname AS firstname, eu.lastname AS lastname,
       eu.displayname AS displayname, g.name AS groupname
FROM enduserdirgroupmap m
INNER JOIN enduser eu ON eu.pkid = m.fkenduser
INNER JOIN dirgroup g ON g.pkid = m.fkdirgroup
WHERE LOWER(g.name) IN ({groups}) AND eu.status = 1
ORDER BY m.pkid
"""

# Accounts named in web.admin_users, whatever their groups.
APP_NAMED_SQL = """
SELECT {paging} au.pkid AS pk, au.name AS userid
FROM applicationuser au
WHERE LOWER(au.name) IN ({names})
ORDER BY au.pkid
"""

END_NAMED_SQL = """
SELECT {paging} eu.pkid AS pk, eu.userid AS userid, eu.firstname AS firstname, eu.lastname AS lastname,
       eu.displayname AS displayname
FROM enduser eu
WHERE LOWER(eu.userid) IN ({names}) AND eu.status = 1
ORDER BY eu.pkid
"""

# Which configured groups exist (a misspelled group would otherwise just look empty).
GROUPS_SQL = """
SELECT {paging} g.pkid AS pk, g.name AS groupname
FROM dirgroup g
WHERE LOWER(g.name) IN ({groups})
ORDER BY g.pkid
"""

# Diagnostics only: the roles each admin gets from ALL their groups. "{who}"
# selects the admins by the configured names (WHO_* below, joined with OR).
APP_ROLES_SQL = """
SELECT {paging} m.pkid AS mapid, fm.pkid AS rolemapid, au.name AS userid, r.name AS rolename
FROM applicationuserdirgroupmap m
INNER JOIN applicationuser au ON au.pkid = m.fkapplicationuser
INNER JOIN functionroledirgroupmap fm ON fm.fkdirgroup = m.fkdirgroup
INNER JOIN functionrole r ON r.pkid = fm.fkfunctionrole
WHERE {who}
ORDER BY m.pkid, fm.pkid
"""

END_ROLES_SQL = """
SELECT {paging} m.pkid AS mapid, fm.pkid AS rolemapid, eu.userid AS userid, r.name AS rolename
FROM enduserdirgroupmap m
INNER JOIN enduser eu ON eu.pkid = m.fkenduser
INNER JOIN functionroledirgroupmap fm ON fm.fkdirgroup = m.fkdirgroup
INNER JOIN functionrole r ON r.pkid = fm.fkfunctionrole
WHERE eu.status = 1 AND {who}
ORDER BY m.pkid, fm.pkid
"""

WHO_APP_IN_GROUPS = (
    "m.fkapplicationuser IN (SELECT m2.fkapplicationuser FROM applicationuserdirgroupmap m2"
    " INNER JOIN dirgroup g2 ON g2.pkid = m2.fkdirgroup WHERE LOWER(g2.name) IN ({groups}))"
)
WHO_APP_NAMED = "LOWER(au.name) IN ({names})"
WHO_END_IN_GROUPS = (
    "m.fkenduser IN (SELECT m2.fkenduser FROM enduserdirgroupmap m2"
    " INNER JOIN dirgroup g2 ON g2.pkid = m2.fkdirgroup WHERE LOWER(g2.name) IN ({groups}))"
)
WHO_END_NAMED = "LOWER(eu.userid) IN ({names})"


def name_problem(value: str) -> str | None:
    """Why a group name or user ID cannot be used in the configuration, or None."""
    if not value:
        return "empty"
    if len(value) > MAX_NAME:
        return f"longer than {MAX_NAME} characters"
    if any(c in "'\"\\" or ord(c) < 32 or ord(c) == 127 for c in value):
        return "quotes, backslashes and control characters are not allowed"
    return None


def sql_names(values: Iterable[str]) -> str:
    """Lower-cased SQL string literals for an IN (...) list. The values come from
    the configuration, already checked by name_problem(); checked again here."""
    out = []
    for value in values:
        problem = name_problem(value)
        if problem is not None:
            raise ValueError(f"{value!r}: {problem}")
        out.append("'" + value.lower().replace("'", "''") + "'")
    if not out:
        raise ValueError("no names")
    return ", ".join(out)


def _sql(query: str, placeholder: str, values: Iterable[str]) -> str:
    return query.replace(placeholder, sql_names(values))  # never str.format: "{paging}" stays


@dataclass(frozen=True)
class Admin:
    kind: str  # APPLICATION or END
    userid: str  # CUCM's spelling
    display_name: str  # an end user's name; the user ID for an application user
    groups: tuple[str, ...] = ()  # the configured groups the account is in (CUCM's spelling)
    named: bool = False  # listed in web.admin_users

    @property
    def key(self) -> str:
        return self.userid.casefold()

    @property
    def check(self) -> str:
        """How the login page will check the password."""
        return "AXL" if self.kind == APPLICATION else "UDS"


@dataclass(frozen=True)
class Admins:
    by_key: Mapping[str, Admin]  # casefolded user ID -> Admin
    loaded_at: float = field(default_factory=time.monotonic)
    notes: tuple[str, ...] = ()  # configuration problems worth telling an administrator

    def __len__(self) -> int:
        return len(self.by_key)

    def __iter__(self) -> Iterator[Admin]:
        return iter(sorted(self.by_key.values(), key=lambda a: (a.kind, a.key)))

    def get(self, userid: str) -> Admin | None:
        return self.by_key.get(userid.casefold())

    def find(self, typed: str, login_domain: str = "") -> Admin | None:
        """The admin a login name designates. An exact match (either kind) wins, so an
        application user ID such as "axluser" never gets the login domain appended;
        then "name@login_domain" among end users, for a name typed without "@"."""
        admin = self.get(typed)
        if admin is not None:
            return admin
        if login_domain and "@" not in typed:
            admin = self.get(f"{typed}@{login_domain}")
            if admin is not None and admin.kind == END:
                return admin
        return None


class Stale:
    """The admin list is too old to decide (never read, or not read for too long)."""

    def __repr__(self) -> str:
        return "STALE"

    def __bool__(self) -> bool:  # so that "if not state.admin(...)" refuses
        return False


STALE = Stale()


def _end_name(row: Mapping[str, str | None]) -> str:
    full = " ".join(p for p in (row.get("firstname"), row.get("lastname")) if p)
    return row.get("displayname") or full or row.get("userid") or ""


def admins_from_rows(
    app_rows: Iterable[Mapping[str, str | None]],
    end_rows: Iterable[Mapping[str, str | None]],
    named_app_rows: Iterable[Mapping[str, str | None]] = (),
    named_end_rows: Iterable[Mapping[str, str | None]] = (),
    *,
    groups: Iterable[str] = (),
    users: Iterable[str] = (),
    group_rows: Iterable[Mapping[str, str | None]] | None = None,
    now: float | None = None,
) -> Admins:
    """Build the admin list from the query results (pure, for tests).

    `groups` and `users` are the configured names, used for the notes: a group
    CUCM does not have (when `group_rows` is given), a named account CUCM does not
    have (or that is inactive), an ID that exists as both kinds (left out: CUCM
    normally forbids it, and Cisco UMB could not tell which password to check)."""
    found: dict[tuple[str, str], dict] = {}  # (kind, key) -> fields

    def add(kind: str, row: Mapping[str, str | None], group: str | None, named: bool) -> None:
        userid = row.get("userid")
        if not userid:
            return
        entry = found.setdefault(
            (kind, userid.casefold()),
            {"userid": userid, "name": _end_name(row) if kind == END else userid, "groups": [], "named": False},
        )
        if group and group not in entry["groups"]:
            entry["groups"].append(group)
        entry["named"] = entry["named"] or named

    for row in app_rows:
        add(APPLICATION, row, row.get("groupname"), False)
    for row in end_rows:
        add(END, row, row.get("groupname"), False)
    for row in named_app_rows:
        add(APPLICATION, row, None, True)
    for row in named_end_rows:
        add(END, row, None, True)

    notes = []
    by_key: dict[str, Admin] = {}
    kinds_of: dict[str, list[str]] = {}
    for kind, key in found:
        kinds_of.setdefault(key, []).append(kind)
    for (kind, key), entry in found.items():
        if len(kinds_of[key]) > 1:
            continue
        by_key[key] = Admin(kind, entry["userid"], entry["name"], tuple(sorted(entry["groups"])), entry["named"])
    for key, kinds in sorted(kinds_of.items()):
        if len(kinds) > 1:
            notes.append(f"{key}: exists as both an application user and an end user in CUCM; left out")

    for name in users:
        if name.casefold() not in by_key and name.casefold() not in kinds_of:
            notes.append(f"web.admin_users: {name!r} is not an active CUCM user")
    if group_rows is not None:
        existing = {(r.get("groupname") or "").casefold() for r in group_rows}
        for name in groups:
            if name.casefold() not in existing:
                notes.append(f"web.admin_groups: CUCM has no access control group {name!r}: nobody can log in through it")
    return Admins(by_key, time.monotonic() if now is None else now, tuple(notes))


async def load_admins(axl: AxlClient, groups: tuple[str, ...], users: tuple[str, ...]) -> Admins:
    """Read the admin list with Cisco UMB's own AXL account. Any error fails the
    whole load, so the caller keeps the previous list."""
    app_rows: list = []
    end_rows: list = []
    group_rows: list | None = None
    if groups:
        app_rows = await axl.sql_all(_sql(APP_ADMINS_SQL, "{groups}", groups))
        end_rows = await axl.sql_all(_sql(END_ADMINS_SQL, "{groups}", groups))
        group_rows = await axl.sql_all(_sql(GROUPS_SQL, "{groups}", groups))
    named_app: list = []
    named_end: list = []
    if users:
        named_app = await axl.sql_all(_sql(APP_NAMED_SQL, "{names}", users))
        named_end = await axl.sql_all(_sql(END_NAMED_SQL, "{names}", users))
    return admins_from_rows(
        app_rows, end_rows, named_app, named_end, groups=groups, users=users, group_rows=group_rows
    )


def _who(in_groups: str, named: str, groups: Iterable[str], users: Iterable[str]) -> str:
    """The WHERE condition that selects the admins by the configured names only."""
    groups, users = list(groups), list(users)
    parts = []
    if groups:
        parts.append(_sql(in_groups, "{groups}", groups))
    if users:
        parts.append(_sql(named, "{names}", users))
    if not parts:
        raise ValueError("no groups and no users")
    return "(" + " OR ".join(parts) + ")"


async def admin_roles(
    axl: AxlClient, admins: Admins, groups: tuple[str, ...], users: tuple[str, ...]
) -> dict[str, tuple[str, ...]]:
    """Diagnostics: casefolded user ID -> the role names of all the account's groups.

    The accounts are selected again by the configured groups and names, never by
    the user IDs CUCM returned; rows are then kept only for the admins in
    `admins`, of the same kind."""
    roles: dict[str, set[str]] = {}
    for kind, query, in_groups, named in (
        (APPLICATION, APP_ROLES_SQL, WHO_APP_IN_GROUPS, WHO_APP_NAMED),
        (END, END_ROLES_SQL, WHO_END_IN_GROUPS, WHO_END_NAMED),
    ):
        if not any(a.kind == kind for a in admins) or not (groups or users):
            continue
        sql = query.replace("{who}", _who(in_groups, named, groups, users))
        for row in await axl.sql_all(sql):
            userid, role = row.get("userid"), row.get("rolename")
            admin = admins.get(userid) if userid else None
            if admin is not None and admin.kind == kind and role:
                roles.setdefault(admin.key, set()).add(role)
    return {key: tuple(sorted(values)) for key, values in roles.items()}


def role_warning(admin: Admin, roles: tuple[str, ...]) -> str | None:
    """A hint when the roles suggest CUCM will refuse the password check.
    Only a hint: custom roles may grant the same rights under other names."""
    folded = [r.casefold() for r in roles]
    if admin.kind == APPLICATION and not any("axl" in r for r in folded):
        return "no AXL role: CUCM will probably refuse the password check (AXL answers 401 or 403)"
    if admin.kind == END and not any("end users" in r for r in folded):
        return 'no "Standard CCM End Users" role: UDS will refuse the password check (403)'
    return None


def changes(old: Admins | None, new: Admins) -> str | None:
    """"added x; removed y" for the log, or None when the list did not change."""
    before = set() if old is None else {(a.kind, a.userid) for a in old}
    after = {(a.kind, a.userid) for a in new}
    added = sorted((u for _, u in after - before), key=str.casefold)
    removed = sorted((u for _, u in before - after), key=str.casefold)
    parts = []
    if added:
        parts.append("added " + ", ".join(added))
    if removed:
        parts.append("removed " + ", ".join(removed))
    return "; ".join(parts) or None

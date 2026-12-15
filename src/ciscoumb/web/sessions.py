"""Logged-in sessions and login throttling for the config page.

Sessions live in memory only (one service process): a restart logs everyone
out, and logging out really ends the session. No password is ever kept.

Throttling follows the lockout rules of AD and of CUCM's Default Credential
Policy (5 failures within 30 minutes lock the account), so Cisco UMB adds at
most USER_FAILURES failed attempts to an account's bad-password count:
failures for a user ID add up until QUIET_SECONDS pass without a failure; once
there are USER_FAILURES of them (API_USER_FAILURES for Cisco UMB's own CUCM
account, whose lockout would also stop Cisco UMB's CUCM reads), that user ID is
blocked until QUIET_SECONDS after the last one. The same applies to a client address with IP_FAILURES, counting the
checks still in progress (IPv6 addresses count per /64 network), and an address
may have at most MAX_PENDING_PER_IP checks in progress at once (MAX_PENDING_TOTAL
for all addresses together). This keeps an account safe if the domain locks
accounts after more than USER_FAILURES failures and resets its counter within
QUIET_SECONDS. The counters live in memory; the streaks of admin accounts whose
password CUCM checked are also stored (Store.record_login_failure) and loaded at
start (LoginThrottle.load), so a restart does not give any account more tries (the
per-address counts start again).
"""

from __future__ import annotations

import hmac
import secrets
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

IDLE_SECONDS = 30 * 60
MAX_AGE_SECONDS = 8 * 3600
MAX_SESSIONS = 10_000
MAX_FORMS = 50  # pages a user may have open at once (older ones must be reloaded)

QUIET_SECONDS = 30 * 60
USER_FAILURES = 3
API_USER_FAILURES = 2  # cucm.api_user: also Cisco UMB's own account
# Every refusal is answered no earlier than this after the request arrived, so a
# name that is not an admin (refused without asking CUCM) looks like a wrong password.
MIN_REFUSAL_SECONDS = 1.5
IP_FAILURES = 10
MAX_PENDING_PER_IP = 2
MAX_PENDING_TOTAL = 8  # checks in progress at once, all addresses together
MAX_BUCKETS = 100_000
MAX_CHECK_SECONDS = 60  # longer than any password check (UDS timeout), for pruning


@dataclass
class Session:
    id: str
    userid: str  # CUCM's spelling
    display_name: str
    csrf: str
    created: float
    seen: float
    kind: str = "end"  # cucm.admins.APPLICATION or END: re-checked against CUCM's admin list on every request
    flash: list[tuple[str, str]] = field(default_factory=list)  # (kind, text) shown once on the next page
    forms: dict[str, None] = field(default_factory=dict)  # single-use form tokens, oldest first
    # Each Find and List page's last search, sort and rows per page (web/findlist.py), by list:
    # kept for the session, as CUCM keeps them.
    lists: dict[str, dict[str, object]] = field(default_factory=dict)
    # The login before this session's (ISO time, client address), as the About page shows it
    # (CUCM's "last logged in"); None for a first login.
    previous_login: tuple[str, str] | None = None

    def check_csrf(self, token: str | None) -> bool:
        # Compared as bytes: compare_digest refuses non-ASCII str.
        return bool(token) and hmac.compare_digest(self.csrf.encode(), (token or "").encode("utf-8", "replace"))

    def new_form(self) -> str:
        """A token for the forms of one rendered page: each page can act once, so a
        double click (or a resent form) does not import a file twice."""
        token = secrets.token_urlsafe(16)
        self.forms[token] = None
        while len(self.forms) > MAX_FORMS:
            del self.forms[next(iter(self.forms))]
        return token

    def use_form(self, token: str | None) -> bool:
        if token and token in self.forms:
            del self.forms[token]
            return True
        return False


class SessionStore:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._sessions: dict[str, Session] = {}
        self._clock = clock

    def create(self, userid: str, display_name: str, kind: str = "end") -> Session:
        self._expire()
        if len(self._sessions) >= MAX_SESSIONS:  # never grow without bound
            oldest = min(self._sessions.values(), key=lambda s: s.seen)
            del self._sessions[oldest.id]
        now = self._clock()
        session = Session(secrets.token_urlsafe(32), userid, display_name, secrets.token_urlsafe(32), now, now, kind)
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str | None, *, refresh: bool = True) -> Session | None:
        """The session, None once it ended (IDLE_SECONDS without a request, or MAX_AGE_SECONDS
        after the login). A request that uses it counts as activity (refresh): only the
        inactivity box's question "how long is left?" does not (peek())."""
        if not session_id:
            return None
        session = self._sessions.get(session_id)
        if session is None:
            return None
        now = self._clock()
        if now - session.seen > IDLE_SECONDS or now - session.created > MAX_AGE_SECONDS:
            del self._sessions[session_id]
            return None
        if refresh:
            session.seen = now
        return session

    def peek(self, session_id: str | None) -> tuple[float, float] | None:
        """Seconds left before the session ends (idle, absolute), without refreshing it:
        asking is no activity. None once it ended. MAX_AGE_SECONDS is never extended."""
        session = self.get(session_id, refresh=False)
        if session is None:
            return None
        now = self._clock()
        return IDLE_SECONDS - (now - session.seen), MAX_AGE_SECONDS - (now - session.created)

    def end(self, session_id: str | None) -> None:
        if session_id:
            self._sessions.pop(session_id, None)

    def _expire(self) -> None:
        now = self._clock()
        for sid, s in list(self._sessions.items()):
            if now - s.seen > IDLE_SECONDS or now - s.created > MAX_AGE_SECONDS:
                del self._sessions[sid]


@dataclass
class _Failures:
    count: int
    last: float


class LoginThrottle:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._failures: dict[tuple[str, str], _Failures] = {}
        self._pending: Counter[str] = Counter()  # checks in progress, per client address
        self._pending_total = 0
        self._pruned = float("-inf")
        self._clock = clock

    def now(self) -> float:
        return self._clock()

    def _get(self, key: tuple[str, str]) -> _Failures | None:
        """The current streak, None once QUIET_SECONDS passed without a failure
        (the count then starts again, as in AD). Old entries are left in place
        for failed(), in case a check sent before the end is still running."""
        entry = self._failures.get(key)
        if entry is not None and self._clock() - entry.last >= QUIET_SECONDS:
            return None
        return entry

    def _maybe_prune(self, now: float) -> None:
        """Forget ended streaks, at most once a minute (not on every request)."""
        if len(self._failures) > MAX_BUCKETS // 2 and now - self._pruned > 60:
            self._pruned = now
            self._failures = {
                k: v for k, v in self._failures.items() if now - v.last < QUIET_SECONDS + MAX_CHECK_SECONDS
            }

    def wait(self, userid: str, ip: str, *, limit: int = USER_FAILURES) -> float:
        """Seconds this user ID or address must wait before trying again (0 = may try).
        `limit`: failures allowed for this user ID (API_USER_FAILURES for Cisco UMB's own account)."""
        now = self._clock()
        waits = [0.0]
        user = self._get(("user", userid.casefold()))
        if user is not None and user.count >= limit:
            waits.append(user.last + QUIET_SECONDS - now)
        address = self._get(("ip", ip))
        if address is not None and address.count + self._pending[ip] >= IP_FAILURES:
            waits.append(address.last + QUIET_SECONDS - now)
        return max(waits)

    def busy(self, ip: str) -> bool:
        """True if no new check may start now: this address already has as many
        in progress as allowed, too many are in progress overall, or the failure
        table is full (a flood: refuse rather than forget failures)."""
        self._maybe_prune(self._clock())
        return (
            self._pending[ip] >= MAX_PENDING_PER_IP
            or self._pending_total >= MAX_PENDING_TOTAL
            or len(self._failures) >= MAX_BUCKETS
        )

    def start(self, ip: str) -> None:
        self._pending[ip] += 1
        self._pending_total += 1

    def finish(self, ip: str) -> None:
        self._pending[ip] -= 1
        self._pending_total -= 1
        if self._pending[ip] <= 0:
            del self._pending[ip]

    def failed(self, userid: str, ip: str, *, started: float | None = None) -> None:
        """Count a failed check. `started` is when the password was sent: a check
        sent before the quiet period ended continues the streak, as it does in AD,
        even if its answer arrives after."""
        now = self._clock()
        for key in (("user", userid.casefold()), ("ip", ip)):
            entry = self._failures.get(key)
            sent = now if started is None else started
            if entry is not None and min(now, sent) - entry.last < QUIET_SECONDS:
                entry.count += 1
                entry.last = now
            else:
                self._failures[key] = _Failures(1, now)
        self._maybe_prune(now)

    def failed_user(self, userid: str, *, started: float | None = None) -> None:
        """Count a failed check for this user ID only (not for an address): a second count
        kept for the same check (the live CUCM tests' count of refusals CUCM saw)."""
        now = self._clock()
        key = ("user", userid.casefold())
        entry = self._failures.get(key)
        sent = now if started is None else started
        if entry is not None and min(now, sent) - entry.last < QUIET_SECONDS:
            entry.count += 1
            entry.last = now
        else:
            self._failures[key] = _Failures(1, now)
        self._maybe_prune(now)

    def succeeded(self, userid: str) -> None:
        self._failures.pop(("user", userid.casefold()), None)

    def streak(self, userid: str, wall_now: float) -> tuple[int, float] | None:
        """This user ID's current streak as it is stored: (count, last failure as
        time.time()); None when it has none."""
        entry = self._get(("user", userid.casefold()))
        if entry is None:
            return None
        return entry.count, wall_now - (self._clock() - entry.last)

    def load(self, streaks, wall_now: float) -> int:
        """Start again from stored streaks ((user ID, count, last failure as
        time.time()), Store.login_failures). A streak that ended (QUIET_SECONDS) is
        ignored; a time in the future (the clock went back) counts as now.
        Returns how many were loaded."""
        now = self._clock()
        loaded = 0
        for userid, count, last_at in streaks:
            age = max(0.0, wall_now - last_at)
            if age >= QUIET_SECONDS or count <= 0:
                continue
            self._failures[("user", userid.casefold())] = _Failures(int(count), now - age)
            loaded += 1
        return loaded

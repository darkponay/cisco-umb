"""CUCM's Status box after an action that worked: its standard first line ("Add successful",
"Update successful"), then what Cisco UMB has to say about it, each on a line of its own.

CUCM's own lines after an add and an update are known (the owner's ccmadmin); the one after a
delete is not: "Delete successful" is Cisco UMB's, worded as CUCM's two.
"""

from __future__ import annotations

from collections.abc import Iterable

ADD, UPDATE, DELETE = "add", "update", "delete"
STANDARD = {
    ADD: "Add successful",
    UPDATE: "Update successful",
    DELETE: "Delete successful",
}
STANDARD_LINES = set(STANDARD.values())


def succeeded(flash: list[tuple[str, str]], action: str, *details: str, kind: str = "ok") -> None:
    """After an action that worked (ADD, UPDATE or DELETE): CUCM's standard line first in the
    Status box (once per action, whatever its parts said before), then each detail."""
    if not any(text in STANDARD_LINES for _kind, text in flash):
        flash.insert(0, ("ok", STANDARD[action]))
    flash.extend((kind, text) for text in details)


def leading(flash: Iterable[tuple[str, str]]) -> int:
    """Where a page's own notice goes in the Status box: after the standard line, if it opens it."""
    first = next(iter(flash), None)
    return 1 if first is not None and first[1] in STANDARD_LINES else 0

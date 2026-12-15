"""English plurals, for the config site, the command line and the jobs' messages (the phones'
screens have their own, in each of their languages: phone/language.py)."""

from __future__ import annotations


def plural(one: str, many: str, n: int) -> str:
    """`one` when `n` is 1, else `many`; their placeholders are filled by the caller:
    plural("{n} entry", "{n} entries", n).format(n=n)."""
    return one if n == 1 else many

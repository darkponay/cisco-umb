"""The text helpers used to sort and search, and to clean texts typed in a form or sent by a server."""

from __future__ import annotations

import unicodedata

# Letters that Unicode does not decompose into a base letter plus an accent.
_LIGATURES = str.maketrans({"œ": "oe", "æ": "ae", "ø": "o", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "ß": "ss", "ı": "i"})


def fold(text: str) -> str:
    """Lower case, no accents, single spaces: for sorting and searching ("Élodie Cœur" -> "elodie coeur")."""
    lowered = text.casefold().translate(_LIGATURES)
    decomposed = unicodedata.normalize("NFKD", lowered)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join(stripped.split())


def clean_text(text: str) -> str:
    """Remove control characters and collapse whitespace."""
    return " ".join("".join(c for c in text if unicodedata.category(c)[0] != "C").split())

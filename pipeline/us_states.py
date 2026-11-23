"""US state names -> postal codes, and finding a state named in a topic.

Only full names count ("Oregon", "New York"); a bare postal code like "OR" or "IN"
is too ambiguous to read as a state in free text.
"""

from __future__ import annotations

import re

STATES: dict[str, str] = {
    "Alabama": "al", "Alaska": "ak", "Arizona": "az", "Arkansas": "ar", "California": "ca", "Colorado": "co",
    "Connecticut": "ct", "Delaware": "de", "Florida": "fl", "Georgia": "ga", "Hawaii": "hi", "Idaho": "id",
    "Illinois": "il", "Indiana": "in", "Iowa": "ia", "Kansas": "ks", "Kentucky": "ky", "Louisiana": "la",
    "Maine": "me", "Maryland": "md", "Massachusetts": "ma", "Michigan": "mi", "Minnesota": "mn",
    "Mississippi": "ms", "Missouri": "mo", "Montana": "mt", "Nebraska": "ne", "Nevada": "nv",
    "New Hampshire": "nh", "New Jersey": "nj", "New Mexico": "nm", "New York": "ny", "North Carolina": "nc",
    "North Dakota": "nd", "Ohio": "oh", "Oklahoma": "ok", "Oregon": "or", "Pennsylvania": "pa",
    "Rhode Island": "ri", "South Carolina": "sc", "South Dakota": "sd", "Tennessee": "tn", "Texas": "tx",
    "Utah": "ut", "Vermont": "vt", "Virginia": "va", "Washington": "wa", "West Virginia": "wv",
    "Wisconsin": "wi", "Wyoming": "wy",
}
# Longest first, so "West Virginia" wins over "Virginia" and "New York" isn't read as "York".
_STATE_RE = re.compile(r"\b(" + "|".join(re.escape(s) for s in sorted(STATES, key=len, reverse=True)) + r")\b",
                       re.IGNORECASE)


def find_state(text: str) -> str | None:
    """The first US state named in `text`, in its canonical spelling, or None."""
    m = _STATE_RE.search(text)
    if not m:
        return None
    return next(s for s in STATES if s.casefold() == m.group(1).casefold())


def find_states(text: str) -> list[str]:
    """Every distinct US state named in `text`, in order of first mention."""
    out: list[str] = []
    for m in _STATE_RE.finditer(text):
        s = next(s for s in STATES if s.casefold() == m.group(1).casefold())
        if s not in out:
            out.append(s)
    return out


def state_query_term(state: str) -> str:
    """How a state goes into a search query: quoted when it's more than one word."""
    return f'"{state}"' if " " in state else state


def state_in_hit(state: str, text_folded: str, url: str, host: str) -> bool:
    """Does a hit show this state? In its text (word start), in its URL (oregonlegislature.gov),
    or as a state host (*.or.us, *.state.or.us)."""
    name = state.casefold()
    if re.search(r"(?<![0-9a-z])" + re.escape(name), text_folded):
        return True
    if name.replace(" ", "") in url.casefold():
        return True
    return re.search(r"(?:^|\.)" + STATES[state] + r"\.us$", host.casefold()) is not None

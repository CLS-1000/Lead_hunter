"""US state bill identity: state + session + number, when the evidence says so.

Every state has an HB 4017, and so does every session of one legislature (Oregon's 2016
HB 4017 funded actuarial work; its 2022 HB 4017 proposed a data broker registry). So a bill
identifier is written as

    "OR HB 4017 (2022)"    state postal code, bill, session
    "HB 4017 (2022)"       state unknown
    "OR HB 4017"           session unknown
    "HB 4017"              neither known

Unknown parts are left out, never guessed. Session cues: an OLIS-style path (/2023R1/,
/2020S1/), "2023 Regular Session" / "2016 Session" / "2023 Oregon Legislative Session",
"Oregon Laws 2023", or a year right after the bill ("HB 4017 (2026)"). A page naming two
different sessions gives a session only to bills with an adjacent year. State: from the host
(oregonlegislature.gov, *.or.us), else from the text when it names exactly one state.

Two identifiers are `compatible` when the bill is the same and neither state nor session
conflicts (an unknown part matches anything); `exact` when all three are known and equal.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from pipeline.us_states import STATES, find_states

BILL_RE = re.compile(r"^(?:([A-Z]{2}) )?((?:HB|SB|HJR|SJR|HCR|SCR) \d+)(?: \((\d{4}(?:S\d)?)\))?$")
_ABBR = r"(HB|SB|HJR|SJR|HCR|SCR)\s?(\d{1,5})"
_YEAR = r"((?:19|20)\d{2})"
PATH_SESSION_RE = re.compile(r"/" + _YEAR + r"([rs])(\d)(?=/|$)", re.IGNORECASE)
TEXT_SESSION_RE = re.compile(r"\b" + _YEAR + r"\s+(?:[A-Za-z]+\s+)?(?:Regular\s+|Legislative\s+)?Session\b",
                             re.IGNORECASE)
SPECIAL_SESSION_RE = re.compile(r"\b" + _YEAR + r"\s+(First|Second|Third)\s+Special\s+Session\b", re.IGNORECASE)
LAWS_RE = re.compile(r"\b(?:" + "|".join(re.escape(s) for s in STATES) + r")\s+Laws\s+" + _YEAR + r"\b",
                     re.IGNORECASE)
# A postal code written right before the bill, upper case: 'OR HB2052', 'OR HB 2052' (LegiScan,
# BillTrack50). Case-sensitive, so the word 'or' never reads as Oregon.
CODE_BILL_RE = re.compile(r"(?<![A-Za-z])([A-Z]{2})\s+" + _ABBR + r"\b")
ADJACENT_YEAR_RE = re.compile(r"\b" + _ABBR + r"\s*\(" + _YEAR + r"\)")
_ORDINAL = {"first": 1, "second": 2, "third": 3}
_HOST_NAMES = sorted(((s.casefold().replace(" ", ""), s) for s in STATES), key=lambda x: -len(x[0]))


def parse_bill(value: str) -> tuple[str | None, str, str | None] | None:
    """'OR HB 4017 (2016)' -> ('OR', 'HB 4017', '2016'); not a bill -> None."""
    m = BILL_RE.match(value.strip())
    return (m.group(1), m.group(2), m.group(3)) if m else None


def format_bill(state: str | None, bill: str, session: str | None) -> str:
    return " ".join(filter(None, [state, bill])) + (f" ({session})" if session else "")


def compatible(a: str, b: str) -> bool:
    pa, pb = parse_bill(a), parse_bill(b)
    if not pa or not pb or pa[1] != pb[1]:
        return False
    return all(x is None or y is None or x == y for x, y in ((pa[0], pb[0]), (pa[2], pb[2])))


def exact(a: str, b: str) -> bool:
    pa, pb = parse_bill(a), parse_bill(b)
    return bool(pa and pb and None not in pa and pa == pb)


def session_year(session: str | None) -> str:
    return (session or "")[:4]


# Host labels that mark a legislature's own site: house.mo.gov, senate.mo.gov, lrl.mn.gov,
# legis.la.gov, capitol.texas.gov. A bare two-letter .gov (va.gov is Veterans Affairs,
# dmv.ny.gov is a DMV) gives no state on its own.
_LEGISLATIVE_LABEL = re.compile(r"^(?:house|senate|legis\w*|leg|lrl|capitol|assembly|legislature)$")


def _host_state(host: str) -> str | None:
    host = host.casefold()
    labels = host.split(".")
    if len(labels) >= 3 and labels[-1] == "gov" and any(_LEGISLATIVE_LABEL.match(x) for x in labels[:-2]):
        for state, code in STATES.items():   # house.mo.gov, documents.house.mo.gov
            if labels[-2] == code:
                return state
    for name, state in _HOST_NAMES:          # longest first: arkansas before kansas
        if name in host:
            return state
    for state, code in STATES.items():
        if re.search(r"(?:^|\.)" + code + r"\.us$", host):
            return state
    return None


def _sessions(text: str, path: str) -> set[str]:
    out = set()
    for m in PATH_SESSION_RE.finditer(path):
        out.add(m.group(1) if m.group(2).casefold() == "r" else f"{m.group(1)}S{m.group(3)}")
    for m in SPECIAL_SESSION_RE.finditer(text):
        out.add(f"{m.group(1)}S{_ORDINAL[m.group(2).casefold()]}")
    out |= {m.group(1) for m in TEXT_SESSION_RE.finditer(text)}
    out |= {m.group(1) for m in LAWS_RE.finditer(text)}
    return out


def qualify(bills: list[str], text: str, url: str = "") -> list[str]:
    """Plain bill identifiers ('HB 4017') found in a hit -> state/session-qualified ones."""
    if not bills:
        return []
    from pipeline.extract import BILL_DOTTED_RE, BILL_LONG_RE, bill_mentions  # local: extract imports us
    # read "House Bill 4017 (2026)" like "HB 4017 (2026)"
    flat = BILL_LONG_RE.sub(lambda m: bill_mentions(m.group(0))[0], text)
    flat = BILL_DOTTED_RE.sub(lambda m: bill_mentions(m.group(0))[0], flat)
    parts = urlsplit(url or "")
    state = _host_state(parts.hostname or "")
    if state is None:
        named = find_states(text)
        state = named[0] if len(named) == 1 else None
    code = STATES[state].upper() if state else None
    sessions = _sessions(flat, parts.path)
    common = next(iter(sessions)) if len(sessions) == 1 else None
    codes = {c for c in STATES.values()}
    prefixed: dict[str, set[str]] = {}
    for m in CODE_BILL_RE.finditer(flat):
        if m.group(1).casefold() in codes:
            prefixed.setdefault(f"{m.group(2)} {int(m.group(3))}", set()).add(m.group(1))
    adjacent: dict[str, set[str]] = {}
    for m in ADJACENT_YEAR_RE.finditer(flat):
        adjacent.setdefault(f"{m.group(1)} {int(m.group(2))}", set()).add(m.group(3))
    out = []
    for b in bills:
        years = adjacent.get(b, set())
        session = next(iter(years)) if len(years) == 1 else (None if years else common)
        own = prefixed.get(b, set())
        out.append(format_bill(next(iter(own)) if len(own) == 1 else code, b, session))
    return out


def qualify_identifiers(pairs: list[tuple[str, str]], text: str, url: str = "") -> list[tuple[str, str]]:
    bills = [v for k, v in pairs if k == "us_state_bill"]
    rest = [(k, v) for k, v in pairs if k != "us_state_bill"]
    return sorted(set(rest) | {("us_state_bill", v) for v in qualify(bills, text, url)})

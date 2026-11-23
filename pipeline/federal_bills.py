"""US federal bills as identifiers: 'H.R. 1566', 'HR 1566', 'H.R.1566' -> 'US HR 1566';
'S. 1379', 'S.1379' -> 'US S 1379'. When the text names exactly one Congress ('119th
Congress'), it's added: 'US HR 1566 (119th)'. Two Congresses named: none is guessed.

'S.' is easy to misread, so it counts only directly before a number and never after a
letter or a period: 'U.S. 2024', 'Jane S. Doe' and 'D.C. 20001' are not bills.
"""

from __future__ import annotations

import re

HR_RE = re.compile(r"(?<![A-Za-z.])H\.?\s?R\.?\s?(\d{1,5})\b")
S_RE = re.compile(r"(?<![A-Za-z.])S\.\s?(\d{1,5})\b")
CONGRESS_RE = re.compile(r"\b(\d{2,3}(?:st|nd|rd|th))\s+Congress\b", re.IGNORECASE)
FEDERAL_RE = re.compile(r"^US (HR|S) (\d+)(?: \((\d{2,3}(?:st|nd|rd|th))\))?$")


def find_federal_bills(text: str) -> list[str]:
    congresses = {m.group(1).lower() for m in CONGRESS_RE.finditer(text)}
    congress = next(iter(congresses)) if len(congresses) == 1 else None
    out = {("HR", int(m.group(1))) for m in HR_RE.finditer(text)} | {("S", int(m.group(1))) for m in S_RE.finditer(text)}
    return sorted(format_federal(ch, n, congress) for ch, n in out)


def format_federal(chamber: str, number: int, congress: str | None = None) -> str:
    return f"US {chamber} {number}" + (f" ({congress})" if congress else "")


def parse_federal(value: str) -> tuple[str, int, str | None] | None:
    """'US HR 1566 (119th)' -> ('HR', 1566, '119th'); not a federal bill -> None."""
    m = FEDERAL_RE.match(value.strip())
    return (m.group(1), int(m.group(2)), m.group(3)) if m else None


def federal_compatible(a: str, b: str) -> bool:
    """Same chamber and number, and the Congresses don't conflict (unknown matches anything)."""
    pa, pb = parse_federal(a), parse_federal(b)
    return bool(pa and pb and pa[:2] == pb[:2] and (pa[2] is None or pb[2] is None or pa[2] == pb[2]))


def search_text(value: str) -> str:
    """How a federal bill is written in documents, for a query: '"H.R. 1566" "119th Congress"'."""
    chamber, number, congress = parse_federal(value)
    quoted = f'"{"H.R." if chamber == "HR" else "S."} {number}"'
    return quoted + (f' "{congress} Congress"' if congress else "")

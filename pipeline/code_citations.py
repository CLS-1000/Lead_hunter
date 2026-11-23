"""State code citations as identifiers: administrative rules and statutes.

Citations are written in one normalized form per jurisdiction, like bills:

    admin_rule   "OAR 441-840"        Oregon Administrative Rules, chapter 441, division 840
                 "OAR 441-840-0010"   ... rule 0010 of that division
    statute      "ORS 646A.593"       Oregon Revised Statutes section

Patterns live in CITATIONS, keyed by jurisdiction (postal code), so another state's code
(e.g. Washington's WAC / RCW) is one more entry. Only Oregon ("or") is defined now.

A rule number needs its prefix ("OAR", "Or. Admin. R./Code"): a bare 441-840-0010 has the
same shape as an Oregon phone number (503-378-4400). A "Division 840" counts only next to its
chapter ("Chapter 441, Division 840", "Division 840 of Chapter 441").
"""

from __future__ import annotations

import re
from collections.abc import Callable

_HY = r"\s*[-‐‑‒–]\s*"   # hyphen, incl. the non-breaking / en-dash forms in PDFs
_OAR_PREFIX = r"(?:OAR|O\.A\.R\.|Or\.?\s+Admin\.?\s+(?:R|Code)\.?)\s*(?:§+\s*)?"

Rule = tuple[str, re.Pattern[str], Callable[[re.Match[str]], str]]


def _oar(m: re.Match[str]) -> str:
    return f"OAR {m['ch']}-{int(m['div']):03d}" + (f"-{m['rule']}" if m.groupdict().get("rule") else "")


CITATIONS: dict[str, list[Rule]] = {
    "or": [
        ("admin_rule", re.compile(r"\b" + _OAR_PREFIX + r"(?P<ch>\d{3})" + _HY + r"(?P<div>\d{3})"
                                  r"(?:" + _HY + r"(?P<rule>\d{4}))?\b"), _oar),
        ("admin_rule", re.compile(r"\b(?:OAR\s+)?[Cc]hapter\s+(?P<ch>\d{3})\s*,?\s*[Dd]ivision\s+(?P<div>\d{1,3})\b"),
         _oar),
        ("admin_rule", re.compile(r"\b[Dd]ivision\s+(?P<div>\d{1,3})\s*,?\s*(?:of\s+)?(?:OAR\s+)?[Cc]hapter\s+"
                                  r"(?P<ch>\d{3})\b"), _oar),
        ("statute", re.compile(r"\bORS\s*(?:§+\s*)?(?P<ch>\d{1,3}[A-C]?)\.(?P<sec>\d{3,4})\b"),
         lambda m: f"ORS {m['ch']}.{m['sec']}"),
    ],
}


def find_citations(text: str, jurisdictions: tuple[str, ...] | list[str] = ("or",)) -> list[tuple[str, str]]:
    """(kind, normalized citation) pairs found in `text`, sorted, for the given jurisdictions."""
    out: set[tuple[str, str]] = set()
    for j in jurisdictions:
        for kind, pattern, norm in CITATIONS.get(j, []):
            out |= {(kind, norm(m)) for m in pattern.finditer(text)}
    return sorted(out)


def mask_citations(text: str, jurisdictions: tuple[str, ...] | list[str] = ("or",)) -> str:
    """Blank citations out so the capitalized-name pass doesn't glue 'OAR' onto neighbours."""
    for j in jurisdictions:
        for _, pattern, _ in CITATIONS.get(j, []):
            text = pattern.sub(" | ", text)
    return text

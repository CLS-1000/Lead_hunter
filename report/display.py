"""Display-only text helpers for the brief.

Nothing here touches stored evidence or its hashes: these functions shape what the brief
prints (a headline, a prompt) from the stored text, never the other way round.
"""

from __future__ import annotations

import re

# Broken ligatures from PDF text extraction: the font's ligature glyph comes out as another
# letter. Small and explicit on purpose; anything else is left as received. The Latin forms are
# the ones the ledger actually holds (informaƟon, hƩps, aŌer); the Greek forms are kept too.
GLYPHS = {"Θ": "ti", "Σ": "tt", "Ɵ": "ti", "Ʃ": "tt", "Ō": "ft", "¶": "'", "ﬁ": "fi", "ﬂ": "fl"}
_GLYPH_RE = re.compile("|".join(map(re.escape, GLYPHS)))


def fix_glyphs(s: str | None) -> str:
    return _GLYPH_RE.sub(lambda m: GLYPHS[m.group(0)], s or "")


_MONTHS = ("january february march april june july august september october november december "
           "jan feb mar apr jun jul aug sep sept oct nov dec").split()
_TIME_RE = re.compile(
    r"\b(?:19|20)\d{2}\b|\b(?:since|after|before|during|until|through|as of)\b|"
    r"\b(?:last|past|this|next|recent|latest)\s+(?:\d+\s+)?(?:day|week|month|quarter|year|session)s?\b|"
    r"\b(?:today|yesterday|this week|this month|this year)\b|\b(?:" + "|".join(_MONTHS) + r")\b",
    re.IGNORECASE)


def time_limited(topic: str) -> bool:
    """Does the topic itself name a time window ('... in 2026', 'breaches last month')?"""
    return bool(_TIME_RE.search(topic or ""))

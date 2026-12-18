"""Display-only text helpers for the brief.

Nothing here touches stored evidence or its hashes: these functions shape what the brief
prints (a headline, a prompt) from the stored text, never the other way round.
"""

from __future__ import annotations

import re

# One glyph table, kept with the content decisions in pipeline/curate.py.
from pipeline.curate import GLYPHS, fix_glyphs  # noqa: E402,F401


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

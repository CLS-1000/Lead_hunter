"""Display-only text helpers for the brief.

Nothing here touches stored evidence or its hashes: these functions shape what the brief
prints (a headline, a prompt) from the stored text, never the other way round.
"""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

# Broken ligatures from PDF text extraction: the font's ligature glyph comes out as another
# letter. Small and explicit on purpose; anything else is left as received. The Latin forms are
# the ones the ledger actually holds (informaƟon, hƩps, aŌer); the Greek forms are kept too.
GLYPHS = {"Θ": "ti", "Σ": "tt", "Ɵ": "ti", "Ʃ": "tt", "Ō": "ft", "¶": "'", "ﬁ": "fi", "ﬂ": "fl"}
_GLYPH_RE = re.compile("|".join(map(re.escape, GLYPHS)))


def fix_glyphs(s: str | None) -> str:
    return _GLYPH_RE.sub(lambda m: GLYPHS[m.group(0)], s or "")


def _alnum(s: str) -> str:
    return re.sub(r"[^0-9a-z]", "", s.casefold())


# Site boilerplate: never a headline ('COPYRIGHT NOTICE' heading an NHTSA bulletin).
BOILERPLATE_TITLES = frozenset({
    "copyright notice", "copyright", "privacy policy", "privacy notice", "terms of use", "terms of service",
    "terms and conditions", "cookie policy", "page not found", "404 page not found", "404 not found", "not found",
    "404", "access denied", "error", "home", "home page", "untitled", "untitled document",
})


def norm_title(s: str | None) -> str:
    """'82nd OREGON ... Bill 2052 ' -> '82nd oregon ... bill 2052': case and punctuation folded."""
    return " ".join(re.findall(r"[0-9a-z]+", (s or "").casefold()))


_PAGINATION_RE = re.compile(r"^(?:page\s*)?\d+(?:\s*(?:of|/)\s*\d+)?$", re.IGNORECASE)


def is_junk_title(title: str | None, domain: str) -> bool:
    """Not a headline: empty, only numbers / pagination ('1 2 3 … 29', 'Page 1 of 3'),
    or only the site's own name ('Oregonlegislature' on olis.oregonlegislature.gov, 'Nhtsa')."""
    t = (title or "").strip()
    if not t or not re.search(r"[A-Za-z]", t) or _PAGINATION_RE.match(t):
        return True
    if re.fullmatch(r"[\d\s.,·|/-]+", t) or norm_title(t) in BOILERPLATE_TITLES:
        return True
    a = _alnum(t)
    labels = [x for x in (domain or "").casefold().split(".") if x not in ("www", "gov", "com", "org", "net", "us")]
    return bool(a) and (a in labels or a == "".join(labels))


def _first_sentence(snippet: str, limit: int = 110) -> str:
    s = fix_glyphs(snippet).strip()
    s = re.split(r"(?<=[a-z0-9)])\.\s|\s·\s|\n", s, maxsplit=1)[0].strip(" .·")
    if len(s) > limit:
        s = s[: limit - 1].rsplit(" ", 1)[0] + "…"
    return s


def display_title(title: str | None, url: str, snippet: str | None, domain: str) -> str:
    """The title to print as a headline. A junk title falls back to the snippet's first
    sentence, then to the URL path (without the host), then to the URL."""
    if not is_junk_title(title, domain):
        return fix_glyphs(title)
    first = _first_sentence(snippet or "")
    # a sentence, not a fragment: starts with a capital and has at least four words
    # ('B-Eng', 'January 18, 2023' and 'peace, health and safety...' don't qualify)
    if (first and not is_junk_title(first, domain) and first[0].isupper()
            and len(re.findall(r"[A-Za-z]{2,}", first)) >= 4):
        return first
    path = unquote(urlsplit(url or "").path).strip("/")
    if len(path) > 60:  # too long to read as a headline: its last meaningful segment
        segs = [s for s in path.split("/") if len(re.findall(r"[A-Za-z]", s)) >= 3]
        path = segs[-1] if segs else path
    return path or url


# Words that name no particular thing on their own: a lead made only of these is noise.
GENERIC_WORDS = frozenset("""
a an and the of on in for to at by with from or
business businesses service services regular special session sessions house senate committee committees
general assembly legislative legislature information system systems department office division state states
public home page online news report reports program programs act acts bill bills law laws rule rules
hearing hearings meeting meetings testimony member members chair staff help login read more contact
federal national county city agency agencies board commission council center centre group
""".split())


def is_generic_term(term: str) -> bool:
    """'Business Services', 'Regular Session', 'House Committee On Business': only generic
    words. Anything with a digit (a bill, a statute) or one specific word is not generic."""
    if re.search(r"\d", term):
        return False
    words = re.findall(r"[A-Za-z][A-Za-z'&-]*", term)
    return bool(words) and all(w.casefold() in GENERIC_WORDS for w in words)


_MONTHS = ("january february march april june july august september october november december "
           "jan feb mar apr jun jul aug sep sept oct nov dec").split()
_TIME_RE = re.compile(
    r"\b(?:19|20)\d{2}\b|\b(?:since|after|before|during|until|through|as of)\b|"
    r"\b(?:last|past|this|next|recent|latest)\s+(?:\d+\s+)?(?:day|week|month|quarter|year|session)s?\b|"
    r"\b(?:today|yesterday|this week|this month|this year)\b|\b(?:" + "|".join(_MONTHS) + r")\b",
    re.IGNORECASE)


_SMALL = frozenset("a an and the of on in for to at by with from or is are".split())


def only_topic_words(name: str, topic: str) -> bool:
    """'Data Broker' / 'Data Brokers Registry' for 'Oregon data broker registry': every significant
    word of the name starts with a topic word, so it only repeats the topic."""
    topic_words = [w for w in re.findall(r"[a-z0-9]+", (topic or "").casefold()) if w not in _SMALL]
    words = [w for w in re.findall(r"[a-z0-9]+", name.casefold()) if w not in _SMALL]
    return bool(words and topic_words) and all(any(w.startswith(t) for t in topic_words) for w in words)


def time_limited(topic: str) -> bool:
    """Does the topic itself name a time window ('... in 2026', 'breaches last month')?"""
    return bool(_TIME_RE.search(topic or ""))


# Office words that, after a state name alone, mean the name was cut mid-phrase ('Oregon Secretary' of State).
_OFFICE_WORDS = frozenset("secretary governor attorney treasurer senator representative auditor".split())


def is_state_fragment(term: str) -> bool:
    """'Oregon Secretary', 'Oregon Department', 'New York Department': a state name plus one
    generic or office word is a name cut mid-phrase, not a lead. 'Oregon Ducks' and
    'Oregon Governor Tina Kotek' are not."""
    from pipeline.us_states import STATES
    folded = " ".join(term.split()).casefold()
    for state in STATES:
        s = state.casefold()
        if folded.startswith(s + " "):
            rest = folded[len(s) + 1:].split()
            if len(rest) == 1 and (rest[0] in GENERIC_WORDS or rest[0] in _OFFICE_WORDS):
                return True
    return False


_PHONE_RE = re.compile(r"\(?\b\d{3}\)?[\s.-]?\d{3}[\s.-]\d{4}\b|\(\d{3}\)")


def status_key(title: str | None) -> str:
    """How Status matches titles on one site: case, punctuation (trailing '|…' included) and phone
    numbers ('503-378-6002', '(503)') aside. Bill numbers and addresses still count."""
    return norm_title(_PHONE_RE.sub(" ", title or ""))

"""Curation: the content decisions behind a brief, made here and stored in the index.

Design rule: the pipeline decides content; the brief only explains it. report/ may format, order
and lay out what this module stores, never decide what counts. Everything below is a pure
function of the index, so `--rebuild-index` replays it from the ledger's `topic_curated` events.

Per topic, `curate_topic` decides:
  * a display title for every lead (junk titles fall back to the snippet or the URL path) and
    its Status group (same title on the same site, case, punctuation and phone numbers aside);
  * which terms carried by tier 1/2 leads become leads: generic names ('Business Services'),
    the topic's own words ('Data Broker') and cut-off state names ('Oregon Secretary') don't;
  * bill-form folding: 'OR HB 2052' and 'HB 2052' fold into 'OR HB 2052 (2023)' only when that
    is the one most specific form of the bill seen on any lead of the topic, discarded included;
  * the ranked lead list, each with its carrier count, sites and strongest page.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote, urlsplit

from pipeline.bills import compatible, parse_bill
from pipeline.models import TIER_1, TIER_2, TIER_3
from pipeline.us_states import STATES

USABLE = (TIER_1, TIER_2)
TIER_RANK = {TIER_1: 0, TIER_2: 1, TIER_3: 2}

# ------------------------------------------------------------------ text

# Broken ligatures from PDF text extraction: the font's ligature glyph comes out as another
# letter. Small and explicit on purpose; anything else is left as received. The Latin forms are
# the ones the ledger actually holds (informaƟon, hƩps, aŌer); the Greek forms are kept too.
GLYPHS = {"Θ": "ti", "Σ": "tt", "Ɵ": "ti", "Ʃ": "tt", "Ō": "ft", "¶": "'", "ﬁ": "fi", "ﬂ": "fl"}
_GLYPH_RE = re.compile("|".join(map(re.escape, GLYPHS)))


def fix_glyphs(s: str | None) -> str:
    """Display only: stored evidence and its hashes keep the text as received."""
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
    """Not a headline: empty, only numbers / pagination ('1 2 3 … 29', 'Page 1 of 3'), site
    boilerplate, or only the site's own name ('Oregonlegislature' on olis.oregonlegislature.gov)."""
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
    """The headline for a lead. A junk title falls back to the snippet's first sentence (a real
    sentence: capitalized, four words or more), then to the URL path, cut to its last meaningful
    segment when longer than 60 characters."""
    if not is_junk_title(title, domain):
        return fix_glyphs(title)
    first = _first_sentence(snippet or "")
    cut_off = fix_glyphs(snippet or "").lstrip().startswith(("…", "...", "..", "‥"))  # starts mid-sentence
    if (first and not cut_off and not is_junk_title(first, domain) and first[0].isupper()
            and len(re.findall(r"[A-Za-z]{2,}", first)) >= 4):
        return first
    path = unquote(urlsplit(url or "").path).strip("/")
    named = _file_title(path.rsplit("/", 1)[-1])
    if named:
        return named
    if len(path) > 60:
        segs = [s for s in path.split("/") if len(re.findall(r"[A-Za-z]", s)) >= 3]
        path = segs[-1] if segs else path
    return path or url


_FILE_RE = re.compile(r"^(?P<stem>.+)\.(?P<ext>pdf|docx?|xlsx?|pptx?|txt|rtf|csv)$", re.IGNORECASE)


def _file_title(seg: str) -> str | None:
    """A document file name as a headline: 'data_broker_faq.pdf' -> 'Data broker faq [PDF]';
    a code-like name keeps its characters so it can still be searched: 'MC-11014521-0001 [PDF]'."""
    m = _FILE_RE.match(seg)
    if not m:
        return None
    stem, ext = m["stem"], m["ext"].upper()
    words = re.findall(r"[A-Za-z]+|\d+", stem)
    if sum(len(w) >= 3 and w.isalpha() for w in words) >= 2:
        text = " ".join(re.split(r"[_\s]+|(?<=[a-z])-(?=[a-z])", stem)).strip()
        stem = text[:1].upper() + text[1:]
    return f"{stem} [{ext}]"


_PHONE_RE = re.compile(r"\(?\b\d{3}\)?[\s.-]?\d{3}[\s.-]\d{4}\b|\(\d{3}\)")


def status_key(title: str | None) -> str:
    """Titles on one site are the same page for Status when they match with case, punctuation
    (trailing '|…' included) and phone numbers aside. Bill numbers and addresses still count."""
    return norm_title(_PHONE_RE.sub(" ", title or ""))


# ------------------------------------------------------------------ names

# Words that name no particular thing on their own: a lead made only of these is noise.
GENERIC_WORDS = frozenset("""
a an and the of on in for to at by with from or
business businesses service services regular special session sessions house senate committee committees
general assembly legislative legislature information system systems department office division state states
public home page online news report reports program programs act acts bill bills law laws rule rules
hearing hearings meeting meetings testimony member members chair staff help login read more contact
federal national county city agency agencies board commission council center centre group
""".split())
_OFFICE_WORDS = frozenset("secretary governor attorney treasurer senator representative auditor".split())
_SMALL = frozenset("a an and the of on in for to at by with from or is are".split())


def is_generic_term(term: str) -> bool:
    """'Business Services', 'Regular Session': only generic words (no digit, no specific word)."""
    if re.search(r"\d", term):
        return False
    words = re.findall(r"[A-Za-z][A-Za-z'&-]*", term)
    return bool(words) and all(w.casefold() in GENERIC_WORDS for w in words)


def only_topic_words(name: str, topic: str) -> bool:
    """'Data Broker' for 'Oregon data broker registry': every word starts with a topic word."""
    topic_words = [w for w in re.findall(r"[a-z0-9]+", (topic or "").casefold()) if w not in _SMALL]
    words = [w for w in re.findall(r"[a-z0-9]+", name.casefold()) if w not in _SMALL]
    return bool(words and topic_words) and all(any(w.startswith(t) for t in topic_words) for w in words)


def is_state_fragment(term: str) -> bool:
    """'Oregon Secretary', 'New York Department': a state name plus one generic or office word,
    a name cut mid-phrase. 'Oregon Ducks' and 'Oregon Governor Tina Kotek' are not."""
    folded = " ".join(term.split()).casefold()
    for state in STATES:
        s = state.casefold()
        if folded.startswith(s + " "):
            rest = folded[len(s) + 1:].split()
            if len(rest) == 1 and (rest[0] in GENERIC_WORDS or rest[0] in _OFFICE_WORDS):
                return True
    return False


def drop_reason(kind: str, term: str, topic: str) -> str | None:
    """Why a term carried by a usable lead is not a lead; None when it is one."""
    if kind != "entity":
        return None
    if is_generic_term(term):
        return "generic words only"
    if is_state_fragment(term):
        return "state name cut mid-phrase"
    if only_topic_words(term, topic):
        return "only the topic's own words"
    return None


# ------------------------------------------------------------------ bills

def _known_parts(bill: str) -> int:
    state, _, session = parse_bill(bill)
    return (state is not None) + (session is not None)


def bill_fold_targets(lead_forms: set[str], all_forms: set[str]) -> dict[str, str]:
    """{less specific form: the one most specific form it folds into}. `all_forms` is every bill
    form on every lead of the topic (any tier, discarded included): a session seen only on a
    discarded page still counts, so a no-session form folds only when one session appears anywhere,
    and only into a form that is itself a lead."""
    bills = [t for t in lead_forms if parse_bill(t)]
    pool = set(bills) | {f for f in all_forms if parse_bill(f)}

    def more_specific(t: str) -> list[str]:
        return [u for u in pool if u != t and compatible(t, u) and _known_parts(u) > _known_parts(t)]

    out = {}
    for t in bills:
        tops = [u for u in more_specific(t) if not more_specific(u)]
        if len(tops) == 1 and tops[0] in lead_forms:
            out[t] = tops[0]
    return out


# ------------------------------------------------------------------ curation

def curate_topic(leads: list[dict[str, Any]], topic: str, issued: set[str]) -> dict[str, Any]:
    """Decide what a topic's brief shows. `leads`: every lead of the topic (any tier) as dicts with
    lead_id, title, url, snippet, domain, tier, score, first_seen_at and terms [(type, value)].
    `issued`: casefolded terms already searched as clues or pivots. Pure and deterministic."""
    order = sorted(leads, key=lambda d: (TIER_RANK.get(d["tier"], 3), -(d["score"] or 0), d["lead_id"]))
    display: dict[str, dict[str, Any]] = {}
    groups: dict[tuple[str, str], list[str]] = {}
    for d in order:
        title = display_title(d["title"], d["url"], d["snippet"], d["domain"])
        key = f"{d['domain']}|{status_key(title)}"
        display[d["lead_id"]] = {"display_title": title, "title_group": key}
        if d["tier"] in USABLE:
            groups.setdefault(key, []).append(d["lead_id"])
    for members in groups.values():
        for i, lid in enumerate(members):
            display[lid] |= {"group_rep": int(i == 0), "group_pages": len(members) if i == 0 else 0}
    for lid, row in display.items():
        row.setdefault("group_rep", 0)
        row.setdefault("group_pages", 0)

    usable = [d for d in order if d["tier"] in USABLE]
    kinds: dict[str, str] = {}
    carriers: dict[str, list[dict[str, Any]]] = {}
    for d in usable:
        for kind, value in d["terms"]:
            if kind not in ("identifier", "entity"):
                continue
            kinds.setdefault(value, kind)
            if d not in carriers.setdefault(value, []):
                carriers[value].append(d)
    all_forms = {v for d in leads for k, v in d["terms"] if k == "identifier"}
    folds = bill_fold_targets({t for t, k in kinds.items() if k == "identifier"}, all_forms)

    terms, merged = [], {}
    for value in sorted(kinds):
        kind = kinds[value]
        reason = drop_reason(kind, value, topic)
        canonical = folds.get(value, value)
        status = "drop" if reason else ("fold" if canonical != value else "keep")
        terms.append({"term_type": kind, "term_value": value, "status": status,
                      "reason": reason or (f"folds into {canonical}" if status == "fold" else None),
                      "canonical": canonical})
        if not reason:
            bucket = merged.setdefault(canonical, {})
            for d in carriers[value]:
                bucket[d["lead_id"]] = d

    ranked = []
    for canonical, by_id in merged.items():
        cs = sorted(by_id.values(), key=lambda d: (-(d["score"] or 0), d["lead_id"]))
        kind = kinds[canonical]
        w = (1.0 if kind == "identifier" else 0.5) * sum(d["score"] or 0 for d in cs)
        best = cs[0]
        bill = parse_bill(canonical) if kind == "identifier" else None
        ranked.append({
            "term": canonical, "kind": kind, "weight": round(w, 4), "carriers": len(cs),
            "domains": sorted({d["domain"] for d in cs}), "best_lead_id": best["lead_id"],
            "best_title": display[best["lead_id"]]["display_title"], "best_url": best["url"],
            "first_seen": min(d["first_seen_at"] for d in cs),
            "pivoted": int(canonical.casefold() in issued),
            "state_unknown": int(bool(bill and bill[0] is None)),
        })
    ranked.sort(key=lambda r: (-r["weight"], r["term"]))
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    return {"display": display, "terms": terms, "leads": ranked}


def topic_inputs(store, topic_id: str) -> list[dict[str, Any]]:
    """Every lead of a topic, any tier, with its terms, as `curate_topic` takes them."""
    terms: dict[str, list[tuple[str, str]]] = {}
    for r in store.db.execute(
            """SELECT t.lead_id, t.term_type, t.term_value FROM lead_terms t JOIN leads l USING(lead_id)
               WHERE l.topic_id=? ORDER BY t.lead_id, t.term_type, t.term_value""", (topic_id,)):
        terms.setdefault(r[0], []).append((r[1], r[2]))
    return [{"lead_id": r["lead_id"], "title": r["title"], "url": r["normalized_url"], "snippet": r["snippet"],
             "domain": r["domain"], "tier": r["tier"], "score": r["score"], "first_seen_at": r["first_seen_at"],
             "terms": terms.get(r["lead_id"], [])}
            for r in store.db.execute("SELECT * FROM leads WHERE topic_id=? ORDER BY lead_id", (topic_id,))]


def curate_store(store, topic_id: str, topic_text: str, run_id: str) -> dict[str, Any]:
    """Curate one topic from the index and record the decisions as a `topic_curated` event."""
    issued = {r[0].casefold() for r in store.db.execute("SELECT term_value FROM pivots WHERE topic_id=?", (topic_id,))}
    result = curate_topic(topic_inputs(store, topic_id), topic_text, issued)
    store.append("topic_curated", {"topic_id": topic_id, "topic": topic_text, **result}, run_id)
    return result


def curate_all(store, topic_names: dict[str, str] | None, run_id: str) -> None:
    """Curate every topic in the index. Topic text: the investigation's, else `topic_names`
    (watchlist `topic`), else the ID."""
    names = dict(topic_names or {})
    names.update({r[0]: r[1] for r in store.db.execute("SELECT inv_id, topic FROM investigations")})
    for (tid,) in store.db.execute("SELECT DISTINCT topic_id FROM leads WHERE topic_id IS NOT NULL ORDER BY 1").fetchall():
        curate_store(store, tid, names.get(tid) or tid, run_id)

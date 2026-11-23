"""RawRecord -> Lead. Pure functions: reads evidence, never modifies it."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from pipeline.bills import qualify_identifiers
from pipeline.canonical import (
    canonical_hash,
    content_hash,
    domain_of,
    lead_id_for,
    normalize_identifier,
    normalize_url,
)
from pipeline.code_citations import find_citations, mask_citations
from pipeline.federal_bills import find_federal_bills
from pipeline.models import Extracted, Lead, RawRecord

DEFAULT_ID_PATTERNS = {
    "cve": r"\bCVE-\d{4}-\d{4,7}\b",
    "sec_accession": r"\b\d{10}-\d{2}-\d{6}\b",
    "federal_case": r"\b\d{1,2}:\d{2}-(?:cv|cr|mj|bk)-\d{3,6}\b",
    "us_state_bill": r"\b(?:HB|SB|HJR|SJR|HCR|SCR)\s?\d{1,5}\b",
}
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
ISO_DATE_RE = re.compile(r"\b(20\d{2}|19\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b")
LONG_DATE_RE = re.compile(
    r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
    r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+(\d{1,2}),\s+(\d{4})\b"
)
CAP_SEQ_RE = re.compile(r"\b[A-Z][A-Za-z&'-]*(?:[ \t]+[A-Z][A-Za-z&'-]*){1,3}\b")
LEADING_STOP = {"The", "A", "An", "This", "That", "In", "On", "At", "For", "And", "Of", "By", "To", "One", "Two",
                "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Several", "Some", "Many", "Most"}
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def parse_date(value: Any) -> str | None:
    """Best-effort ISO-8601 (UTC) from ISO or RFC-2822 strings. Unparseable -> None
    (we record 'unknown', we don't invent a date)."""
    if not value:
        return None
    s = str(value).strip()
    for parser in (_parse_iso, _parse_rfc2822):
        dt = parser(s)
        if dt:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.astimezone(UTC).replace(microsecond=0).isoformat()
    return None


def _parse_iso(s: str) -> datetime | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_rfc2822(s: str) -> datetime | None:
    try:
        return parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        return None


def find_dates(text: str) -> list[str]:
    found = {m.group(0) for m in ISO_DATE_RE.finditer(text)}
    for m in LONG_DATE_RE.finditer(text):
        mon = _MONTHS[m.group(1)[:3].lower()]
        try:
            found.add(datetime(int(m.group(3)), mon, int(m.group(2))).date().isoformat())
        except ValueError:
            pass
    return sorted(found)


# Spelled-out and dotted bill forms, folded into the us_state_bill abbreviations:
# "House Bill 2052" / "H.B. 2052" -> HB 2052, "Senate Joint Resolution 5" / "S.J.R. 5" -> SJR 5.
_BILL_KINDS = {("house", "bill"): "HB", ("senate", "bill"): "SB",
               ("house", "joint resolution"): "HJR", ("senate", "joint resolution"): "SJR",
               ("house", "concurrent resolution"): "HCR", ("senate", "concurrent resolution"): "SCR"}
BILL_LONG_RE = re.compile(r"\b(House|Senate)\s+(Bill|Joint\s+Resolution|Concurrent\s+Resolution)\s+"
                          r"(?:No\.?\s*)?(\d{1,5})\b", re.IGNORECASE)
BILL_DOTTED_RE = re.compile(r"\b([HS])\.\s?(B|J\.\s?R|C\.\s?R)\.?\s?(\d{1,5})\b")


def bill_mentions(text: str) -> list[str]:
    """Spelled-out / dotted bill mentions in `text`, as abbreviations ('HB 2052')."""
    out = []
    for m in BILL_LONG_RE.finditer(text):
        kind = _BILL_KINDS[(m.group(1).casefold(), " ".join(m.group(2).casefold().split()))]
        out.append(f"{kind} {int(m.group(3))}")
    for m in BILL_DOTTED_RE.finditer(text):
        out.append(f"{m.group(1)}{m.group(2).replace('.', '').replace(' ', '')} {int(m.group(3))}")
    return out


def find_identifiers(text: str, patterns: dict[str, str]) -> list[tuple[str, str]]:
    out: set[tuple[str, str]] = set()
    for kind, pat in patterns.items():
        for m in re.finditer(pat, text, flags=re.I if kind == "cve" else 0):
            out.add((kind, normalize_identifier(m.group(0))))
    if "us_state_bill" in patterns:
        out |= {("us_state_bill", b) for b in bill_mentions(text)}
    return sorted(out)


def candidate_entities(body: str, patterns: dict[str, str], exclude_folded: set[str],
                       citations: tuple[str, ...] | list[str] = ("or",)) -> list[str]:
    """Capitalized 2-4 word phrases from prose (not titles: Title Case is noise).
    Identifiers are masked first so 'HB 9999' doesn't glue onto neighbours, and
    sentences/lines are split so phrases never span a boundary."""
    masked = body
    for pat in patterns.values():
        masked = re.sub(pat, " | ", masked)
    if "us_state_bill" in patterns:  # "House Bill 2052" is an identifier, not a name
        masked = BILL_DOTTED_RE.sub(" | ", BILL_LONG_RE.sub(" | ", masked))
    masked = mask_citations(masked, citations)  # "OAR 441-840" is an identifier, not part of a name
    out: list[str] = []
    for chunk in re.split(r"[.;:!?|\n()\[\],\"]+", masked):
        for m in CAP_SEQ_RE.finditer(chunk):
            words = m.group(0).split()
            while words and words[0] in LEADING_STOP:
                words = words[1:]
            phrase = " ".join(words)
            folded = phrase.casefold()
            if len(words) < 2 or phrase in out or any(len(w) < 2 for w in words):
                continue
            if any(x in folded or folded in x for x in exclude_folded):
                continue  # already a watchlist entity (or contains one)
            out.append(phrase)
    return out


def extract_signals(text: str, topic: dict[str, Any], cfg: dict[str, Any], source_url: str,
                    body: str | None = None, id_only_text: str = "") -> Extracted:
    """`id_only_text` (a search engine's extra snippets) is read for identifiers only: never for
    names, keywords, dates or URLs, and it is not evidence (it stays out of raw_hash)."""
    ecfg = cfg.get("extract", {})
    patterns = ecfg.get("identifier_patterns") or DEFAULT_ID_PATTERNS
    folded = text.casefold()

    matched = sorted({e for e in topic.get("entities", []) if e.casefold() in folded})
    keywords = sorted({k for k in topic.get("keywords", []) if k.casefold() in folded})
    matched_folded = {m.casefold() for m in matched}

    jurisdictions = ecfg.get("code_citations", ["or"])
    id_text = f"{text}\n{id_only_text}" if id_only_text else text
    candidates = candidate_entities(body if body is not None else text, patterns, matched_folded, jurisdictions)
    candidates = candidates[: int(ecfg.get("max_candidate_entities", 15))]

    urls = sorted({normalize_url(u.rstrip(".,;:")) for u in URL_RE.findall(text)} - {""})
    domains = sorted({d for d in [domain_of(source_url), *(domain_of(u) for u in urls)] if d})

    return Extracted(
        entities_matched=tuple(matched),
        entities_candidate=tuple(candidates),
        # bills carry state + session when the hit shows them ("OR HB 4017 (2016)"), see pipeline.bills
        identifiers=tuple(sorted(set(qualify_identifiers(find_identifiers(id_text, patterns), id_text, source_url))
                                 | set(find_citations(id_text, jurisdictions))
                                 | ({("us_federal_bill", b) for b in find_federal_bills(id_text)}
                                    if ecfg.get("federal_bills", True) else set()))),
        domains=tuple(domains),
        urls=tuple(urls),
        dates=tuple(find_dates(text)),
        keywords_matched=tuple(keywords),
    )


def extract_lead(record: RawRecord, topic: dict[str, Any], cfg: dict[str, Any]) -> Lead:
    p = record.payload
    url = str(p.get("url") or record.source_url)
    title = str(p.get("title") or "")
    snippet = str(p.get("snippet") or "")
    extra = (p.get("source_fields") or {}).get("extra_snippets") if isinstance(p.get("source_fields"), dict) else None
    extra_text = "\n".join(str(x) for x in extra) if isinstance(extra, list) else ""
    extracted = extract_signals(f"{title}\n{snippet}", topic, cfg, url, body=snippet, id_only_text=extra_text)
    chash = canonical_hash(url, title, tuple(v for _, v in extracted.identifiers))
    return Lead(
        lead_id=lead_id_for(chash),
        canonical_hash=chash,
        normalized_url=normalize_url(url),
        content_hash=content_hash(title, snippet),
        domain=domain_of(url),
        title=title,
        snippet=snippet,
        published_at=parse_date(p.get("published_at")),
        topic_id=record.topic_id,
        query_id=record.query_id,
        raw_hash=record.raw_hash,
        fetched_at=record.fetched_at,
        extracted=extracted,
        parent_lead_id=record.parent_lead_id,
        hop=record.hop,
        source_meta=dict(p.get("source_meta") or {}),
    )

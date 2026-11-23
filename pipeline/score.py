"""Rule-based, deterministic scoring (0-100) and tier assignment.

`score_lead` is a pure function of (lead, context, config, now). The store
builds the context (novelty at first sight, velocity, mirrors, corroboration);
this module decides what those facts are worth.

Verification is never inferred from score. Tier 1 needs score >= tier_1_min
AND one explicit provenance rule:
  A) the lead's own source is primary / high-credibility, or
  B) one of its identifiers appears on >= N *other* domains that each meet the
     corroboration credibility floor (mirrors / syndicated copies excluded).
A high score without either rule stays Tier 2 with a reason saying so.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import unquote, urlsplit

from pipeline.bills import compatible, exact, parse_bill
from pipeline.federal_bills import federal_compatible, parse_federal
from pipeline.extract import DEFAULT_ID_PATTERNS
from pipeline.models import TIER_1, TIER_2, TIER_3, Lead, ScoreResult
from pipeline.us_states import STATES, state_in_hit

# Hosts that are government even without a .gov suffix: US state domains like
# secure.sos.state.or.us (the older state.<postal code>.us namespace).
DEFAULT_PRIMARY_HOST_PATTERNS = (r"(?:^|\.)state\.[a-z]{2}\.us$",)


@dataclass(frozen=True)
class ScoringContext:
    first_novelty: float = 1.0
    distinct_queries: int = 1
    hit_count: int = 1
    mirror_of: str | None = None
    # identifier value -> other domains (not this lead's domain, not mirrors) carrying it
    corroboration: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # extra on-target terms (e.g. the pivot term that produced this lead)
    extra_terms: tuple[str, ...] = ()


def credibility(domain: str, cfg: dict[str, Any]) -> float:
    c = cfg.get("credibility", {})
    if domain == "local-file":
        return float(c.get("file_scheme_credibility", 0.5))
    table: dict[str, float] = c.get("domains", {})
    d = (domain or "").lower()
    # exact, then walk up parent domains: a.b.cisa.gov -> b.cisa.gov -> cisa.gov
    parts = d.split(".")
    for i in range(len(parts) - 1):
        cand = ".".join(parts[i:])
        if cand in table:
            return float(table[cand])
    if any(d.endswith(sfx) for sfx in c.get("primary_suffixes", [])) or any(
            re.search(pat, d) for pat in c.get("primary_host_patterns", DEFAULT_PRIMARY_HOST_PATTERNS)):
        return float(c.get("verification_primary_default", 0.95))
    return float(c.get("default", 0.3))


def has_word(text_folded: str, word: str) -> bool:
    """`word` starts a word in the text: 'broker' matches 'brokers', 'data' doesn't match 'metadata'."""
    return re.search(r"(?<![0-9a-z])" + re.escape(word.casefold()), text_folded) is not None


def topic_words_needed(n: int) -> int:
    """All words for short topics (n <= 2); otherwise all but one, never fewer than 2."""
    return n if n <= 2 else max(2, n - 1)


def topic_words_present(words: list[str], haystack_folded: str) -> int:
    return sum(has_word(haystack_folded, w) for w in words)


def url_path(url: str) -> str:
    """The URL's path, decoded and casefolded ('/data-brokers-registry/...'). Not the host."""
    return unquote(urlsplit(url or "").path).casefold()


def is_on_target(lead: Lead, topic: dict[str, Any], extra_terms: tuple[str, ...] = (),
                 bill_pattern: str | None = None) -> bool:
    """On-target = mentions a watchlist entity, a watchlist identifier, or the pivot
    term that produced it. Keywords alone ('vulnerability') are too generic.

    In an investigation, a clue/path term alone isn't enough: the hit must also carry
    at least one significant word of the topic, so a generic clue ('Opt Out') can't
    pull unrelated pages on-target by itself.

    When the topic names a US state, a bill number (`bill_pattern`) only counts if the
    hit shows that state too: every state has an HB 4017."""
    if lead.extracted.entities_matched:
        return True
    text = f"{lead.title}\n{lead.snippet}".casefold()
    # Ad hoc investigation topics: enough of the topic's significant words, at word starts,
    # in the title, snippet or URL path (official pages often put the subject only in the path).
    words = topic.get("all_words") or []
    if words and topic_words_present(words, f"{text}\n{url_path(lead.normalized_url)}") >= topic_words_needed(len(words)):
        return True
    state = topic.get("state")
    stated = state_in_hit(state, text, lead.normalized_url, lead.domain) if state else True

    hit_bills = [v for k, v in lead.extracted.identifiers if k == "us_state_bill"]
    code = STATES[state].upper() if state else None
    if code and any((parse_bill(b) or (None,))[0] == code for b in hit_bills):
        stated = True  # 'OR HB2052': the bill itself carries the topic's state

    def counts(term: str) -> bool:  # a bill number counts only alongside the topic's state
        return stated or not parse_bill(term)

    hit_ids = {v.casefold() for _, v in lead.extracted.identifiers}

    def mentioned(term: str) -> bool:
        # bills by identity (state + session + number must not conflict); other identifiers by their
        # normalized form (OAR 441-840 however it's hyphenated); anything else as text
        if parse_bill(term):
            return any(compatible(term, b) for b in hit_bills)
        if parse_federal(term):  # 'US HR 1566 (119th)' matches a hit's 'US HR 1566'
            return any(federal_compatible(term, v) for k, v in lead.extracted.identifiers if k == "us_federal_bill")
        return term.casefold() in hit_ids or term.casefold() in text

    topic_ids = [t for t in topic.get("identifiers", []) if t]
    if any(mentioned(t) and counts(t) for t in topic_ids) or any(
        v.casefold() in {t.casefold() for t in topic_ids} and counts(v) for _, v in lead.extracted.identifiers
    ):
        return True
    # A clue bill whose identity the hit matches exactly (state, session, number all known
    # and equal) is the same bill: on-target on its own, no topic word needed.
    if any(parse_bill(t) and any(exact(t, b) for b in hit_bills) for t in extra_terms):
        return True
    if not any(t and mentioned(t) and counts(t) for t in extra_terms):
        return False
    if topic.get("investigation"):
        # The state alone never counts as the topic word: every page about the state has it.
        state_words = set(state.casefold().split()) if state else set()
        own = [w for w in words if w.casefold() not in state_words] or words
        return any(has_word(text, w) for w in own)
    return True


def density(lead: Lead, cfg: dict[str, Any]) -> float:
    e = lead.extracted
    weighted = (
        2.0 * len(e.identifiers)
        + 1.5 * len(e.entities_matched)
        + 0.5 * len(e.keywords_matched)
        + min(2.0, 0.25 * len(e.entities_candidate))
        + min(1.0, 0.5 * len(e.dates))
        + min(1.0, 0.25 * len(e.urls))
    )
    sat = float(cfg.get("scoring", {}).get("density_saturation", 6))
    return min(1.0, weighted / sat) if sat > 0 else 0.0


def recency(published_at: str | None, now: datetime, cfg: dict[str, Any]) -> float:
    s = cfg.get("scoring", {})
    if not published_at:
        return float(s.get("unknown_date_recency", 0.3))
    pub = datetime.fromisoformat(published_at)
    age_days = max(0.0, (now - pub).total_seconds() / 86400)
    half_life = float(s.get("recency_half_life_days", 14))
    return 0.5 ** (age_days / half_life) if half_life > 0 else 0.0


def velocity(distinct_queries: int, cfg: dict[str, Any]) -> float:
    sat = int(cfg.get("scoring", {}).get("velocity_saturation_queries", 4))
    if sat <= 1:
        return 1.0
    return min(1.0, max(0, distinct_queries - 1) / (sat - 1))


def score_lead(lead: Lead, ctx: ScoringContext, topic: dict[str, Any], cfg: dict[str, Any], now: datetime) -> ScoreResult:
    s = cfg.get("scoring", {})
    w = s.get("weights", {"credibility": 40, "density": 20, "novelty": 20, "recency_velocity": 20})
    tiers = s.get("tiers", {})
    t1, t2 = float(tiers.get("tier_1_min_score", 70)), float(tiers.get("tier_2_min_score", 40))
    ver = s.get("verification", {})

    meta = lead.source_meta or {}
    # An adapter-supplied credibility (e.g. a threat-signal-console source tier)
    # replaces the domain table: the URL of a catalog entry says less than its tier.
    cred = float(meta["credibility"]) if meta.get("credibility") is not None else credibility(lead.domain, cfg)
    comps = {
        "credibility": cred,
        "density": density(lead, cfg),
        "novelty": max(0.0, min(1.0, ctx.first_novelty)),
        "recency_velocity": 0.7 * recency(lead.published_at, now, cfg) + 0.3 * velocity(ctx.distinct_queries, cfg),
    }
    breakdown = {k: round(float(w.get(k, 0)) * v, 2) for k, v in comps.items()}
    score = round(min(100.0, sum(breakdown.values())), 2)
    breakdown |= {f"{k}_raw": round(v, 4) for k, v in comps.items()}

    if ctx.mirror_of:
        return ScoreResult(score, TIER_3, (f"duplicate_content_mirror_of:{ctx.mirror_of}",), breakdown)
    if str(meta.get("analyst_call", "")).upper() == "NOISE":
        # A human already looked at this upstream and called it noise; respect that.
        return ScoreResult(score, TIER_3, (f"analyst_verdict:NOISE ({meta.get('origin', 'upstream')})",), breakdown)
    patterns = cfg.get("extract", {}).get("identifier_patterns") or {}
    bill_pattern = patterns.get("us_state_bill", DEFAULT_ID_PATTERNS["us_state_bill"])
    if not is_on_target(lead, topic, ctx.extra_terms, bill_pattern):
        return ScoreResult(score, TIER_3, ("off_target: no watchlist entity/identifier/pivot term",), breakdown)
    if score < t2:
        return ScoreResult(score, TIER_3, (f"low_score<{t2:g}",), breakdown)

    if score >= t1:
        if cred >= float(ver.get("primary_min_credibility", 0.9)):
            src = meta.get("source_name") or lead.domain
            return ScoreResult(score, TIER_1, (f"primary_source:{src}(cred={cred:g})",), breakdown, "primary_source")
        floor = float(ver.get("corroboration_min_credibility", 0.6))
        need = int(ver.get("corroboration_min_sources", 2))
        for ident in sorted(ctx.corroboration):
            good = sorted({d for d in ctx.corroboration[ident] if credibility(d, cfg) >= floor})
            if len(good) >= need:
                return ScoreResult(
                    score, TIER_1, (f"corroborated:{ident} by {','.join(good)}",), breakdown, "corroboration"
                )
        return ScoreResult(score, TIER_2, ("high_score_unverified: needs primary confirmation or corroboration",), breakdown)

    return ScoreResult(score, TIER_2, ("plausible: needs primary confirmation or pivot",), breakdown)

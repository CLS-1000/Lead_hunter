"""Shared, immutable data shapes passed between collectors, pipeline and report."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

TIER_1 = "tier_1_verified"
TIER_2 = "tier_2_unverified"
TIER_3 = "tier_3_discarded"
TIERS = (TIER_1, TIER_2, TIER_3)


@dataclass(frozen=True)
class Query:
    """One concrete query to run. `query_id` is stable across runs (dates excluded)."""

    query_id: str
    topic_id: str
    angle: str
    text: str
    term: str = ""
    parent_lead_id: str | None = None
    hop: int = 0
    engine: str = ""  # dialect the text was compiled for (e.g. moby-dork "google"); "" = as written
    compiled_id: str = ""  # moby-dork hash_id: fingerprint of the query's logic (term order ignored)


@dataclass(frozen=True)
class NormalizedResult:
    """A search hit after backend-specific fields are mapped to one shape."""

    url: str
    title: str
    snippet: str
    published_at: str | None
    rank: int
    raw: dict[str, Any]
    retrieval: dict[str, Any] = field(default_factory=dict)  # {"source": "live"|"cache", "cache_key", "fetched_at"}


@dataclass(frozen=True)
class RawRecord:
    """Evidence exactly as fetched, plus provenance. Never mutated downstream.

    `raw_hash` covers only the payload's evidence fields (see
    pipeline.canonical.evidence_key): not fetched_at, query, engine ranking or
    triage state, so the same evidence found again hashes identically.
    """

    raw_hash: str
    query_id: str
    topic_id: str
    source_url: str
    fetched_at: str
    adapter: str
    payload: dict[str, Any]
    parent_lead_id: str | None = None
    hop: int = 0
    engine: str = ""
    compiled_id: str = ""
    hash_version: int = 2
    # How the hit was obtained, not evidence (outside raw_hash): {"source": "live"|"cache",
    # "cache_key", "fetched_at" (when the response was fetched live)}. {} = not a search hit.
    retrieval: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class Extracted:
    entities_matched: tuple[str, ...] = ()
    entities_candidate: tuple[str, ...] = ()
    identifiers: tuple[tuple[str, str], ...] = ()  # (kind, value)
    domains: tuple[str, ...] = ()
    urls: tuple[str, ...] = ()
    dates: tuple[str, ...] = ()
    keywords_matched: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "entities_matched": list(self.entities_matched),
            "entities_candidate": list(self.entities_candidate),
            "identifiers": [list(x) for x in self.identifiers],
            "domains": list(self.domains),
            "urls": list(self.urls),
            "dates": list(self.dates),
            "keywords_matched": list(self.keywords_matched),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Extracted":
        return cls(
            entities_matched=tuple(d.get("entities_matched", ())),
            entities_candidate=tuple(d.get("entities_candidate", ())),
            identifiers=tuple(tuple(x) for x in d.get("identifiers", ())),  # type: ignore[misc]
            domains=tuple(d.get("domains", ())),
            urls=tuple(d.get("urls", ())),
            dates=tuple(d.get("dates", ())),
            keywords_matched=tuple(d.get("keywords_matched", ())),
        )


@dataclass(frozen=True)
class Lead:
    """A candidate lead derived from one RawRecord. Points back to its evidence."""

    lead_id: str
    canonical_hash: str
    normalized_url: str
    content_hash: str
    domain: str
    title: str
    snippet: str
    published_at: str | None
    topic_id: str
    query_id: str
    raw_hash: str
    fetched_at: str
    extracted: Extracted
    parent_lead_id: str | None = None
    hop: int = 0
    # Facts an adapter knows about its source that a URL can't say, e.g. a
    # threat-signal-console source tier or analyst verdict. Latest observation wins.
    source_meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["extracted"] = self.extracted.to_dict()
        return d


@dataclass(frozen=True)
class ScoreResult:
    score: float
    tier: str
    reasons: tuple[str, ...]
    breakdown: dict[str, float] = field(default_factory=dict)
    verified_by: str | None = None

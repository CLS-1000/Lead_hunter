from __future__ import annotations

from pipeline.canonical import evidence_hash
from pipeline.config import topic_by_id
from pipeline.extract import extract_lead
from pipeline.models import RawRecord


def make_record(url: str, title: str = "Acme Gateway advisory", snippet: str = "Acme Gateway CVE-2099-10001",
                published_at: str | None = "2026-11-20T00:00:00Z", query_id: str = "q1",
                topic_id: str = "acme_vuln", fetched_at: str = "2026-11-21T12:00:00+00:00",
                parent_lead_id: str | None = None, hop: int = 0) -> RawRecord:
    payload = {"url": url, "title": title, "snippet": snippet, "published_at": published_at}
    return RawRecord(raw_hash=evidence_hash("search", payload), query_id=query_id, topic_id=topic_id, source_url=url,
                     fetched_at=fetched_at, adapter="test", payload=payload,
                     parent_lead_id=parent_lead_id, hop=hop)


def ingest(store, cfg, record, run_id="run_test"):
    lead = extract_lead(record, topic_by_id(cfg, record.topic_id), cfg)
    is_new = store.observe(record, lead, run_id)
    return lead, is_new


def with_curation(data: dict) -> dict:
    """Hand-made brief data plus the curation the pipeline would have stored for it
    (pipeline.curate.curate_topic per topic), so build_brief reads decisions, never makes them."""
    from pipeline.curate import curate_topic
    from pipeline.models import TIER_1, TIER_2, TIER_3

    names, issued = data.get("topic_names") or {}, set(data.get("issued_pivots") or [])
    by_topic: dict = {}
    for t in (TIER_1, TIER_2, TIER_3):
        for ld in data["tiers"][t]:
            by_topic.setdefault(ld["topic_id"], []).append({
                "lead_id": ld["lead_id"], "title": ld["title"], "url": ld["url"], "snippet": ld["snippet"],
                "domain": ld["domain"], "tier": ld["tier"], "score": ld["score"],
                "first_seen_at": ld["first_seen_at"],
                "terms": ([("identifier", i) for i in ld["pivots"]["identifiers"]]
                          + [("entity", e) for e in ld["pivots"]["entities"]])})
    display, leads = {}, []
    for tid, lds in sorted(by_topic.items()):
        res = curate_topic(lds, names.get(tid) or tid, issued)
        display.update(res["display"])
        leads += [{"topic_id": tid, **r} for r in res["leads"]]
    leads.sort(key=lambda r: (-r["weight"], r["term"]))
    for i, r in enumerate(leads, 1):
        r["rank"] = i
    return {**data, "display_map": display, "curated_leads": leads}

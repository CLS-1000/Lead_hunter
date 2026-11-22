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

"""Export scored leads as a STIX 2.1 bundle that threat-signal-console can ingest.

Each lead becomes one `report` object. CVE identifiers go into
`external_references` (TSC reads them as indicators and groups the report with
the CVE's signal); the lead's URL is the first reference so TSC shows it as the
evidence link. IDs are UUIDv5 from the lead_id, so re-exporting the same lead
gives the same STIX id and TSC records a revision, not a duplicate.

Loop guard: leads whose evidence came from the `threat_signal` adapter are never
exported. Sending TSC's own observations back to it would count one source twice
in its corroboration gate.

Add the file to TSC's sources.toml as open-source reporting (tier 3). lead_hunter
aggregates OSINT; its own verification lives in the description, not in the tier.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pipeline.models import TIER_1, TIER_2
from pipeline.store import Store

NAMESPACE = uuid.UUID("6f1d3c55-7a52-4b0e-9a65-3c1e5f0b7a11")  # fixed: lead_hunter's STIX id namespace
LOOP_ADAPTERS = {"threat_signal"}
EXPORT_LABEL = "lead_hunter"  # ThreatSignalAdapter skips TSC observations carrying it


def _stix_time(value: str | None) -> str:
    dt = datetime.fromisoformat(value) if value else datetime.now(UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def lead_to_report(row: Any) -> dict[str, Any]:
    ex = json.loads(row["extracted"])
    reasons = json.loads(row["tier_reasons"] or "[]")
    refs: list[dict[str, Any]] = [{"source_name": row["domain"] or "lead_hunter", "url": row["normalized_url"],
                                   "external_id": row["lead_id"]}]
    refs += [{"source_name": "cve", "external_id": v} for k, v in ex.get("identifiers", []) if k == "cve"]
    published = _stix_time(row["published_at"] or row["first_seen_at"])
    desc = (
        f"{row['snippet']}\n\n"
        f"lead_hunter {row['tier']} · score {row['score']:.1f} · {'; '.join(reasons)} · "
        f"seen {row['hit_count']}x since {row['first_seen_at']} · {row['normalized_url']}"
    )
    return {
        "type": "report",
        "spec_version": "2.1",
        "id": f"report--{uuid.uuid5(NAMESPACE, row['lead_id'])}",
        "created": _stix_time(row["first_seen_at"]),
        "modified": _stix_time(row["scored_at"] or row["last_seen_at"]),
        "name": row["title"] or row["normalized_url"],
        "description": desc,
        "published": published,
        "report_types": ["threat-report"],
        "object_refs": [],
        "labels": [EXPORT_LABEL, row["tier"], f"topic:{row['topic_id']}"],
        "external_references": refs,
    }


def export_bundle(store: Store, path: str | Path, *, tiers: tuple[str, ...] = (TIER_1, TIER_2),
                  require_identifier: bool = True) -> dict[str, int]:
    objects, skipped_loop, skipped_noid = [], 0, 0
    for row in store.iter_leads():
        if row["tier"] not in tiers:
            continue
        if store.evidence_adapters(row["lead_id"]) & LOOP_ADAPTERS:
            skipped_loop += 1
            continue
        if require_identifier and not any(k == "cve" for k, _ in json.loads(row["extracted"]).get("identifiers", [])):
            skipped_noid += 1  # TSC groups by CVE; a report with none becomes its own lone signal
            continue
        objects.append(lead_to_report(row))
    objects.sort(key=lambda o: o["id"])
    bundle = {"type": "bundle", "id": f"bundle--{uuid.uuid5(NAMESPACE, 'export:' + ','.join(o['id'] for o in objects))}",
              "objects": objects}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(bundle, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"exported": len(objects), "skipped_loop": skipped_loop, "skipped_no_cve": skipped_noid}

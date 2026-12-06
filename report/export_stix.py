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

Valid STIX 2.1: a `report` needs at least one `object_refs` entry, so the bundle carries
one fixed `identity` for lead_hunter, which every report names as its author
(`created_by_ref`) and references. TSC skips identity objects (they aren't signals).

Local files never leave the machine as paths: a lead whose URL isn't http(s) is exported
with its lead_id only, no `file://` URL, in the references or the description.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pipeline.models import TIER_1, TIER_2
from pipeline.store import Store

NAMESPACE = uuid.UUID("6f1d3c55-7a52-4b0e-9a65-3c1e5f0b7a11")  # fixed: lead_hunter's STIX id namespace
LOOP_ADAPTERS = {"threat_signal"}
EXPORT_LABEL = "lead_hunter"  # ThreatSignalAdapter skips TSC observations carrying it
IDENTITY_ID = f"identity--{uuid.uuid5(NAMESPACE, 'lead_hunter')}"
IDENTITY_TIME = "2026-11-21T00:00:00Z"  # fixed, so the identity object is the same in every export
IDENTITY = {
    "type": "identity",
    "spec_version": "2.1",
    "id": IDENTITY_ID,
    "created": IDENTITY_TIME,
    "modified": IDENTITY_TIME,
    "name": "lead_hunter",
    "identity_class": "system",
}


def _web_url(url: str | None) -> str | None:
    """The URL if it's a web address, else None (file:// paths stay on this machine)."""
    return url if url and url.startswith(("http://", "https://")) else None


def _stix_time(value: str | None) -> str:
    dt = datetime.fromisoformat(value) if value else datetime.now(UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def lead_to_report(row: Any) -> dict[str, Any]:
    ex = json.loads(row["extracted"])
    reasons = json.loads(row["tier_reasons"] or "[]")
    url = _web_url(row["normalized_url"])
    first = {"source_name": row["domain"] or "lead_hunter", "external_id": row["lead_id"]}
    if url:
        first["url"] = url
    else:
        first["source_name"] = "lead_hunter"
    refs: list[dict[str, Any]] = [first]
    refs += [{"source_name": "cve", "external_id": v} for k, v in ex.get("identifiers", []) if k == "cve"]
    published = _stix_time(row["published_at"] or row["first_seen_at"])
    desc = (
        f"{row['snippet']}\n\n"
        f"lead_hunter {row['tier']} · score {row['score']:.1f} · {'; '.join(reasons)} · "
        f"seen {row['hit_count']}x since {row['first_seen_at']} · {url or 'local document'}"
    )
    created = _stix_time(row["first_seen_at"])
    modified = max(created, _stix_time(row["scored_at"] or row["last_seen_at"]))  # STIX: modified >= created
    return {
        "type": "report",
        "spec_version": "2.1",
        "id": f"report--{uuid.uuid5(NAMESPACE, row['lead_id'])}",
        "created_by_ref": IDENTITY_ID,
        "created": created,
        "modified": modified,
        "name": row["title"] or url or row["lead_id"],  # never a file:// path
        "description": desc,
        "published": published,
        "report_types": ["threat-report"],
        "object_refs": [IDENTITY_ID],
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
    # bundle id from the reports only, so it's the same as before the identity was added
    bundle = {"type": "bundle", "id": f"bundle--{uuid.uuid5(NAMESPACE, 'export:' + ','.join(o['id'] for o in objects))}",
              "objects": ([IDENTITY] if objects else []) + objects}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # own temp file per export, in the destination folder, then an atomic rename: the console
    # never reads a half-written bundle, and two exports to one path can't share a temp file
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(bundle, indent=2, ensure_ascii=False))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return {"exported": len(objects), "skipped_loop": skipped_loop, "skipped_no_cve": skipped_noid}

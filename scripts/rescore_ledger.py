"""Re-extract and rescore an existing run's raw hits with the current code. No searching.

    uv run python scripts/rescore_ledger.py --ledger data/ledger.jsonl --out /tmp/rescore

Replays the source ledger into a fresh store in --out, in the original event order:
  * raw_hit       -> re-extracted with the current extract code, observed again
                     (novelty is recomputed at first sight in the same order)
  * run / investigation / pivot / pick events -> copied as-is (the trail isn't re-decided)
  * lead_observed / lead_scored -> dropped: those are the old code's judgments
Then every lead is rescored with the current scoring code at the source run's own
"now", and the tier of every lead is compared with the source index (opened read-only).

The source ledger and index are never written to.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pipeline.config import load_config, topic_by_id  # noqa: E402
from pipeline.extract import extract_lead  # noqa: E402
from pipeline.models import RawRecord  # noqa: E402
from pipeline.runner import Runner  # noqa: E402
from pipeline.store import Store  # noqa: E402

COPY = {"run_started", "investigation_started", "pivot_issued", "investigation_pick", "run_finished"}


class NoSearch:
    """Rescoring never searches; any attempt is a bug."""
    name = "none"

    def search(self, query):
        raise RuntimeError(f"rescore_ledger tried to search: {query.text!r}")


def rescore(ledger: Path, out: Path, config: Path) -> dict:
    cfg = load_config(config)
    events = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    topics = [e["payload"]["topic_def"] for e in events if e["event_type"] == "investigation_started"]
    ids = {t["id"] for t in topics}
    cfg["watchlist"] = [t for t in cfg.get("watchlist", []) if t["id"] not in ids] + list({t["id"]: t for t in topics}.values())
    starts = [e["payload"]["started_at"] for e in events if e["event_type"] == "run_started"]
    now = datetime.fromisoformat(starts[-1])

    out.mkdir(parents=True, exist_ok=True)
    for f in ("ledger.jsonl", "index.sqlite", "index.sqlite-wal", "index.sqlite-shm"):
        (out / f).unlink(missing_ok=True)
    store = Store(out / "ledger.jsonl", out / "index.sqlite")
    with store:
        for e in events:
            t = e["event_type"]
            if t in COPY:
                store.append(t, e["payload"], e["run_id"])
            elif t == "raw_hit":
                rec = RawRecord(**e["payload"]["record"])
                store.observe(rec, extract_lead(rec, topic_by_id(cfg, rec.topic_id), cfg), e["run_id"])
        runner = Runner(cfg, store, NoSearch(), now=now)  # type: ignore[arg-type]
        lead_ids = [r[0] for r in store.db.execute("SELECT lead_id FROM leads ORDER BY rowid")]
        for lid in lead_ids:
            runner.rescore(lid)
        new = {r["lead_id"]: dict(r) for r in store.db.execute(
            "SELECT lead_id, domain, title, score, tier, tier_reasons, hop FROM leads")}

    src_db = ledger.parent / "index.sqlite"
    con = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    old = {r["lead_id"]: dict(r) for r in con.execute("SELECT lead_id, score, tier, tier_reasons FROM leads")}
    con.close()

    changes = []
    for lid, n in sorted(new.items(), key=lambda kv: (kv[1]["hop"], kv[1]["domain"], kv[0])):
        o = old.get(lid)
        if o is None or o["tier"] != n["tier"]:
            changes.append({"lead_id": lid, "hop": n["hop"], "domain": n["domain"], "title": n["title"],
                            "old_tier": o and o["tier"], "old_score": o and o["score"],
                            "new_tier": n["tier"], "new_score": n["score"],
                            "old_reason": o and json.loads(o["tier_reasons"] or "[]"),
                            "new_reason": json.loads(n["tier_reasons"] or "[]")})
    summary = {"leads_source": len(old), "leads_rescored": len(new),
               "missing_in_rescore": sorted(set(old) - set(new)), "tier_changes": changes}
    (out / "tier_changes.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return summary


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--ledger", required=True, type=Path, help="source run's ledger.jsonl (index.sqlite beside it)")
    p.add_argument("--out", required=True, type=Path, help="scratch folder for the rescored ledger + index")
    p.add_argument("--config", default=ROOT / "config" / "queries.yaml", type=Path)
    a = p.parse_args()
    if a.out.resolve() == a.ledger.parent.resolve():
        p.error("--out must not be the source run's folder")
    s = rescore(a.ledger, a.out, a.config)
    print(f"leads: source {s['leads_source']}, rescored {s['leads_rescored']}, "
          f"missing {len(s['missing_in_rescore'])}, tier changes {len(s['tier_changes'])}")
    for c in s["tier_changes"]:
        print(f"  hop{c['hop']} {c['domain']:<32} {c['old_tier']}({c['old_score']}) -> {c['new_tier']}({c['new_score']})"
              f"  {c['title'][:50]!r}  [{'; '.join(c['new_reason'])[:70]}]")
    print(f"written: {a.out / 'tier_changes.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

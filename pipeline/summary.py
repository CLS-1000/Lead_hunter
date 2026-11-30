"""The numbers a brief states, each one a query against the index.

The brief prints these; it never counts for itself (design rule: the pipeline decides content,
the brief only explains it). scripts/verify_brief.py checks a rendered brief against its own,
independently written queries.
"""

from __future__ import annotations

import re
from typing import Any

from pipeline.models import TIER_1, TIER_2, TIER_3

USABLE = (TIER_1, TIER_2)


def _one(store, sql: str, args: tuple = ()) -> int:
    return store.db.execute(sql, args).fetchone()[0] or 0


def brief_summary(store, topic_id: str | None = None) -> dict[str, Any]:
    where, args = ("WHERE topic_id=?", (topic_id,)) if topic_id else ("", ())
    tiers = {t: _one(store, f"SELECT COUNT(*) FROM leads {where} {'AND' if where else 'WHERE'} tier=?", (*args, t))
             for t in (TIER_1, TIER_2, TIER_3)}
    out: dict[str, Any] = {
        "leads": _one(store, f"SELECT COUNT(*) FROM leads {where}", args),
        "raw_hits": _one(store, f"SELECT COALESCE(SUM(hit_count),0) FROM leads {where}", args),
        "raw_records": (_one(store, "SELECT COUNT(DISTINCT e.raw_hash) FROM lead_evidence e JOIN leads l "
                                    "USING(lead_id) WHERE l.topic_id=?", (topic_id,))
                        if topic_id else _one(store, "SELECT COUNT(*) FROM raw_records")),
        "tiers": tiers,
        "unscored": _one(store, f"SELECT COUNT(*) FROM leads {where} {'AND' if where else 'WHERE'} tier IS NULL", args),
        "primary": _one(store, f"SELECT COUNT(*) FROM leads {where} {'AND' if where else 'WHERE'} tier=? "
                               "AND verified_by='primary_source'", (*args, TIER_1)),
        "topics_live": [r[0] for r in store.db.execute(
            f"SELECT DISTINCT topic_id FROM leads {where} {'AND' if where else 'WHERE'} tier IN (?,?) ORDER BY 1",
            (*args, *USABLE))],
        "rescore": None,
        "investigation": None,
    }
    out["corroborated"] = tiers[TIER_1] - out["primary"]
    rs = store.db.execute("SELECT code_commit, rescored_at FROM rescores ORDER BY rowid DESC LIMIT 1").fetchone()
    if rs:
        out["rescore"] = {"code_commit": rs[0], "date": (rs[1] or "")[:10]}
    inv = store.db.execute("SELECT * FROM investigations WHERE inv_id=?", (topic_id,)).fetchone() if topic_id else None
    if inv:
        out["investigation"] = investigation_counts(store, topic_id, inv)
    return out


def investigation_counts(store, inv_id: str, inv) -> dict[str, Any]:
    rounds: dict[str, dict[str, int]] = {}
    for run_id, reason in store.db.execute(
            "SELECT run_id, reason FROM picks WHERE inv_id=? AND round='leads' ORDER BY picked_at, rank", (inv_id,)):
        m = re.search(r"of (\d+) usable leads", reason or "")   # the number the pick reason states
        r = rounds.setdefault(run_id, {"picked": 0, "usable": 0})
        r["picked"] += 1
        r["usable"] = max(r["usable"], int(m.group(1)) if m else 0)
    pairs = _one(store, """SELECT COUNT(*) FROM pivots p JOIN leads l
                           ON EXISTS (SELECT 1 FROM json_each(l.query_ids) WHERE value = p.query_id)
                           WHERE p.topic_id=? AND (p.term_type LIKE 'clue_%' OR p.term_type LIKE 'path_%')
                             AND l.tier IN (?,?)""", (inv_id, *USABLE))
    findings = _one(store, """SELECT COUNT(DISTINCT l.lead_id) FROM pivots p JOIN leads l
                              ON EXISTS (SELECT 1 FROM json_each(l.query_ids) WHERE value = p.query_id)
                              WHERE p.topic_id=? AND (p.term_type LIKE 'clue_%' OR p.term_type LIKE 'path_%')
                                AND l.tier IN (?,?) AND l.hop >= 1""", (inv_id, *USABLE))
    return {
        "topic": inv["topic"], "runs": inv["runs"], "lead_rounds": list(rounds.values()),
        "clues": _one(store, "SELECT COUNT(*) FROM pivots WHERE topic_id=? AND term_type LIKE 'clue_%'", (inv_id,)),
        "picked_clues": _one(store, "SELECT COUNT(*) FROM picks WHERE inv_id=? AND round='clues'", (inv_id,)),
        "paths": _one(store, "SELECT COUNT(*) FROM pivots WHERE topic_id=? AND term_type LIKE 'path_%'", (inv_id,)),
        # a finding: a usable lead first found by a clue or path search (hop >= 1);
        # a crossing: any other time such a search lands on a usable lead
        "findings": findings, "crossings": pairs - findings,
    }

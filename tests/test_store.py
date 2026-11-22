import json
import sqlite3

import pytest

from pipeline.runner import Runner
from pipeline.store import Store
from tests.conftest import NOW
from tests.helpers import ingest, make_record


def ledger_lines(cfg):
    with open(cfg["storage"]["jsonl_path"], encoding="utf-8") as fh:
        return [json.loads(x) for x in fh if x.strip()]


def test_wal_mode_enabled(store):
    assert store.db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_every_observation_is_appended_to_ledger(store, cfg):
    rec = make_record("https://cisa.gov/a")
    ingest(store, cfg, rec)
    ingest(store, cfg, rec)  # duplicate hit: index dedups, ledger still records it
    types = [e["event_type"] for e in ledger_lines(cfg)]
    assert types == ["raw_hit", "lead_observed", "raw_hit", "lead_observed"]
    assert store.counts()["leads"] == 1


def test_ledger_written_before_index(store, cfg, monkeypatch):
    """If the SQLite apply fails, the event must already be durable in JSONL."""
    def boom(event):
        raise sqlite3.OperationalError("disk I/O error (simulated)")
    monkeypatch.setattr(store, "_apply", boom)
    with pytest.raises(sqlite3.OperationalError):
        ingest(store, cfg, make_record("https://cisa.gov/a"))
    assert [e["event_type"] for e in ledger_lines(cfg)] == ["raw_hit"]


def test_rebuild_index_from_ledger_matches_live_index(cfg, store, client):
    Runner(cfg, store, client, now=NOW).run("watchlist")
    Runner(cfg, store, client, now=NOW).run("pivot", top_pivots=3)
    snapshot = lambda: [  # noqa: E731
        (r["lead_id"], r["hit_count"], r["score"], r["tier"], r["first_seen_at"], r["parent_lead_id"])
        for r in store.db.execute("SELECT * FROM leads ORDER BY lead_id")
    ]
    before = snapshot()
    n = store.rebuild_index()
    assert n == len(ledger_lines(cfg))
    assert snapshot() == before

    # and a completely fresh index file rebuilt from the same ledger agrees too
    fresh = Store(cfg["storage"]["jsonl_path"], str(cfg["storage"]["sqlite_path"]) + ".fresh")
    fresh.rebuild_index()
    assert [tuple(r) for r in fresh.db.execute(
        "SELECT lead_id, hit_count, score, tier, first_seen_at, parent_lead_id FROM leads ORDER BY lead_id")] == before
    fresh.close()


def test_corrupt_ledger_line_is_reported_not_skipped(store, cfg):
    ingest(store, cfg, make_record("https://cisa.gov/a"))
    with open(cfg["storage"]["jsonl_path"], "a", encoding="utf-8") as fh:
        fh.write('{"event_type": "raw_hit", "payl')  # torn write
    with pytest.raises(ValueError, match="corrupt ledger line"):
        store.rebuild_index()


def test_dry_run_writes_nothing(cfg, store, client):
    Runner(cfg, store, client, now=NOW).run("watchlist")
    lines_before = len(ledger_lines(cfg))
    leads_before = store.counts()["leads"]
    store.close()

    dry = Store(cfg["storage"]["jsonl_path"], cfg["storage"]["sqlite_path"], dry_run=True)
    assert dry.counts()["leads"] == leads_before  # sees real state
    stats = Runner(cfg, dry, client, now=NOW).run("pivot", top_pivots=3)
    assert stats.new_leads > 0 and dry.counts()["leads"] > leads_before
    dry.close()

    assert len(ledger_lines(cfg)) == lines_before
    real = Store(cfg["storage"]["jsonl_path"], cfg["storage"]["sqlite_path"])
    assert real.counts()["leads"] == leads_before
    real.close()


def test_pivot_mode_tags_parent_and_skips_repeats(cfg, store, client):
    Runner(cfg, store, client, now=NOW).run("watchlist")
    stats = Runner(cfg, store, client, now=NOW).run("pivot", top_pivots=4)
    assert stats.pivots, "expected pivot terms from tier 1/2 leads"
    terms = {p["term"] for p in stats.pivots}
    assert "CVE-2099-10002" in terms
    assert not terms & {"CVE-2099-10001", "HB 9999", "Acme Gateway"}  # already on the watchlist

    children = list(store.db.execute("SELECT * FROM leads WHERE parent_lead_id IS NOT NULL"))
    assert children and all(c["hop"] == 1 for c in children)
    parent_ids = {c["parent_lead_id"] for c in children}
    for pid in parent_ids:
        parent = store.get_lead(pid)
        assert parent["tier"] in ("tier_1_verified", "tier_2_unverified")

    again = Runner(cfg, store, client, now=NOW).run("pivot", top_pivots=4)
    assert not terms & {p["term"] for p in again.pivots}  # issued pivots aren't re-issued


def test_max_hops_limits_pivot_depth(cfg, store, client):
    cfg["pivot"]["max_hops"] = 1
    Runner(cfg, store, client, now=NOW).run("watchlist")
    for _ in range(3):
        Runner(cfg, store, client, now=NOW).run("pivot", top_pivots=10)
    assert store.db.execute("SELECT MAX(hop) FROM leads").fetchone()[0] == 1

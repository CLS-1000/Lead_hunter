"""Phase 2: hash chain, write lock, torn-ledger refusal, atomic rebuild, run_failed, schema
version, --rescore, --verify-ledger (read-only), live fetch time, feed size cap, ~ paths."""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from collectors.search_client import SearchClient
from collectors.source_adapters import FeedTooLarge, RssAdapter
from pipeline.investigate import Investigation
from pipeline.ledger_check import verify_ledger
from pipeline.models import Query
from pipeline.runner import Runner
from pipeline.store import GENESIS_HASH, SCHEMA_VERSION, LedgerLocked, LedgerTorn, Store
from tests.conftest import NOW


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def paths(cfg):
    return cfg["storage"]["jsonl_path"], cfg["storage"]["sqlite_path"]


def raw_lines(cfg) -> list[bytes]:
    return open(paths(cfg)[0], "rb").read().splitlines()


def run_and_close(cfg, store, client, mode="watchlist"):
    Runner(cfg, store, client, now=NOW).run(mode)
    store.close()


# ------------------------------------------------------------------ hash chain

def test_chain_starts_at_genesis_and_links_every_line(cfg, store, client):
    run_and_close(cfg, store, client)
    lines = raw_lines(cfg)
    events = [json.loads(x) for x in lines]
    assert events[0]["prev_hash"] == GENESIS_HASH
    for prev, ev in zip(lines, events[1:]):
        assert ev["prev_hash"] == sha(prev)
    assert verify_ledger(*paths(cfg))["status"] == "OK"


def test_first_chained_event_anchors_to_older_unchained_lines(cfg, store, client):
    run_and_close(cfg, store, client)
    jsonl, _ = paths(cfg)
    legacy = b"".join(  # the same ledger as an older version wrote it: no prev_hash
        json.dumps({k: v for k, v in json.loads(x).items() if k != "prev_hash"}, sort_keys=True,
                   ensure_ascii=False).encode() + b"\n" for x in raw_lines(cfg))
    open(jsonl, "wb").write(legacy)
    with Store(*paths(cfg)) as s:
        s.rebuild_index()
        Runner(cfg, s, client, now=NOW).run("report-only")
    lines = raw_lines(cfg)
    first_new = json.loads(lines[legacy.count(b"\n")])
    assert first_new["prev_hash"] == sha(legacy)  # anchored to every older byte
    rep = verify_ledger(*paths(cfg))
    assert rep["status"] == "OK" and rep["legacy"] and rep["chained"]


@pytest.mark.parametrize("damage", ["edit", "delete", "insert_unchained"])
def test_tampering_is_detected(cfg, store, client, damage):
    run_and_close(cfg, store, client)
    jsonl, _ = paths(cfg)
    lines = raw_lines(cfg)
    if damage == "edit":
        lines[3] = lines[3].replace(b'"run_id"', b'"run_id" ', 1)
    elif damage == "delete":
        del lines[3]
    else:
        lines.append(json.dumps({"event_id": "x:1", "event_type": "run_finished", "run_id": "x",
                                 "ts": "t", "payload": {}}).encode())
    open(jsonl, "wb").write(b"\n".join(lines) + b"\n")
    rep = verify_ledger(*paths(cfg))
    assert rep["status"] == "FAIL"
    assert any("chain broken" in m or "unchained event after" in m for _, m in rep["problems"])


def test_torn_ledger_is_refused_for_writing_and_fails_verify(cfg, store, client):
    run_and_close(cfg, store, client)
    jsonl, _ = paths(cfg)
    with open(jsonl, "a", encoding="utf-8") as fh:
        fh.write('{"event_type": "raw_hit", "payl')
    with Store(*paths(cfg)) as s:
        with pytest.raises(LedgerTorn):
            Runner(cfg, s, client, now=NOW).run("report-only")
    rep = verify_ledger(*paths(cfg))
    assert rep["status"] == "FAIL" and any("torn" in m for _, m in rep["problems"])


# ----------------------------------------------------------------------- lock

def test_second_writer_on_one_ledger_fails_fast(cfg, store, client):
    Runner(cfg, store, client, now=NOW)  # takes the lock before reserving its run ID
    other = Store(*paths(cfg))
    with pytest.raises(LedgerLocked):
        Runner(cfg, other, client, now=NOW)
    other.close()
    store.close()
    again = Store(*paths(cfg))
    Runner(cfg, again, client, now=NOW).run("watchlist")  # free once the first writer closes
    again.close()


def test_reading_and_rebuilding_another_index_needs_no_lock(cfg, store, client):
    Runner(cfg, store, client, now=NOW).run("watchlist")
    reader = Store(paths(cfg)[0], str(paths(cfg)[1]) + ".copy")
    assert reader.rebuild_index() > 0  # reads the ledger while the writer still holds the lock
    reader.close()


# -------------------------------------------------------------------- rebuild

def test_failed_rebuild_leaves_the_old_index_untouched(cfg, store, client):
    Runner(cfg, store, client, now=NOW).run("watchlist")
    before = store.counts()
    with open(paths(cfg)[0], "a", encoding="utf-8") as fh:
        fh.write("not json\n")
    with pytest.raises(ValueError, match="corrupt ledger line"):
        store.rebuild_index()
    assert store.counts() == before  # still the old index, still usable
    assert not list(store.sqlite_path.parent.glob("*.rebuild-*"))


def test_rebuild_swaps_in_a_complete_index(cfg, store, client):
    Runner(cfg, store, client, now=NOW).run("watchlist")
    before = store.counts()
    store.db.execute("DELETE FROM leads")
    store.db.commit()
    store.rebuild_index()
    assert store.counts() == before and store.schema_is_current()


# ----------------------------------------------------------------- run_failed

class Exploding:
    name = "fixture"

    def search(self, query):
        raise RuntimeError("backend exploded")


def test_a_crashing_run_leaves_run_failed(cfg, store):
    client = SearchClient(Exploding(), rate_limit_per_sec=0, sleep=lambda s: None)
    r = Runner(cfg, store, client, now=NOW)
    with pytest.raises(RuntimeError, match="backend exploded"):
        r.run("watchlist")
    ev = list(store.iter_ledger())[-1]
    assert ev["event_type"] == "run_failed" and ev["run_id"] == r.run_id
    assert "backend exploded" in ev["payload"]["error"]
    stats = json.loads(store.db.execute("SELECT stats FROM runs WHERE run_id=?", (r.run_id,)).fetchone()[0])
    assert "backend exploded" in stats["failed"]


def test_a_crashing_investigation_leaves_run_failed(cfg, store):
    client = SearchClient(Exploding(), rate_limit_per_sec=0, sleep=lambda s: None)
    inv = Investigation(cfg, store, client, "Acme Gateway", now=NOW)
    with pytest.raises(RuntimeError):
        inv.run()
    assert list(store.iter_ledger())[-1]["event_type"] == "run_failed"


# --------------------------------------------------------------- schema version

def test_index_carries_its_schema_version(cfg, store):
    assert store.schema_is_current()
    store.db.execute("UPDATE meta SET value='0' WHERE key='schema_version'")
    store.db.commit()
    store.close()
    old = Store(*paths(cfg))
    assert not old.schema_is_current()
    old.rebuild_index()
    assert old.schema_is_current() and old.schema_version_on_file == SCHEMA_VERSION
    old.close()


# -------------------------------------------------------------------- rescore

def test_rescore_at_the_same_now_changes_nothing(cfg, store, client):
    Runner(cfg, store, client, now=NOW).run("watchlist")
    Investigation(cfg, store, client, "Acme Gateway", now=NOW).run()
    tiers = dict(store.db.execute("SELECT lead_id, tier FROM leads"))
    stats = Runner(cfg, store, client, now=NOW).run("report-only", rescore_all=True)
    assert stats.rescored == 0
    assert dict(store.db.execute("SELECT lead_id, tier FROM leads")) == tiers


def test_rescore_later_judges_investigation_leads_by_their_own_topic(cfg, store, client):
    inv = Investigation(cfg, store, client, "Acme Gateway", now=NOW)
    inv.run()
    usable = {r[0] for r in store.db.execute(
        "SELECT lead_id FROM leads WHERE topic_id=? AND tier!='tier_3_discarded'", (inv.inv_id,))}
    assert usable
    later = NOW.replace(day=NOW.day + 1)
    Runner(cfg, store, client, now=later).run("report-only", rescore_all=True)  # cfg has no such topic
    off = [r[0] for r in store.db.execute(
        "SELECT lead_id FROM leads WHERE tier_reasons LIKE '%off_target%'") if r[0] in usable]
    assert not off  # not thrown out as off-target for want of their topic


# ------------------------------------------------------------------- verify

def test_verify_is_read_only(cfg, store, client):
    run_and_close(cfg, store, client)
    jsonl, sqlite_path = paths(cfg)
    before = (open(jsonl, "rb").read(), open(sqlite_path, "rb").read())
    assert verify_ledger(jsonl, sqlite_path)["status"] == "OK"
    assert (open(jsonl, "rb").read(), open(sqlite_path, "rb").read()) == before


def test_verify_catches_an_index_that_drifted(cfg, store, client):
    run_and_close(cfg, store, client)
    con = sqlite3.connect(paths(cfg)[1])
    con.execute("UPDATE leads SET score = score + 1 WHERE rowid = 1")
    con.commit()
    con.close()
    rep = verify_ledger(*paths(cfg))
    assert rep["status"] == "FAIL" and any("--rebuild-index" in m for _, m in rep["problems"])


# ------------------------------------------------------------ smaller items

def test_live_hits_record_when_they_were_really_fetched(client):
    q = Query(query_id="acme_vuln:entity:x", topic_id="acme_vuln", angle="entity", text='"Acme Gateway"')
    results = client.search(q)
    assert results and all(r.retrieval["source"] == "live" and r.retrieval["fetched_at"] for r in results)


def test_feed_over_the_size_cap_is_refused(tmp_path):
    feed = tmp_path / "big.xml"
    feed.write_text("<rss><channel>" + "<item><title>x</title></item>" * 2000 + "</channel></rss>")
    q = Query(query_id="f", topic_id="t", angle="source_rss", text="")
    with pytest.raises(FeedTooLarge):
        RssAdapter(str(feed), max_bytes=1000).fetch(q, fetched_at="2026-11-21T00:00:00+00:00")
    assert RssAdapter(str(feed)).fetch(q, fetched_at="2026-11-21T00:00:00+00:00")  # default cap: fine


def test_tilde_expands_only_at_the_start(cfg, store, client, tmp_path, monkeypatch):
    """`~` means home only at the start: a folder like `notes~old` keeps its name."""
    home = tmp_path / "home"
    (home / "docs").mkdir(parents=True)
    (home / "docs" / "n.md").write_text("# Acme Gateway CVE-2099-10001 home note\n")
    other = tmp_path / "notes~old"
    other.mkdir()
    (other / "n.md").write_text("# Acme Gateway CVE-2099-10001 archived note\n")
    monkeypatch.setenv("HOME", str(home))
    cfg["sources"] = [
        {"adapter": "local_documents", "query_id": "home_docs", "topic_id": "acme_vuln", "path": "~/docs"},
        {"adapter": "local_documents", "query_id": "old_docs", "topic_id": "acme_vuln", "path": str(other)},
    ]
    stats = Runner(cfg, store, client, now=NOW).run("watchlist")
    titles = {r[0] for r in store.db.execute("SELECT title FROM leads WHERE domain='local-file'")}
    assert stats.query_errors == 0
    assert any("home note" in t for t in titles) and any("archived note" in t for t in titles)

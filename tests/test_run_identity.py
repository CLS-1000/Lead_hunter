"""Every run gets its own run ID, and every ledger event its own event ID, even when two runs
are pinned to the same --now (replay-only defaults --now to the recorded run time)."""

import collections

from pipeline.runner import Runner, unique_run_id
from tests.conftest import NOW


def test_same_now_twice_gives_two_run_ids(cfg, store, client):
    first = Runner(cfg, store, client, now=NOW)
    first.run("watchlist")
    second = Runner(cfg, store, client, now=NOW)
    second.run("watchlist")
    assert second.run_id == first.run_id + "-r2"
    runs = [r[0] for r in store.db.execute("SELECT run_id FROM runs ORDER BY started_at, run_id")]
    assert sorted(runs) == sorted([first.run_id, second.run_id])


def test_event_ids_stay_unique_across_pinned_runs(cfg, store, client):
    for _ in range(3):
        Runner(cfg, store, client, now=NOW).run("watchlist")
    ids = collections.Counter(e["event_id"] for e in store.iter_ledger())
    assert ids and max(ids.values()) == 1


def test_first_run_keeps_the_plain_id(cfg, store, client):
    r = Runner(cfg, store, client, now=NOW)
    assert r.run_id.startswith("run_20261121T120000Z_") and "-r" not in r.run_id


def test_suffix_fills_the_next_free_number(store):
    base = "run_20261121T120000Z_abcdef"
    assert unique_run_id(store, base) == base
    for rid in (base, base + "-r2", base + "-r3"):
        store.append("run_started", {"mode": "watchlist", "started_at": "x", "config_hash": "h"}, rid)
    assert unique_run_id(store, base) == base + "-r4"
    assert unique_run_id(store, "run_other") == "run_other"

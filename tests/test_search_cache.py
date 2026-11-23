"""--search-cache: record / replay-only, provenance on every raw hit."""

import json
from dataclasses import asdict

import pytest

from collectors.search_cache import SearchCache, SearchCacheMiss
from collectors.search_client import BACKENDS, FixtureBackend, SearchClient
from pipeline.canonical import canonical_json, sha256_hex
from pipeline.investigate import Investigation
from pipeline.models import Query
from pipeline.store import Store
from tests.conftest import NOW, ROOT
from tests.test_searxng import SEEN, searx  # noqa: F401  (fixture: local SearXNG stand-in)

Q = Query(query_id="t:entity:1", topic_id="t", angle="entity", text='"Acme Gateway"')


def searx_client(endpoint, cache=None):
    cfg = {"search": {"backend": "searxng", "searxng": {"endpoint": endpoint}, "timeout_s": 5}}
    return SearchClient(BACKENDS["searxng"](cfg["search"], cfg), rate_limit_per_sec=0, sleep=lambda s: None,
                        cache=cache)


def evidence(results):
    """Results without their retrieval tag, as the exact bytes the pipeline would see."""
    return json.dumps([{k: v for k, v in asdict(r).items() if k != "retrieval"} for r in results],
                      sort_keys=True).encode()


def fixture_client(cache=None):
    return SearchClient(FixtureBackend(ROOT / "config" / "fixtures" / "sample_results.json"),
                        rate_limit_per_sec=0, sleep=lambda s: None, cache=cache)


def test_cache_hit_returns_byte_identical_results_without_going_live(searx, tmp_path):  # noqa: F811
    cache = SearchCache(tmp_path / "cache")
    live = searx_client(searx, cache).search(Q)
    assert len(SEEN) == 1 and {r.retrieval["source"] for r in live} == {"live"}

    again = searx_client(searx, SearchCache(tmp_path / "cache")).search(Q)
    assert len(SEEN) == 1                       # served from disk, the server wasn't asked again
    assert {r.retrieval["source"] for r in again} == {"cache"}
    assert evidence(again) == evidence(live)    # byte-identical
    assert again[0].retrieval["cache_key"] == live[0].retrieval["cache_key"]
    assert again[0].retrieval["fetched_at"] == live[0].retrieval["fetched_at"]  # when it was really fetched


def test_cache_file_is_keyed_by_backend_query_and_params(searx, tmp_path):  # noqa: F811
    cache = SearchCache(tmp_path / "cache")
    searx_client(searx, cache).search(Q)
    files = list((tmp_path / "cache").glob("*.json"))
    assert len(files) == 1
    entry = json.loads(files[0].read_text())
    params = entry["request"]["params"]
    assert params == {"q": '"Acme Gateway"', "format": "json", "safesearch": 0}
    assert entry["key"] == files[0].stem == sha256_hex(
        canonical_json({"backend": "searxng", "query": Q.text, "params": params}))
    assert entry["query_text"] == Q.text and entry["fetched_at"] and entry["response"]["results"]
    assert "headers" not in entry["request"]    # headers can carry API keys; never stored

    # different request params (the delta angle adds time_range) -> a different entry
    searx_client(searx, cache).search(Query(query_id="t:delta:1", topic_id="t", angle="delta", text=Q.text))
    assert len(list((tmp_path / "cache").glob("*.json"))) == 2 and len(SEEN) == 2


def test_replay_only_missing_entry_fails_loudly(searx, tmp_path):  # noqa: F811
    (tmp_path / "cache").mkdir()
    client = searx_client(searx, SearchCache(tmp_path / "cache", mode="replay-only"))
    with pytest.raises(SearchCacheMiss, match="no cached response for t:entity:1"):
        client.search(Q)
    assert SEEN == []                           # never went live
    with pytest.raises(SearchCacheMiss, match="does not exist"):
        SearchCache(tmp_path / "nope", mode="replay-only")


def test_replay_only_miss_stops_the_run_instead_of_counting_as_empty(cfg, tmp_path):
    store = Store(tmp_path / "l.jsonl", tmp_path / "i.sqlite")
    (tmp_path / "cache").mkdir()
    client = fixture_client(SearchCache(tmp_path / "cache", mode="replay-only"))
    with store, pytest.raises(SearchCacheMiss):
        Investigation(cfg, store, client, "Acme Gateway", now=NOW).run()


def test_cli_replay_only_miss_exits_nonzero(cfg, tmp_path, capsys):
    import run
    conf = tmp_path / "config" / "q.yaml"
    conf.parent.mkdir()
    conf.write_text((ROOT / "config" / "queries.yaml").read_text().replace(
        "config/fixtures/sample_results.json", str(ROOT / "config/fixtures/sample_results.json")))
    (tmp_path / "cache").mkdir()
    rc = run.main(["--config", str(conf), "--mode", "investigate", "--topic", "Acme Gateway", "--no-report",
                   "--search-cache", str(tmp_path / "cache"), "--search-cache-mode", "replay-only",
                   "--now", "2026-11-21T12:00:00+00:00"])
    assert rc == 3 and "search cache miss" in capsys.readouterr().err


def test_fixture_backend_works_without_cache(cfg):
    client = SearchClient.from_config(cfg)
    assert client.cache is None
    results = client.search(Query(query_id="x", topic_id="acme_vuln", angle="entity", text='"Acme Gateway"'))
    assert results and {r.retrieval["source"] for r in results} == {"live"}


def raw_hit_sources(path):
    out = []
    for line in open(path):
        e = json.loads(line)
        if e["event_type"] == "raw_hit":
            out.append((e["payload"]["record"]["retrieval"]["source"], e["payload"]["record"]["raw_hash"]))
    return out


def test_ledger_records_cache_or_live_and_replay_matches_record(cfg, tmp_path):
    def investigate(name, mode):
        store = Store(tmp_path / f"{name}.jsonl", tmp_path / f"{name}.sqlite")
        with store:
            Investigation(cfg, store, fixture_client(SearchCache(tmp_path / "cache", mode=mode)), "Acme Gateway",
                          now=NOW).run()
            tiers = [(r["lead_id"], r["score"], r["tier"]) for r in store.db.execute(
                "SELECT lead_id, score, tier FROM leads ORDER BY lead_id")]
        return raw_hit_sources(tmp_path / f"{name}.jsonl"), tiers

    first, tiers_a = investigate("a", "record")
    second, tiers_b = investigate("b", "replay-only")
    assert first and {s for s, _ in first} == {"live"}
    assert {s for s, _ in second} == {"cache"}
    assert [h for _, h in first] == [h for _, h in second]   # same evidence, same order
    assert tiers_a == tiers_b                                # same evidence -> same judgment


# --- replay-only and --now: a replay must send byte-identical requests --------------------

T0 = "2026-11-21T12:00:00+00:00"


def cli_config(tmp_path, run_dir="rec"):
    """A config whose data/ and reports/ live under tmp_path/run_dir (its own run folder)."""
    conf = tmp_path / run_dir / "config" / "q.yaml"
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text((ROOT / "config" / "queries.yaml").read_text().replace(
        "config/fixtures/sample_results.json", str(ROOT / "config/fixtures/sample_results.json")))
    return conf


def investigate(conf, cache, *extra):
    import run
    return run.main(["--config", str(conf), "--mode", "investigate", "--topic", "Acme Gateway", "--no-report",
                     "--search-cache", str(cache), *extra])


def test_record_stores_the_run_time(tmp_path):
    cache = SearchCache(tmp_path / "c", run_now=T0)
    fixture_client(cache).search(Q)
    entry = json.loads(next((tmp_path / "c").glob("*.json")).read_text())
    assert entry["run_now"] == T0


def test_replay_only_defaults_now_to_the_recorded_run(tmp_path, capsys):
    assert investigate(cli_config(tmp_path, "rec"), tmp_path / "cache", "--now", T0) == 0
    capsys.readouterr()
    # Replay into a fresh run folder with no --now (wall clock is days later): the delta angle's
    # after: date must not move, or its cache key would miss (exit 3). Defaulting to the recorded
    # run time keeps every request identical, so the replay reproduces the recording.
    assert investigate(cli_config(tmp_path, "rep"), tmp_path / "cache", "--search-cache-mode", "replay-only") == 0
    assert f"--now defaults to the recorded run time {T0}" in capsys.readouterr().out

    def load(run_dir):
        return [json.loads(line) for line in (tmp_path / run_dir / "data" / "ledger.jsonl").read_text().splitlines()]
    rec, rep_ = load("rec"), load("rep")
    assert [e["payload"]["started_at"] for e in rep_ if e["event_type"] == "run_started"] == [T0]
    hits = lambda ev: [e["payload"]["record"] for e in ev if e["event_type"] == "raw_hit"]  # noqa: E731
    assert {r["retrieval"]["source"] for r in hits(rep_)} == {"cache"}
    assert [r["raw_hash"] for r in hits(rep_)] == [r["raw_hash"] for r in hits(rec)]


def test_replay_only_refuses_when_the_run_time_is_ambiguous(tmp_path, capsys):
    assert investigate(cli_config(tmp_path, "a"), tmp_path / "cache", "--now", T0) == 0
    # a second recording run on a later day adds entries (its delta query has a new date)
    assert investigate(cli_config(tmp_path, "b"), tmp_path / "cache", "--now", "2026-11-25T08:00:00+00:00") == 0
    capsys.readouterr()
    assert investigate(cli_config(tmp_path, "c"), tmp_path / "cache", "--search-cache-mode", "replay-only") == 2
    err = capsys.readouterr().err
    assert "pass --now" in err and T0 in err and "2026-11-25T08:00:00+00:00" in err


def test_replay_only_refuses_entries_without_a_recorded_run_time(tmp_path, capsys):
    assert investigate(cli_config(tmp_path, "a"), tmp_path / "cache", "--now", T0) == 0
    for f in (tmp_path / "cache").glob("*.json"):  # simulate entries recorded before run_now existed
        e = json.loads(f.read_text())
        e.pop("run_now")
        f.write_text(json.dumps(e))
    capsys.readouterr()
    assert investigate(cli_config(tmp_path, "b"), tmp_path / "cache", "--search-cache-mode", "replay-only") == 2
    assert "without a recorded run time" in capsys.readouterr().err

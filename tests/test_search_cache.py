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
                   "--search-cache", str(tmp_path / "cache"), "--search-cache-mode", "replay-only"])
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

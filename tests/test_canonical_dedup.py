import pytest

from pipeline.canonical import canonical_hash, normalize_identifier, normalize_url, raw_hash
from tests.helpers import ingest, make_record


@pytest.mark.parametrize("a,b", [
    ("http://www.Example.com/path/?utm_source=x&b=2&a=1#frag", "https://example.com/path?a=1&b=2"),
    ("https://example.com:443/x/", "https://example.com/x"),
    ("http://example.com:80//x//y/", "https://example.com/x/y"),
    ("https://example.com/?fbclid=abc&gclid=def", "https://example.com/"),
    ("https://EXAMPLE.com./a%7Eb", "https://example.com/a~b"),
])
def test_equivalent_urls_normalize_identically(a, b):
    assert normalize_url(a) == normalize_url(b)
    assert canonical_hash(a) == canonical_hash(b)


def test_meaningful_differences_are_kept():
    assert normalize_url("https://example.com/a?id=1") != normalize_url("https://example.com/a?id=2")
    assert normalize_url("https://example.com:8443/a") == "https://example.com:8443/a"
    assert normalize_url("https://sub.example.com/a") != normalize_url("https://example.com/a")


def test_identifier_normalization():
    assert normalize_identifier("hb9999") == normalize_identifier("HB 9999") == normalize_identifier("HB-9999") == "HB 9999"
    assert normalize_identifier("cve-2099-10001") == "CVE-2099-10001"
    assert normalize_identifier("ghsa-2P3Q-4r5v-6w7x") == "GHSA-2p3q-4r5v-6w7x"


def test_urlless_records_hash_by_title_and_identifiers():
    h1 = canonical_hash("", "Some  Title", ("HB 9999", "SB 1"))
    h2 = canonical_hash("", "some title", ("SB 1", "hb9999"))
    assert h1 == h2


def test_raw_hash_is_key_order_independent():
    assert raw_hash({"a": 1, "b": [1, 2]}) == raw_hash({"b": [1, 2], "a": 1})


def test_reingest_does_not_duplicate_and_tracks_hits(store, cfg):
    r1 = make_record("https://www.cisa.gov/alert/1?utm_campaign=x", fetched_at="2026-11-20T10:00:00+00:00", query_id="q1")
    r2 = make_record("http://cisa.gov/alert/1/", fetched_at="2026-11-21T09:00:00+00:00", query_id="q2")
    r3 = make_record("https://cisa.gov/alert/1", fetched_at="2026-11-19T08:00:00+00:00", query_id="q1")

    lead, new1 = ingest(store, cfg, r1)
    _, new2 = ingest(store, cfg, r2)
    _, new3 = ingest(store, cfg, r3)

    assert (new1, new2, new3) == (True, False, False)
    assert store.counts()["leads"] == 1
    row = store.get_lead(lead.lead_id)
    assert row["hit_count"] == 3
    assert row["first_seen_at"] == "2026-11-19T08:00:00+00:00"  # earliest, even if observed out of order
    assert row["last_seen_at"] == "2026-11-21T09:00:00+00:00"
    assert sorted(__import__("json").loads(row["query_ids"])) == ["q1", "q2"]


def test_identical_payload_shares_raw_hash_across_queries(store, cfg):
    a = make_record("https://cisa.gov/alert/1", query_id="q1")
    b = make_record("https://cisa.gov/alert/1", query_id="q2")
    assert a.raw_hash == b.raw_hash
    ingest(store, cfg, a)
    ingest(store, cfg, b)
    c = store.counts()
    assert c["raw_records"] == 1 and c["raw_hits"] == 2


def test_watchlist_rerun_is_idempotent(cfg, store, client):
    from tests.conftest import NOW
    from pipeline.runner import Runner

    first = Runner(cfg, store, client, now=NOW).run("watchlist")
    leads_after_first = store.counts()["leads"]
    second = Runner(cfg, store, client, now=NOW).run("watchlist")

    assert first.new_leads == leads_after_first > 0
    assert second.new_leads == 0
    assert second.repeat_leads == second.raw_hits
    assert store.counts()["leads"] == leads_after_first
    # same `now` -> nothing to rescore -> no extra lead_scored events
    assert second.rescored == 0

"""Brave Web Search backend, against a local stand-in with Brave's response shape."""

import pytest

from collectors.search_client import BACKENDS, PermanentSearchError, SearchClient
from collectors.source_adapters import SearchAdapter
from pipeline.models import Query
from tests.brave_standin import FAKE_KEY, BraveStandin, brave_result, start

Q = Query(query_id="t:entity:1", topic_id="t", angle="entity", text='"Acme Gateway"')


@pytest.fixture
def brave(monkeypatch):
    monkeypatch.setenv("BRAVE_SEARCH_KEY", FAKE_KEY)
    srv, endpoint = start()
    yield endpoint
    srv.shutdown()


def brave_cfg(endpoint, **search):
    return {"search": {"backend": "brave", "brave": {"endpoint": endpoint}, "timeout_s": 5,
                       "rate_limit_per_sec": 0, **search}}


def client_for(endpoint, **kw):
    cfg = brave_cfg(endpoint)
    return SearchClient(BACKENDS["brave"](cfg["search"], cfg), rate_limit_per_sec=0, sleep=lambda s: None, **kw)


# --- commit 1: preset, mapping, HTML stripping, key header ---------------------------------

def test_brave_sends_key_header_query_and_count(brave):
    client_for(brave).search(Q)
    req = BraveStandin.seen[-1]
    assert req["params"] == {"q": '"Acme Gateway"', "count": "20"}
    assert req["headers"]["x-subscription-token"] == FAKE_KEY
    assert req["headers"]["accept"] == "application/json"


def test_brave_maps_fields_and_strips_html_before_anything_else(brave):
    r = client_for(brave).search(Q)
    assert r[0].url == "https://www.cisa.gov/acme"
    assert r[0].title == "Acme Gateway advisory & patch"                      # tags gone, entities decoded
    assert r[0].snippet == "The Acme Gateway flaw CVE-2099-10001 is exploited."
    assert r[0].published_at == "2026-11-18T09:30:00"                         # page_age
    assert r[1].published_at is None and r[1].snippet == "Notes on Acme Gateway."  # missing date: never guessed
    assert r[0].raw["title"].startswith("<strong>")                           # raw payload kept as received
    assert r[0].raw["extra_snippets"] == ["synthetic extra snippet one", "two"]


def test_extra_snippets_stay_out_of_the_evidence_hash(brave):
    adapter = SearchAdapter(client_for(brave))
    a = adapter.fetch(Q, fetched_at="2026-11-21T12:00:00+00:00")
    BraveStandin.results = [brave_result(r["url"], r["title"], r["description"], page_age=r.get("page_age"),
                                         extra=["completely different extra text"])
                            for r in BraveStandin.results]
    b = adapter.fetch(Q, fetched_at="2026-11-21T12:00:00+00:00")
    assert [x.raw_hash for x in a] == [x.raw_hash for x in b]
    assert a[0].payload["source_fields"]["extra_snippets"] != b[0].payload["source_fields"]["extra_snippets"]


def test_missing_key_fails_before_any_request(brave, monkeypatch):
    monkeypatch.delenv("BRAVE_SEARCH_KEY")
    with pytest.raises(PermanentSearchError, match="BRAVE_SEARCH_KEY is not set"):
        client_for(brave).search(Q)
    assert BraveStandin.seen == []


# --- commit 2: the "last week" angle uses Brave's freshness filter ---------------------------

def test_delta_angle_uses_freshness_not_after(brave):
    client_for(brave).search(Query(query_id="t:delta:1", topic_id="t", angle="delta",
                                   text='"Acme Gateway" after:2026-11-14'))
    assert BraveStandin.seen[-1]["params"] == {"q": '"Acme Gateway"', "count": "20", "freshness": "pw"}


def test_other_angles_get_no_freshness(brave):
    client_for(brave).search(Q)
    assert "freshness" not in BraveStandin.seen[-1]["params"]

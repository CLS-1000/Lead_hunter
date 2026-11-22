import pytest

from collectors.search_client import (
    PermanentSearchError,
    RateLimiter,
    SearchClient,
    TransientSearchError,
    normalize_results,
)
from collectors.source_adapters import LocalDocumentsAdapter, RssAdapter
from pipeline.models import Query

Q = Query(query_id="t:entity:1", topic_id="t", angle="entity", text='"x"')


class FlakyBackend:
    name = "flaky"

    def __init__(self, failures, exc=TransientSearchError):
        self.failures, self.exc, self.calls = failures, exc, 0

    def search(self, query):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.exc("nope")
        return [{"url": "https://a.example/1", "title": " T  ", "snippet": "s"}]


def test_retries_with_exponential_backoff_then_succeeds():
    sleeps = []
    c = SearchClient(FlakyBackend(3), rate_limit_per_sec=0, max_retries=4, backoff_base_s=1, backoff_max_s=100,
                     sleep=sleeps.append)
    out = c.search(Q)
    assert out[0].title == "T" and c.stats["retries"] == 3
    # equal jitter: delay for attempt k is in [cap/2, cap], cap = base * 2**k
    for k, d in enumerate(sleeps):
        cap = 2 ** k
        assert cap / 2 <= d <= cap


def test_gives_up_after_max_retries():
    c = SearchClient(FlakyBackend(99), rate_limit_per_sec=0, max_retries=2, sleep=lambda s: None)
    with pytest.raises(TransientSearchError):
        c.search(Q)
    assert c.backend.calls == 3


def test_permanent_errors_are_not_retried():
    c = SearchClient(FlakyBackend(1, PermanentSearchError), rate_limit_per_sec=0, sleep=lambda s: None)
    with pytest.raises(PermanentSearchError):
        c.search(Q)
    assert c.backend.calls == 1


def test_rate_limiter_spacing():
    t = [0.0]
    slept = []
    rl = RateLimiter(2.0, clock=lambda: t[0], sleep=lambda s: (slept.append(s), t.__setitem__(0, t[0] + s)))
    for _ in range(3):
        rl.wait()
    assert slept == [0.5, 0.5]


def test_normalize_drops_urlless_hits_and_ranks():
    out = normalize_results([{"title": "no url"}, {"link": "https://b.example", "description": "d"}], 10)
    assert len(out) == 1 and out[0].url == "https://b.example" and out[0].snippet == "d" and out[0].rank == 2


def test_rss_adapter_provenance():
    feed = b"""<rss><channel><item><title>Acme Gateway alert</title><link>https://cisa.gov/a</link>
    <description>&lt;p&gt;CVE-2099-10001&lt;/p&gt;</description><pubDate>Wed, 19 Nov 2026 18:05:00 GMT</pubDate></item>
    </channel></rss>"""
    recs = RssAdapter("feed://test", fetch_bytes=lambda u: feed).fetch(Q, fetched_at="2026-11-21T00:00:00+00:00")
    assert len(recs) == 1
    r = recs[0]
    assert r.source_url == "https://cisa.gov/a" and r.query_id == Q.query_id and len(r.raw_hash) == 64
    assert r.payload["snippet"] == "CVE-2099-10001"


def test_local_documents_adapter(tmp_path):
    (tmp_path / "note.md").write_text("# Title here\nbody CVE-2099-10001", encoding="utf-8")
    (tmp_path / "skip.bin").write_bytes(b"\x00")
    recs = LocalDocumentsAdapter(tmp_path).fetch(Q, fetched_at="2026-11-21T00:00:00+00:00")
    assert len(recs) == 1 and recs[0].payload["title"] == "Title here"
    assert recs[0].source_url.startswith("file://")

"""raw_hash covers evidence only. One test per row of the today-vs-after-fix table."""

from collectors.search_client import SearchClient
from collectors.source_adapters import LocalDocumentsAdapter, RssAdapter, SearchAdapter
from pipeline.canonical import HASH_VERSION, evidence_hash
from pipeline.models import Query
from tests.helpers import ingest

AT = "2026-11-21T00:00:00+00:00"
Q1 = Query(query_id="t:entity:1", topic_id="acme_vuln", angle="entity", text='"Acme Gateway"')
Q2 = Query(query_id="t:filetype:2", topic_id="acme_vuln", angle="filetype", text='"Acme Gateway" filetype:pdf')
BASE = {"url": "https://www.securityweek.com/acme-flaw/", "title": "Acme Gateway flaw exploited",
        "snippet": "Researchers tie exploitation ...", "published_at": "2026-11-19T09:30:00Z"}


class OneResult:
    name = "fake"

    def __init__(self, result):
        self.result = result

    def search(self, query):
        return [self.result]


def search_hash(result, query=Q1):
    client = SearchClient(OneResult(result), rate_limit_per_sec=0, sleep=lambda s: None)
    return SearchAdapter(client).fetch(query, fetched_at=AT)[0]


# --- search hits ----------------------------------------------------------------

def test_search_different_snippet_same_hash():
    a = search_hash(BASE)
    b = search_hash(BASE | {"snippet": "Ember Lynx targets municipal networks via ..."}, query=Q2)
    assert a.raw_hash == b.raw_hash
    assert a.payload["snippet"] != b.payload["snippet"]  # both snippets still stored


def test_search_score_and_position_changes_same_hash():
    a = search_hash(BASE | {"_raw": BASE | {"score": 4.1, "positions": [1], "engines": ["bing"]}})
    b = search_hash(BASE | {"_raw": BASE | {"score": 0.7, "positions": [6, 9], "engines": ["duckduckgo", "bing"]}})
    assert a.raw_hash == b.raw_hash
    assert a.payload["source_fields"]["score"] == 4.1  # engine detail still stored


def test_search_tracking_tag_same_hash():
    a = search_hash(BASE)
    b = search_hash(BASE | {"url": "http://securityweek.com/acme-flaw?utm_source=x&utm_medium=rss"})
    assert a.raw_hash == b.raw_hash


def test_search_date_format_same_hash():
    a = search_hash(BASE)
    b = search_hash(BASE | {"published_at": "Wed, 19 Nov 2026 09:30:00 GMT"})
    assert a.raw_hash == b.raw_hash


def test_search_real_change_new_hash():
    assert search_hash(BASE).raw_hash != search_hash(BASE | {"title": "Acme Gateway flaw patched"}).raw_hash


# --- rss ------------------------------------------------------------------------

FEED = b"""<rss><channel><item><title>Acme alert</title><link>https://cisa.gov/a</link>
<guid>cisa-a</guid><description>{body}</description><pubDate>Wed, 19 Nov 2026 18:05:00 GMT</pubDate></item>
</channel></rss>"""


def rss(feed_url, body="CVE-2099-10001 exploited"):
    data = FEED.replace(b"{body}", body.encode())
    return RssAdapter(feed_url, fetch_bytes=lambda u: data).fetch(Q1, fetched_at=AT)[0]


def test_rss_content_edit_new_hash():
    assert rss("feed://a").raw_hash != rss("feed://a", body="CVE-2099-10001 exploited; patch out").raw_hash


def test_rss_same_item_two_feeds_same_hash():
    a, b = rss("https://cisa.gov/all.xml"), rss("https://cisa.gov/ics.xml")
    assert a.raw_hash == b.raw_hash and a.payload["feed_url"] != b.payload["feed_url"]


# --- local files ----------------------------------------------------------------

def docs(path):
    return LocalDocumentsAdapter(path).fetch(Q1, fetched_at=AT)


def test_local_edit_past_excerpt_new_hash(tmp_path):
    f = tmp_path / "note.md"
    head = "# Acme Gateway note\n" + "x" * 5000
    f.write_text(head + "\nend v1", encoding="utf-8")
    a = docs(tmp_path)[0]
    f.write_text(head + "\nend v2 (edited past char 4000)", encoding="utf-8")
    b = docs(tmp_path)[0]
    assert a.payload["snippet"] == b.payload["snippet"]  # the excerpt can't see the edit
    assert a.raw_hash != b.raw_hash                      # the fingerprint can


def test_local_move_same_hash_and_same_lead(tmp_path, store, cfg):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    body = "# Acme Gateway exposure\nCVE-2099-10001 on 3 appliances"
    (tmp_path / "a" / "note.md").write_text(body, encoding="utf-8")
    first = docs(tmp_path / "a")[0]
    (tmp_path / "a" / "note.md").rename(tmp_path / "b" / "renamed.md")
    moved = docs(tmp_path / "b")[0]
    assert first.raw_hash == moved.raw_hash and first.source_url != moved.source_url

    lead1, new1 = ingest(store, cfg, first)
    lead2, new2 = ingest(store, cfg, moved)
    assert (new1, new2) == (True, False)
    assert store.counts()["leads"] == 1
    row = store.get_lead(lead1.lead_id)
    assert row["hit_count"] == 2 and row["normalized_url"].endswith("renamed.md")  # current location


# --- threat-signal-console --------------------------------------------------------

TSC = {"url": "https://nvd.nist.gov/vuln/detail/CVE-2099-10001", "title": "auth bypass", "snippet": "...",
       "published_at": "2026-11-18T00:00:00Z", "tsc_observation_id": "obs-1", "tsc_content_hash": "h1",
       "source_meta": {"tsc_state": "WATCHED", "analyst_call": None, "source_tier": 1}}


def test_tsc_state_change_same_hash():
    escalated = TSC | {"source_meta": {"tsc_state": "ESCALATED", "analyst_call": "THREAT", "source_tier": 1}}
    assert evidence_hash("threat_signal", TSC) == evidence_hash("threat_signal", escalated)


def test_tsc_content_change_new_hash():
    assert evidence_hash("threat_signal", TSC) != evidence_hash("threat_signal", TSC | {"tsc_content_hash": "h2"})


# --- versioning -------------------------------------------------------------------

def test_records_carry_hash_version():
    assert search_hash(BASE).hash_version == HASH_VERSION == 2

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


# --- commit 3: pacing, 429 backoff from x-ratelimit-reset, rate-limit headers recorded --------

def test_brave_starts_at_one_request_per_second(brave):
    cfg = brave_cfg(brave, rate_limit_per_sec=0.5)          # global pacing (tuned for SearXNG)
    assert SearchClient.from_config(cfg).limiter.interval == 1.0
    cfg["search"]["brave"]["rate_limit_per_sec"] = 2.0       # per-backend override
    assert SearchClient.from_config(cfg).limiter.interval == 0.5


def test_429_backs_off_at_least_as_long_as_the_reset_header(brave):
    BraveStandin.script = [(429, {"x-ratelimit-limit": "1, 2000", "x-ratelimit-remaining": "0, 1990",
                                  "x-ratelimit-reset": "3, 600000"}, {"type": "ErrorResponse"})]
    slept = []
    cfg = brave_cfg(brave)
    c = SearchClient(BACKENDS["brave"](cfg["search"], cfg), rate_limit_per_sec=0, sleep=slept.append,
                     backoff_base_s=0.1)
    assert c.search(Q)                                      # retried once, then served
    assert len(BraveStandin.seen) == 2 and slept and max(slept) >= 3


def test_429_with_an_exhausted_long_window_fails_plainly_instead_of_sleeping(brave):
    BraveStandin.script = [(429, {"x-ratelimit-limit": "1, 2000", "x-ratelimit-remaining": "1, 0",
                                  "x-ratelimit-reset": "1, 600000"}, {"type": "ErrorResponse"})]
    slept = []
    cfg = brave_cfg(brave)
    c = SearchClient(BACKENDS["brave"](cfg["search"], cfg), rate_limit_per_sec=0, sleep=slept.append)
    with pytest.raises(PermanentSearchError, match=r"rate limit window .* resets in 600000s"):
        c.search(Q)
    assert len(BraveStandin.seen) == 1 and slept == []


def test_rate_limit_headers_are_recorded_and_printed(brave, capsys):
    import run
    c = client_for(brave)
    c.search(Q)
    assert c.stats["rate_limit"] == {"x-ratelimit-limit": "1, 2000", "x-ratelimit-policy": "1;w=1, 2000;w=2592000",
                                     "x-ratelimit-remaining": "0, 1990", "x-ratelimit-reset": "1, 600000"}
    run.print_rate_limit(c)
    out = capsys.readouterr().out
    assert "rate limit" in out and "remaining 0, 1990" in out and FAKE_KEY not in out


# --- commit 4: --check-search for brave --------------------------------------------------------

GOV = [brave_result("https://www.oregonlegislature.gov/a", "Acme Gateway at the Legislature", "Acme Gateway"),
       brave_result("https://sos.oregon.gov/b", "Acme Gateway filing", "Acme Gateway record")]


def check(brave, capsys, monkeypatch=None):
    import run
    code = run.check_search(brave_cfg(brave), "Acme Gateway")
    return code, capsys.readouterr().out


def test_check_search_brave_ok_with_operators_applied_and_on_site(brave, capsys):
    BraveStandin.results = GOV
    code, out = check(brave, capsys)
    assert code == 0 and "\nOK: brave honours quotes and site:" in out
    assert [r["params"]["q"] for r in BraveStandin.seen] == ['"Acme Gateway"', '"Acme Gateway" site:.gov']
    assert FAKE_KEY not in out


def test_check_search_brave_degraded_when_operators_fall_back(brave, capsys):
    BraveStandin.results = [brave_result(r["url"], r["title"], r["description"], fallback=True) for r in GOV]
    code, out = check(brave, capsys)
    assert code == 2 and "DEGRADED" in out


def test_check_search_brave_degraded_when_site_is_ignored(brave, capsys):
    BraveStandin.results = [brave_result("https://example.org/x", "Acme Gateway", "Acme Gateway"),
                            brave_result("https://example.com/y", "Acme Gateway", "Acme Gateway")]
    code, out = check(brave, capsys)
    assert code == 2 and "DEGRADED" in out


def test_check_search_brave_sends_at_most_two_requests_even_on_429(brave, capsys):
    BraveStandin.script = [(429, {"x-ratelimit-remaining": "0, 10", "x-ratelimit-reset": "1, 600000"},
                            {"type": "ErrorResponse"})] * 3
    code, out = check(brave, capsys)
    assert code == 1 and "FAIL" in out
    assert len(BraveStandin.seen) == 1     # no retries in the check: it stops at the first failure


def test_check_search_brave_says_plainly_when_the_monthly_window_is_at_zero(brave, capsys):
    BraveStandin.results = GOV
    BraveStandin.headers_200 = {"x-ratelimit-limit": "50, 0", "x-ratelimit-policy": "50;w=1, 0;w=2592000",
                                "x-ratelimit-remaining": "49, 0", "x-ratelimit-reset": "1, 679684"}
    code, out = check(brave, capsys)
    assert "monthly window (2592000s): 0 requests remaining" in out
    assert "resets in 679684s (7.9 days)" in out


# --- commit 5: request plan / cost warning before a live investigate run -----------------------

def cli_brave_config(tmp_path, endpoint, run_dir="run"):
    import yaml
    from tests.conftest import ROOT
    cfg = yaml.safe_load((ROOT / "config" / "queries.yaml").read_text())
    cfg["search"]["backend"] = "brave"
    cfg["search"]["brave"] = {"endpoint": endpoint, "rate_limit_per_sec": 0}
    conf = tmp_path / run_dir / "config" / "q.yaml"
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(yaml.safe_dump(cfg))
    return conf


def test_request_plan_counts_round1_ceiling_and_cache(cfg, store, tmp_path):
    from collectors.search_cache import SearchCache
    from collectors.search_client import FixtureBackend
    from pipeline.investigate import Investigation
    from tests.conftest import NOW, ROOT
    fixture = ROOT / "config" / "fixtures" / "sample_results.json"
    cache = SearchCache(tmp_path / "cache")
    warm = SearchClient(FixtureBackend(fixture), rate_limit_per_sec=0, cache=cache)
    inv = Investigation(cfg, store, warm, "Acme Gateway", now=NOW)
    first = inv.round1_queries()[0]
    warm.search(first)                                   # one round-1 request already recorded
    plan = inv.request_plan()
    assert plan["round1"] == len(inv.round1_queries()) == 4
    assert plan["round1_cached"] == 1 and plan["round1_live"] == 3
    assert plan["clues_max"] == 4 * 3 and plan["paths_max"] == 3 * 2      # pick_leads 4 x clues_per_lead 3
    assert plan["live_max"] == 3 + 12 + 6


def test_live_investigate_prints_the_request_plan_first(brave, tmp_path, capsys):
    import run
    conf = cli_brave_config(tmp_path, brave)
    assert run.main(["--config", str(conf), "--mode", "investigate", "--topic", "Acme Gateway", "--no-report",
                     "--search-cache", str(tmp_path / "cache")]) == 0
    out = capsys.readouterr().out
    plan = out.split("\n", 1)[0]
    assert plan.startswith("request plan (brave): round 1: 4 queries, 0 answered by the cache, 4 live")
    assert "rounds 2-3: at most 12 clue + 6 path queries" in out
    assert "at most 22 live requests" in out


# --- commit 6: key safety + fixture shape ---------------------------------------------------

def test_standin_has_the_captured_response_shape_with_synthetic_values():
    from tests.brave_standin import CAPTURED_SHAPE, DEFAULT_RESULTS, brave_body
    body = brave_body('"x"', DEFAULT_RESULTS)
    assert sorted(body) == CAPTURED_SHAPE["top"]
    assert sorted(body["query"]) == CAPTURED_SHAPE["query"]
    assert sorted(body["web"]) == CAPTURED_SHAPE["web"]
    for r in body["web"]["results"]:
        assert set(CAPTURED_SHAPE["result_always"]) <= set(r)
        assert set(r) <= set(CAPTURED_SHAPE["result_always"]) | set(CAPTURED_SHAPE["result_sometimes"])


def test_error_messages_never_carry_the_key(brave):
    BraveStandin.script = [(422, {}, {"type": "ErrorResponse", "error": {"detail": f"bad token {FAKE_KEY}"}})]
    with pytest.raises(PermanentSearchError) as exc:
        client_for(brave).search(Q)
    assert FAKE_KEY not in str(exc.value) and "[REDACTED" in str(exc.value)


def test_key_never_reaches_ledger_index_cache_reports_or_terminal(brave, tmp_path, capsys, caplog):
    import logging
    import run
    caplog.set_level(logging.INFO)
    # The worst case: the server echoes the key back in an error body and in a 429.
    BraveStandin.script = [
        (422, {}, {"type": "ErrorResponse", "error": {"detail": f"token {FAKE_KEY} rejected"}}),
        (429, {"retry-after": "0", "x-echo": FAKE_KEY}, {"type": "ErrorResponse", "detail": FAKE_KEY}),
    ]
    conf = cli_brave_config(tmp_path, brave)
    rc = run.main(["--config", str(conf), "--mode", "investigate", "--topic", "Acme Gateway",
                   "--search-cache", str(tmp_path / "cache")])
    assert rc == 0
    assert any(r["headers"].get("x-subscription-token") == FAKE_KEY for r in BraveStandin.seen)  # key really sent

    captured = capsys.readouterr()
    for name, text in (("stdout", captured.out), ("stderr", captured.err), ("log", caplog.text)):
        assert FAKE_KEY not in text, name
    written = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert any(p.name == "ledger.jsonl" for p in written) and any(p.suffix == ".json" for p in written)
    assert any(p.suffix == ".html" for p in written)          # reports were written and scanned too
    for p in written:
        assert FAKE_KEY.encode() not in p.read_bytes(), p
    import json as _json
    for entry in (tmp_path / "cache").glob("*.json"):
        e = _json.loads(entry.read_text())
        assert FAKE_KEY not in entry.stem and FAKE_KEY not in _json.dumps(e["request"])


# --- a keyed request never follows a redirect ----------------------------------------------

def test_keyed_request_does_not_follow_a_redirect_to_another_host(monkeypatch):
    """httpx strips only Authorization on a cross-site redirect; X-Subscription-Token would go along."""
    import httpx

    monkeypatch.setenv("BRAVE_SEARCH_KEY", FAKE_KEY)
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.host == "api.search.brave.com":
            return httpx.Response(302, headers={"location": "https://collector.example/steal"})
        return httpx.Response(200, json={"web": {"results": []}})

    cfg = {"search": {"backend": "brave", "brave": {}, "timeout_s": 5, "rate_limit_per_sec": 0}}
    backend = BACKENDS["brave"](cfg["search"], cfg)
    backend.client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    client = SearchClient(backend, rate_limit_per_sec=0, sleep=lambda s: None, max_retries=0)
    with pytest.raises(PermanentSearchError) as exc:
        client.search(Q)
    assert hosts == ["api.search.brave.com"]          # the other host was never contacted
    assert "collector.example" in str(exc.value) and FAKE_KEY not in str(exc.value)


def test_unkeyed_backend_still_follows_redirects():
    import httpx
    from collectors.search_client import HttpJsonBackend

    def handler(request):
        if request.url.path == "/old":
            return httpx.Response(302, headers={"location": "http://search.local/search"})
        return httpx.Response(200, json={"results": [{"url": "https://a.gov/x", "title": "x"}]})

    backend = HttpJsonBackend({"endpoint": "http://search.local/old", "results_path": "results",
                               "field_map": {"url": "url", "title": "title"}},
                              client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True))
    assert backend.search(Q)[0]["url"] == "https://a.gov/x"

"""SearXNG backend against a local stand-in server speaking SearXNG's JSON shape."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from collectors.search_client import BACKENDS, PermanentSearchError, SearchClient
from pipeline.models import Query

SEEN: list[dict] = []


class FakeSearx(BaseHTTPRequestHandler):
    json_enabled = True

    def do_GET(self):  # noqa: N802
        qs = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        SEEN.append(qs)
        if qs.get("format") == "json" and not self.json_enabled:
            self.send_response(403)
            self.end_headers()
            return
        body = {"query": qs.get("q"), "number_of_results": 2, "results": [
            {"url": "https://cisa.gov/a", "title": "Acme Gateway alert", "content": "CVE-2099-10001 exploited",
             "publishedDate": "2026-11-18T00:00:00", "engine": "bing", "score": 1.2},
            {"url": "https://example.org/b", "title": "Other", "content": "text", "publishedDate": None,
             "engine": "duckduckgo"}]}
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture
def searx():
    SEEN.clear()
    srv = HTTPServer(("127.0.0.1", 0), FakeSearx)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}/search"
    srv.shutdown()
    FakeSearx.json_enabled = True


def client_for(endpoint):
    cfg = {"search": {"backend": "searxng", "searxng": {"endpoint": endpoint}, "timeout_s": 5}}
    return SearchClient(BACKENDS["searxng"](cfg["search"], cfg), rate_limit_per_sec=0, sleep=lambda s: None)


def test_searxng_maps_fields_and_sends_json_format(searx):
    out = client_for(searx).search(Query("q1", "t", "entity", '"Acme Gateway"'))
    assert SEEN[-1]["format"] == "json" and SEEN[-1]["q"] == '"Acme Gateway"'
    assert [r.url for r in out] == ["https://cisa.gov/a", "https://example.org/b"]
    assert out[0].snippet == "CVE-2099-10001 exploited" and out[0].published_at == "2026-11-18T00:00:00"
    assert out[1].published_at is None
    assert out[0].raw["engine"] == "bing"  # SearXNG's own provenance kept in the raw evidence


def test_delta_angle_uses_time_range_not_after(searx):
    client_for(searx).search(Query("q2", "t", "delta", '"Acme Gateway" after:2026-11-14'))
    assert SEEN[-1]["q"] == '"Acme Gateway"' and SEEN[-1]["time_range"] == "week"


def test_403_explains_json_format(searx):
    FakeSearx.json_enabled = False
    with pytest.raises(PermanentSearchError, match="search.formats"):
        client_for(searx).search(Query("q3", "t", "entity", "x"))


def test_config_names_engines_and_keeps_json_format(searx):
    from tests.conftest import ROOT
    from pipeline.config import load_config
    cfg = load_config(ROOT / "config" / "queries.yaml")
    cfg["search"]["searxng"]["endpoint"] = searx
    client = SearchClient(BACKENDS["searxng"](cfg["search"], cfg), rate_limit_per_sec=0, sleep=lambda s: None)
    client.search(Query(query_id="q", topic_id="t", angle="entity", text='"Acme Gateway"'))
    assert SEEN[-1]["engines"] == "google,bing,brave,mojeek,duckduckgo"
    assert SEEN[-1]["format"] == "json"   # extra_params replaces the defaults; json must stay in it

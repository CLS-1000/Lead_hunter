"""A local stand-in for the Brave Web Search API, for tests.

It answers with the SHAPE of a real response captured on 2026-11-22 (same top-level keys,
same per-result keys, rate-limit headers) but every value is synthetic, so no third-party
text is stored in the repo. Requests (params + headers) are recorded in `BraveStandin.seen`.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

FAKE_KEY = "BSAtestkey-0000000000000000000000"   # 31+ chars, like a real one; never a real key

# Key NAMES of a real Brave Web Search response (captured 2026-11-22, q="Oregon Legislature").
# Names only: the captured values (third-party text) are not stored anywhere in the repo.
CAPTURED_SHAPE = {
    "top": ["infobox", "mixed", "query", "type", "web"],
    "query": ["bad_results", "city", "cleaned", "country", "header_country", "is_navigational",
              "is_news_breaking", "more_results_available", "original", "postal_code", "related_queries",
              "search_operators", "should_fallback", "show_strict_warning", "spellcheck_off", "state"],
    "web": ["family_friendly", "results", "type"],
    "result_always": ["description", "family_friendly", "is_live", "is_source_both", "is_source_local", "language",
                      "meta_url", "profile", "search_operators_fallback", "subtype", "title", "type", "url"],
    "result_sometimes": ["age", "article", "deep_results", "extra_snippets", "page_age", "thumbnail"],
}


def brave_result(url: str, title: str, description: str = "", *, page_age: str | None = None,
                 fallback: bool = False, extra: list[str] | None = None) -> dict[str, Any]:
    r = {
        "type": "search_result", "subtype": "generic", "is_live": False, "is_source_local": False,
        "is_source_both": False, "family_friendly": True, "language": "en",
        "title": title, "url": url, "description": description,
        "extra_snippets": extra if extra is not None else ["synthetic extra snippet one", "two"],
        "profile": {"name": "Example", "url": url, "long_name": "example", "img": ""},
        "meta_url": {"scheme": "https", "netloc": urlparse(url).netloc, "hostname": urlparse(url).hostname,
                     "favicon": "", "path": urlparse(url).path},
        "search_operators_fallback": fallback,
    }
    if page_age:
        r["page_age"] = page_age
        r["age"] = "synthetic age"
    return r


def brave_body(query: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    return {"type": "search",
            "query": {"original": query, "cleaned": query, "more_results_available": True,
                      "show_strict_warning": False, "is_navigational": False, "is_news_breaking": False,
                      "spellcheck_off": True, "country": "us", "bad_results": False, "should_fallback": False,
                      "postal_code": "", "city": "", "header_country": "", "state": "",
                      "related_queries": ["synthetic related query"], "search_operators": {"applied": False}},
            "infobox": {"type": "graph", "results": []},
            "mixed": {"type": "mixed", "main": [{"type": "web", "index": i, "all": False}
                                                for i in range(len(results))]},
            "web": {"type": "search", "results": results, "family_friendly": True}}


DEFAULT_RESULTS = [
    brave_result("https://www.cisa.gov/acme", "<strong>Acme Gateway</strong> advisory &amp; patch",
                 "The <strong>Acme Gateway</strong> flaw CVE-2099-10001 is exploited.", page_age="2026-11-18T09:30:00"),
    brave_result("https://example.org/acme-notes", "Acme Gateway notes", "Notes on <b>Acme Gateway</b>."),
]

RATE_HEADERS = {"x-ratelimit-limit": "1, 2000", "x-ratelimit-policy": "1;w=1, 2000;w=2592000",
                "x-ratelimit-remaining": "0, 1990", "x-ratelimit-reset": "1, 600000"}


class BraveStandin(BaseHTTPRequestHandler):
    seen: list[dict[str, Any]] = []
    # Behaviour knobs (reset by the fixture): a list of (status, headers, body) to serve in order,
    # then fall back to `results` with 200.
    script: list[tuple[int, dict[str, str], Any]] = []
    results: list[dict[str, Any]] = DEFAULT_RESULTS
    headers_200: dict[str, str] = RATE_HEADERS

    def do_GET(self):  # noqa: N802
        qs = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        BraveStandin.seen.append({"params": qs, "headers": {k.lower(): v for k, v in self.headers.items()}})
        if BraveStandin.script:
            status, headers, body = BraveStandin.script.pop(0)
        else:
            status, headers, body = 200, BraveStandin.headers_200, brave_body(qs.get("q", ""), BraveStandin.results)
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def start() -> tuple[HTTPServer, str]:
    BraveStandin.seen = []
    BraveStandin.script = []
    BraveStandin.results = DEFAULT_RESULTS
    BraveStandin.headers_200 = RATE_HEADERS
    srv = HTTPServer(("127.0.0.1", 0), BraveStandin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}/res/v1/web/search"

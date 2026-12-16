"""Search execution: pluggable backend + rate limiting + retries + normalization.

Backends implement one method, `search(query) -> list[dict]`, returning the
provider's raw result dicts. The client owns everything provider-agnostic:
pacing, retrying, and mapping results into `NormalizedResult`.

Wiring a live API: either point `HttpJsonBackend` at it via `search.http` in the
config (works for most JSON GET APIs), or subclass `SearchBackend` and register
it in `BACKENDS`.
"""

from __future__ import annotations

import html
import json
import os
import random
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from collectors.search_cache import SearchCache, SearchCacheMiss
from pipeline.models import NormalizedResult, Query


class TransientSearchError(Exception):
    """Retryable: timeouts, 429, 5xx, connection resets. `retry_after`: the server's own
    minimum wait in seconds (Retry-After / x-ratelimit-reset), if it gave one."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _csv(value: str | None) -> list[str]:
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def rate_limit_wait(headers: Any) -> tuple[float | None, str]:
    """(seconds to wait, which window) from a 429's headers. Retry-After wins; otherwise the
    x-ratelimit-reset of the window(s) with remaining 0 (Brave sends one value per window,
    e.g. "1, 600000" for per-second and per-month), the longest of them."""
    ra = headers.get("retry-after")
    if ra and ra.strip().replace(".", "", 1).isdigit():
        return float(ra), "retry-after"
    resets, remaining = _csv(headers.get("x-ratelimit-reset")), _csv(headers.get("x-ratelimit-remaining"))
    policy = _csv(headers.get("x-ratelimit-policy"))
    out = [(float(resets[i]), i) for i, rem in enumerate(remaining)
           if rem == "0" and i < len(resets) and resets[i].replace(".", "", 1).isdigit()]
    if not out and resets and resets[0].replace(".", "", 1).isdigit():
        out = [(float(resets[0]), 0)]
    if not out:
        return None, ""
    wait, i = max(out)
    return wait, f"{i + 1}" + (f" ({policy[i]})" if i < len(policy) else "")


RATE_LIMIT_HEADERS = ("x-ratelimit-limit", "x-ratelimit-policy", "x-ratelimit-remaining", "x-ratelimit-reset",
                      "retry-after")


class PermanentSearchError(Exception):
    """Not retryable: 4xx (except 429), bad config, malformed response."""


class SearchBackend(Protocol):
    name: str

    def search(self, query: Query) -> list[dict[str, Any]]: ...


# --------------------------------------------------------------------- backends


class FixtureBackend:
    """Offline backend over a JSON file of synthetic results.

    File shape: {"by_query_id": {qid: [results]}, "by_term": {term: [results]}}.
    Lookup order: exact query_id, then any `by_term` key contained in the query
    text (case-insensitive). Lets tests and demos run with zero network.
    """

    name = "fixture"

    def __init__(self, path: str | Path):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.by_query_id: dict[str, list[dict]] = data.get("by_query_id", {})
        self.by_term: dict[str, list[dict]] = data.get("by_term", {})

    def search(self, query: Query) -> list[dict[str, Any]]:
        return self.results_from(self.execute(self.request_for(query)))

    # request -> response -> results, split so a SearchCache can sit in the middle
    def request_for(self, query: Query) -> dict[str, Any]:
        return {"endpoint": "fixture", "params": {"query_id": query.query_id, "q": query.text}}

    def execute(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        p = request["params"]
        if p["query_id"] in self.by_query_id:
            return list(self.by_query_id[p["query_id"]])
        text = p["q"].casefold()
        hits: list[dict] = []
        for term in sorted(self.by_term):
            if term.casefold() in text:
                hits.extend(self.by_term[term])
        return hits

    @staticmethod
    def results_from(body: Any) -> list[dict[str, Any]]:
        return list(body)


class HttpJsonBackend:
    """Generic JSON GET search API. Configure in `search.http`."""

    name = "http"

    def __init__(self, cfg: dict[str, Any], timeout_s: float = 20.0, client: httpx.Client | None = None):
        self.cfg = cfg
        self.client = client or httpx.Client(timeout=timeout_s, follow_redirects=True)

    def search(self, query: Query) -> list[dict[str, Any]]:
        return self.results_from(self.execute(self.request_for(query)))

    # request -> response -> results, split so a SearchCache can sit in the middle
    def request_for(self, query: Query) -> dict[str, Any]:
        """Everything that decides the response, minus headers (they can carry API keys)."""
        c = self.cfg
        text = query.text
        for pat in c.get("strip_patterns") or []:  # operators this backend can't use (e.g. after:)
            text = re.sub(pat, "", text).strip()
        params = {c.get("query_param", "q"): text, **(c.get("extra_params") or {}),
                  **((c.get("angle_params") or {}).get(query.angle) or {})}
        return {"endpoint": c["endpoint"], "params": params}

    def execute(self, request: dict[str, Any]) -> Any:
        """Send the request. Every error raised has the API key scrubbed out of its message,
        even if the server echoed the key back in a response body."""
        try:
            return self._execute(request)
        except TransientSearchError as exc:
            raise TransientSearchError(self._scrub(str(exc)), retry_after=exc.retry_after) from None
        except PermanentSearchError as exc:
            raise PermanentSearchError(self._scrub(str(exc))) from None

    def _scrub(self, text: str) -> str:
        key_env = self.cfg.get("api_key_env")
        key = os.environ.get(key_env) if key_env else None
        return text.replace(key, f"[REDACTED:{key_env}]") if key else text

    def _execute(self, request: dict[str, Any]) -> Any:
        c = self.cfg
        headers = {"User-Agent": "lead_hunter/0.1", **(c.get("headers") or {})}
        key_env = c.get("api_key_env")
        if key_env and os.environ.get(key_env):
            headers[c.get("api_key_header", "Authorization")] = c.get("api_key_prefix", "") + os.environ[key_env]
        elif key_env and c.get("api_key_required"):
            raise PermanentSearchError(f"{key_env} is not set; {self.name} needs an API key in that variable")
        # A request carrying an API key never follows a redirect: httpx strips only the
        # Authorization header on a cross-site redirect, so a custom key header
        # (Brave's X-Subscription-Token) would go to whatever host the redirect names.
        # header names are case-insensitive: a static `headers` entry spelled differently counts too
        key_header = c.get("api_key_header", "Authorization").casefold()
        keyed = any(name.casefold() == key_header for name in headers)
        try:
            resp = self.client.get(request["endpoint"], params=request["params"], headers=headers,
                                   follow_redirects=not keyed)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise TransientSearchError(str(exc)) from exc
        if keyed and resp.is_redirect:
            target = urlsplit(resp.headers.get("location", "")).hostname or "an unknown host"
            raise PermanentSearchError(
                f"HTTP {resp.status_code}: redirected to {target}; not followed because the request carries "
                f"an API key. Check the endpoint in the config.")
        # Rate-limit headers only (never the request headers: they hold the key)
        self.last_rate_limit = {k: resp.headers[k] for k in RATE_LIMIT_HEADERS if k in resp.headers}
        if resp.status_code == 429:
            wait, window = rate_limit_wait(resp.headers)
            max_wait = float(c.get("max_rate_limit_wait_s", 60))
            if wait is not None and wait > max_wait:
                raise PermanentSearchError(
                    f"HTTP 429: rate limit window {window} is used up and resets in {wait:g}s "
                    f"(more than the {max_wait:g}s lead_hunter will wait). Check the plan's quota.")
            raise TransientSearchError("HTTP 429", retry_after=wait)
        if resp.status_code >= 500:
            raise TransientSearchError(f"HTTP {resp.status_code}")
        if resp.status_code == 403 and c.get("hint_403"):
            raise PermanentSearchError(f"HTTP 403: {c['hint_403']}")
        if resp.status_code >= 400:
            raise PermanentSearchError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        try:
            return resp.json()
        except ValueError as exc:
            raise PermanentSearchError("response was not JSON") from exc

    def results_from(self, body: Any) -> list[dict[str, Any]]:
        c = self.cfg
        node: Any = body
        for part in (c.get("results_path") or "").split("."):
            if part:
                node = node.get(part, []) if isinstance(node, dict) else []
        if not isinstance(node, list):
            raise PermanentSearchError("results_path did not resolve to a list")
        fmap = c.get("field_map") or {}
        out = [{std: r.get(src) for std, src in fmap.items()} | {"_raw": r} for r in node if isinstance(r, dict)]
        for r in out:  # highlight markup (<strong>) off mapped text before anything else reads it; _raw keeps it
            for f in c.get("strip_html") or []:
                if isinstance(r.get(f), str):
                    r[f] = strip_html(r[f])
        return out


_TAG = re.compile(r"<[^>]+>")


def strip_html(text: str) -> str:
    """'<strong>Acme</strong> &amp; co' -> 'Acme & co'. Tags first, then entities."""
    return " ".join(html.unescape(_TAG.sub("", text)).split())


BACKENDS: dict[str, Callable[[dict[str, Any], dict[str, Any]], SearchBackend]] = {}


def register_backend(name: str):
    def deco(factory):
        BACKENDS[name] = factory
        return factory
    return deco


@register_backend("fixture")
def _fixture_factory(search_cfg: dict[str, Any], root_cfg: dict[str, Any]) -> SearchBackend:
    from pipeline.config import resolve_path
    return FixtureBackend(resolve_path(root_cfg, search_cfg["fixture_path"]))


SEARXNG_DEFAULTS: dict[str, Any] = {
    "endpoint": "http://127.0.0.1:8080/search",
    "query_param": "q",
    "extra_params": {"format": "json", "safesearch": 0},
    # SearXNG fans a query out to other engines; Google-only `after:` is stripped and the
    # time-boxed angle uses SearXNG's own time_range filter instead.
    "angle_params": {"delta": {"time_range": "week"}},
    "strip_patterns": [r"\s*\bafter:\S+"],
    "results_path": "results",
    "field_map": {"url": "url", "title": "title", "snippet": "content", "published_at": "publishedDate"},
    "hint_403": "SearXNG refused format=json. Add `json` under search.formats in its settings.yml "
                "and restart it (see deploy/searxng/).",
}


@register_backend("searxng")
def _searxng_factory(search_cfg: dict[str, Any], root_cfg: dict[str, Any]) -> SearchBackend:
    merged = {**SEARXNG_DEFAULTS, **(search_cfg.get("searxng") or {})}
    backend = HttpJsonBackend(merged, timeout_s=float(search_cfg.get("timeout_s", 20)))
    backend.name = "searxng"
    return backend


BRAVE_DEFAULTS: dict[str, Any] = {
    "endpoint": "https://api.search.brave.com/res/v1/web/search",
    "query_param": "q",
    "extra_params": {"count": 20},
    # The "last week" angle: Brave's own freshness filter (pw = past week) instead of after:,
    # which is stripped from the query text (the cache key still carries the resolved date).
    "angle_params": {"delta": {"freshness": "pw"}},
    "strip_patterns": [r"\s*\b(?:after|before):\S+"],
    "headers": {"Accept": "application/json"},
    "api_key_env": "BRAVE_SEARCH_KEY",          # read from the environment, never stored in config
    "api_key_header": "X-Subscription-Token",
    "api_key_prefix": "",
    "api_key_required": True,
    "results_path": "web.results",
    "field_map": {"url": "url", "title": "title", "snippet": "description", "published_at": "page_age"},
    "strip_html": ["title", "snippet"],           # Brave highlights matches with <strong>
    "rate_limit_per_sec": 1.0,                    # start at 1/s; a 429 waits out x-ratelimit-reset
    "max_rate_limit_wait_s": 60,                  # a window resetting later than this (monthly) fails plainly
}


@register_backend("brave")
def _brave_factory(search_cfg: dict[str, Any], root_cfg: dict[str, Any]) -> SearchBackend:
    merged = {**BRAVE_DEFAULTS, **(search_cfg.get("brave") or {})}
    backend = HttpJsonBackend(merged, timeout_s=float(search_cfg.get("timeout_s", 20)))
    backend.name = "brave"
    return backend


@register_backend("http")
def _http_factory(search_cfg: dict[str, Any], root_cfg: dict[str, Any]) -> SearchBackend:
    return HttpJsonBackend(search_cfg.get("http", {}), timeout_s=float(search_cfg.get("timeout_s", 20)))


# ----------------------------------------------------------------------- client


class RateLimiter:
    """Minimum spacing between calls. Clock and sleep are injectable for tests."""

    def __init__(self, per_sec: float, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.interval = 1.0 / per_sec if per_sec > 0 else 0.0
        self.clock, self.sleep = clock, sleep
        self._next = 0.0

    def wait(self) -> None:
        now = self.clock()
        if now < self._next:
            self.sleep(self._next - now)
            now = self._next
        self._next = now + self.interval


class SearchClient:
    def __init__(
        self,
        backend: SearchBackend,
        *,
        rate_limit_per_sec: float = 1.0,
        max_retries: int = 4,
        backoff_base_s: float = 0.5,
        backoff_max_s: float = 30.0,
        max_results: int = 20,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        cache: SearchCache | None = None,
    ):
        self.backend = backend
        self.cache = cache
        if cache is not None and not all(hasattr(backend, m) for m in ("request_for", "execute", "results_from")):
            raise ValueError(f"backend {backend.name!r} can't be cached: it needs request_for/execute/results_from")
        self.limiter = RateLimiter(rate_limit_per_sec, clock=clock, sleep=sleep)
        self.max_retries = max_retries
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self.max_results = max_results
        self.sleep = sleep
        self.rng = rng or random.Random(0)  # seeded: jitter is reproducible
        self.stats: dict[str, Any] = {"calls": 0, "retries": 0, "failures": 0,
                                      "dropped": {}}  # {"no_url"|"no_host": {engine: n}}, see normalize_results

    @classmethod
    def from_config(cls, cfg: dict[str, Any], **overrides: Any) -> "SearchClient":
        s = cfg.get("search", {})
        name = s.get("backend", "fixture")
        backend = BACKENDS[name](s, cfg)
        # Pacing protects remote APIs; a local fixture file doesn't need it.
        # A backend preset/section may set its own pace (brave: 1/s), ahead of the global one.
        own = (getattr(backend, "cfg", None) or {}).get("rate_limit_per_sec")
        rate = 0.0 if name == "fixture" else float(own if own is not None else s.get("rate_limit_per_sec", 1.0))
        kwargs: dict[str, Any] = {
            "rate_limit_per_sec": rate,
            "max_retries": int(s.get("max_retries", 4)),
            "backoff_base_s": float(s.get("backoff_base_s", 0.5)),
            "backoff_max_s": float(s.get("backoff_max_s", 30.0)),
            "max_results": int(s.get("max_results_per_query", 20)),
        }
        cache_cfg = s.get("cache") or {}
        if cache_cfg.get("dir"):
            from pipeline.config import resolve_path
            kwargs["cache"] = SearchCache(resolve_path(cfg, str(cache_cfg["dir"])), cache_cfg.get("mode", "record"),
                                          cache_cfg.get("run_now"))
        return cls(backend, **(kwargs | overrides))

    def backoff_delay(self, attempt: int) -> float:
        """Exponential backoff with 'equal jitter': half fixed, half random."""
        cap = min(self.backoff_max_s, self.backoff_base_s * (2 ** attempt))
        return cap / 2 + self.rng.uniform(0, cap / 2)

    def search(self, query: Query) -> list[NormalizedResult]:
        """Results for one query, each tagged with `retrieval`: where they came from
        ({"source": "live"} or {"source": "cache", ...}), recorded on every raw hit."""
        if self.cache is None:
            raw_results = self._with_retries(lambda: self.backend.search(query))
            # when the response really arrived (wall clock): the record's own fetched_at is the
            # run's "now", which --now may pin for reproducible scoring
            fetched_at = datetime.now(UTC).replace(microsecond=0).isoformat()
            return normalize_results(raw_results, self.max_results, {"source": "live", "fetched_at": fetched_at},
                                     self.stats["dropped"])

        b = self.backend
        request = b.request_for(query)
        key = self.cache.key(b.name, query.text, request["params"])
        entry = self.cache.get(key)
        if entry is not None:
            return normalize_results(b.results_from(entry["response"]), self.max_results,
                                     {"source": "cache", "cache_key": key, "fetched_at": entry["fetched_at"]},
                                     self.stats["dropped"])
        if self.cache.mode == "replay-only":
            raise SearchCacheMiss(f"replay-only: no cached response for {query.query_id} "
                                  f"[{b.name}] {query.text!r} (key {key}) in {self.cache.dir}")
        body = self._with_retries(lambda: b.execute(request))
        results = b.results_from(body)  # parse before saving: a malformed body is never cached
        fetched_at = datetime.now(UTC).replace(microsecond=0).isoformat()
        self.cache.put(key, backend=b.name, query_text=query.text, request=request, fetched_at=fetched_at,
                       response=body)
        return normalize_results(results, self.max_results, {"source": "live", "cache_key": key, "fetched_at": fetched_at},
                                 self.stats["dropped"])

    def _with_retries(self, call: Callable[[], Any]) -> Any:
        attempt = 0
        while True:
            self.limiter.wait()
            self.stats["calls"] += 1
            try:
                return call()
            except TransientSearchError as exc:
                if attempt >= self.max_retries:
                    self.stats["failures"] += 1
                    raise
                self.stats["retries"] += 1
                # at least as long as the server asked (x-ratelimit-reset / Retry-After)
                self.sleep(max(self.backoff_delay(attempt), exc.retry_after or 0.0))
                attempt += 1
            finally:
                rl = getattr(self.backend, "last_rate_limit", None)
                if rl:
                    self.stats["rate_limit"] = dict(rl)


def result_engine(r: dict[str, Any]) -> str:
    """Which upstream engine produced a result (SearXNG's `engine`), or 'unknown'."""
    raw = r.get("_raw") if isinstance(r.get("_raw"), dict) else r
    return str(raw.get("engine") or r.get("engine") or "unknown")


def normalize_results(raw_results: list[dict[str, Any]], limit: int,
                      retrieval: dict[str, Any] | None = None,
                      dropped: dict[str, dict[str, int]] | None = None) -> list[NormalizedResult]:
    """Map raw results to NormalizedResult. A hit with no URL, or a URL with no host
    (a broken engine's redirect like http:///go/v1/...), can't carry provenance: it's
    skipped, never guessed, and counted per engine in `dropped` {"no_url"|"no_host": {engine: n}}."""
    out: list[NormalizedResult] = []
    for rank, r in enumerate(raw_results[:limit], start=1):
        url = str(r.get("url") or r.get("link") or "").strip()
        reason = "no_url" if not url else ("no_host" if not urlsplit(url).hostname else None)
        if reason:
            if dropped is not None:
                per = dropped.setdefault(reason, {})
                per[result_engine(r)] = per.get(result_engine(r), 0) + 1
            continue
        out.append(
            NormalizedResult(
                url=url,
                title=" ".join(str(r.get("title") or "").split()),
                snippet=" ".join(str(r.get("snippet") or r.get("description") or "").split()),
                published_at=(str(r["published_at"]) if r.get("published_at") else None),
                rank=rank,
                raw=r.get("_raw", {k: v for k, v in r.items()}),
                retrieval=dict(retrieval or {}),
            )
        )
    return out

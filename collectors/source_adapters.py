"""Pluggable source adapters -> RawRecord with full provenance.

Every adapter returns `RawRecord`s whose `payload` is the evidence as received
(title/text/url/published_at plus the source's own fields). Provenance fields:
`fetched_at`, `query_id`, `source_url`, `raw_hash` (fingerprint of the evidence
fields only; see pipeline.canonical.evidence_key).

Add a source: write a class with `name` and `fetch(...)`, decorate it with
`@register_adapter("name")`, and reference it from `sources:` in the config.
"""

from __future__ import annotations

import html
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from collectors.search_client import SearchClient
import hashlib

from pipeline.canonical import HASH_VERSION, evidence_hash
from pipeline.models import Query, RawRecord

ADAPTERS: dict[str, type] = {}


def register_adapter(name: str):
    def deco(cls):
        cls.name = name
        ADAPTERS[name] = cls
        return cls
    return deco


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


class SourceAdapter(Protocol):
    name: str

    def fetch(self, query: Query, *, fetched_at: str) -> list[RawRecord]: ...


def _record(query: Query, adapter: str, source_url: str, payload: dict[str, Any], fetched_at: str,
            retrieval: dict[str, Any] | None = None) -> RawRecord:
    return RawRecord(
        raw_hash=evidence_hash(adapter, payload),
        hash_version=HASH_VERSION,
        query_id=query.query_id,
        topic_id=query.topic_id,
        source_url=source_url,
        fetched_at=fetched_at,
        adapter=adapter,
        payload=payload,
        parent_lead_id=query.parent_lead_id,
        hop=query.hop,
        engine=query.engine,
        compiled_id=query.compiled_id,
        retrieval=dict(retrieval or {}),
    )


@register_adapter("search")
class SearchAdapter:
    """Runs a Query through the SearchClient; one RawRecord per result.

    The payload holds only what the source returned, and raw_hash covers only its
    evidence fields, so the same page under five queries, engines or rankings shares
    one raw_hash (query_id and engine are provenance)."""

    def __init__(self, client: SearchClient, **_: Any):
        self.client = client

    def fetch(self, query: Query, *, fetched_at: str) -> list[RawRecord]:
        records = []
        for r in self.client.search(query):
            payload = {
                "url": r.url,
                "title": r.title,
                "snippet": r.snippet,
                "published_at": r.published_at,
                "source_fields": r.raw,
            }
            records.append(_record(query, self.name, r.url, payload, fetched_at, r.retrieval))
        return records


@register_adapter("rss")
class RssAdapter:
    """RSS 2.0 / Atom feed. `url` may be http(s) or a local path.

    `fetch_bytes` is injectable so tests (or a caching layer) can supply content.
    """

    def __init__(self, url: str, fetch_bytes: Callable[[str], bytes] | None = None, timeout_s: float = 20.0,
                 max_bytes: int = 10_000_000, **_: Any):
        self.url = url
        self.max_bytes = max_bytes
        self.fetch_bytes = fetch_bytes or (lambda u: _default_fetch(u, timeout_s, max_bytes))

    def fetch(self, query: Query, *, fetched_at: str) -> list[RawRecord]:
        body = self.fetch_bytes(self.url)
        if len(body) > self.max_bytes:  # an injected fetch_bytes (cache, auth) gets the same cap
            raise FeedTooLarge(f"feed {self.url} is larger than {self.max_bytes} bytes (rss max_bytes)")
        root = ET.fromstring(body)
        out = []
        for item in _feed_items(root):
            payload = {**item, "feed_url": self.url}
            out.append(_record(query, self.name, item.get("url") or self.url, payload, fetched_at))
        return out


@register_adapter("local_documents")
class LocalDocumentsAdapter:
    """Files on disk you collected yourself (.txt .md .html .json).

    JSON files may hold one object or a list with url/title/snippet|text/published_at.
    Plain files become one record each with a file:// source_url.
    """

    EXTS = {".txt", ".md", ".html", ".htm", ".json"}

    def __init__(self, path: str | Path, max_chars: int = 4000, **_: Any):
        self.path = Path(path)
        self.max_chars = max_chars

    def fetch(self, query: Query, *, fetched_at: str) -> list[RawRecord]:
        if not self.path.exists():
            return []
        files = [self.path] if self.path.is_file() else sorted(p for p in self.path.rglob("*") if p.suffix.lower() in self.EXTS)
        out: list[RawRecord] = []
        for f in files:
            file_url = f.resolve().as_uri()
            if f.suffix.lower() == ".json":
                data = json.loads(f.read_text(encoding="utf-8"))
                for i, obj in enumerate(data if isinstance(data, list) else [data]):
                    payload = {
                        "url": obj.get("url") or f"{file_url}#{i}",
                        "title": obj.get("title", f.stem),
                        "snippet": obj.get("snippet") or obj.get("text", "")[: self.max_chars],
                        "published_at": obj.get("published_at"),
                        "file": f.name,
                    }
                    out.append(_record(query, self.name, payload["url"], payload, fetched_at))
            else:
                raw_bytes = f.read_bytes()
                text = raw_bytes.decode("utf-8", errors="replace")
                if f.suffix.lower() in {".html", ".htm"}:
                    text = _strip_html(text)
                title = next((ln.strip("# ").strip() for ln in text.splitlines() if ln.strip()), f.stem)
                payload = {
                    "url": file_url,
                    "title": title[:300],
                    "snippet": " ".join(text.split())[: self.max_chars],
                    "published_at": None,
                    "file": f.name,
                    "content_sha256": hashlib.sha256(raw_bytes).hexdigest(),  # whole file, not the excerpt
                }
                out.append(_record(query, self.name, file_url, payload, fetched_at))
        return out


@register_adapter("threat_signal")
class ThreatSignalAdapter:
    """Reads triaged signals from a threat-signal-console data directory.

    Opens TSC's `index.sqlite` read-only (it never writes to TSC; the index is
    rebuildable from TSC's own audit log, so reading it is safe). One RawRecord
    per TSC observation on a signal in `states`, carrying TSC's provenance:
    observation_id, signal_id, content_hash, source tier, gate state/reason and
    the latest analyst call.

    Topic routing: a signal goes to the first watchlist topic whose entities or
    identifiers appear in its text (keywords alone don't count, same rule as the
    on-target check). Unmatched signals go to `unmatched_topic_id`, or are
    skipped if that's empty.
    """

    DEFAULT_TIER_CREDIBILITY = {1: 1.0, 2: 0.8, 3: 0.5, 4: 0.2}

    def __init__(self, data_dir: str | Path, watchlist: list[dict[str, Any]] | None = None,
                 states: list[str] | None = None, tier_credibility: dict[Any, float] | None = None,
                 unmatched_topic_id: str = "", **_: Any):
        self.db_path = Path(data_dir).expanduser() / "index.sqlite"
        self.watchlist = watchlist or []
        self.states = [s.upper() for s in (states or ["ESCALATED", "WATCHED"])]
        self.tier_cred = {int(k): float(v) for k, v in (tier_credibility or self.DEFAULT_TIER_CREDIBILITY).items()}
        self.unmatched = unmatched_topic_id

    def _route(self, text: str) -> str:
        folded = text.casefold()
        for topic in self.watchlist:
            terms = [*topic.get("entities", []), *topic.get("identifiers", [])]
            if any(t and t.casefold() in folded for t in terms):
                return topic["id"]
        return self.unmatched

    def fetch(self, query: Query, *, fetched_at: str) -> list[RawRecord]:
        import sqlite3

        if not self.db_path.exists():
            raise FileNotFoundError(f"threat-signal-console index not found: {self.db_path}")
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            ph = ",".join("?" * len(self.states))
            signals = conn.execute(
                f"SELECT * FROM signals WHERE state IN ({ph}) ORDER BY first_seen, signal_id", self.states).fetchall()
            out: list[RawRecord] = []
            for sig in signals:
                verdict = conn.execute(
                    "SELECT call, analyst_id, created_at FROM verdicts WHERE signal_id=? ORDER BY seq DESC LIMIT 1",
                    (sig["signal_id"],)).fetchone()
                observations = conn.execute(
                    "SELECT * FROM observations WHERE signal_id=? ORDER BY observed_at, observation_id",
                    (sig["signal_id"],)).fetchall()
                for obs in observations:
                    try:
                        labels = json.loads(obs["raw"] or "{}").get("labels") or []
                    except ValueError:
                        labels = []
                    if "lead_hunter" in labels:
                        continue  # our own export coming back; not independent evidence
                    topic_id = self._route(f"{obs['title']}\n{obs['description']}\n{sig['subject_key']}")
                    if not topic_id:
                        continue
                    url = obs["reference_url"] or obs["source_uri"]
                    if url and not url.startswith(("http://", "https://", "file://")):
                        url = Path(url).resolve().as_uri() + f"#{obs['object_key']}"
                    meta = {
                        "origin": "threat_signal",
                        "credibility": self.tier_cred.get(int(obs["source_tier"])),
                        "source_name": obs["source_name"],
                        "source_tier": int(obs["source_tier"]),
                        "tsc_signal_id": sig["signal_id"],
                        "tsc_state": sig["state"],
                        "tsc_reason": sig["reason"],
                        "analyst_call": verdict["call"] if verdict else None,
                    }
                    payload = {
                        "url": url,
                        "title": obs["title"],
                        "snippet": obs["description"],
                        "published_at": obs["observed_at"],
                        "tsc_observation_id": obs["observation_id"],
                        "tsc_content_hash": obs["content_hash"],
                        "indicators": json.loads(obs["indicators"] or "[]"),
                        "source_meta": meta,
                    }
                    rq = Query(query_id=query.query_id, topic_id=topic_id, angle=query.angle, text=query.text)
                    out.append(_record(rq, self.name, url, payload, fetched_at))
            return out
        finally:
            conn.close()


# ---------------------------------------------------------------------- helpers

_TAG = re.compile(r"<[^>]+>")
_SCRIPT = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)


def _strip_html(s: str) -> str:
    return html.unescape(_TAG.sub(" ", _SCRIPT.sub(" ", s)))


class FeedTooLarge(ValueError):
    """A feed bigger than the adapter's max_bytes (default 10 MB); it isn't read past the limit."""


def _default_fetch(url: str, timeout_s: float, max_bytes: int = 10_000_000) -> bytes:
    if url.startswith(("http://", "https://")):
        with httpx.stream("GET", url, timeout=timeout_s, follow_redirects=True,
                          headers={"User-Agent": "lead_hunter/0.1"}) as r:
            r.raise_for_status()
            buf = bytearray()
            for chunk in r.iter_bytes():
                buf += chunk
                if len(buf) > max_bytes:
                    raise FeedTooLarge(f"feed {url} is larger than {max_bytes} bytes (rss max_bytes)")
            return bytes(buf)
    p = Path(url)
    if p.stat().st_size > max_bytes:
        raise FeedTooLarge(f"feed {url} is larger than {max_bytes} bytes (rss max_bytes)")
    return p.read_bytes()


def _feed_items(root: ET.Element) -> list[dict[str, Any]]:
    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    items = []
    for el in root.iter():
        if local(el.tag) not in {"item", "entry"}:
            continue
        fields: dict[str, Any] = {}
        for child in el:
            name = local(child.tag)
            if name == "link":
                fields["url"] = child.get("href") or (child.text or "").strip()
            elif name == "title":
                fields["title"] = (child.text or "").strip()
            elif name in {"description", "summary", "content"}:
                fields["snippet"] = " ".join(_strip_html(child.text or "").split())
            elif name in {"pubDate", "published", "updated"} and "published_at" not in fields:
                fields["published_at"] = (child.text or "").strip()
            elif name in {"guid", "id"}:
                fields["guid"] = (child.text or "").strip()
        items.append(fields)
    return items


def build_adapter(name: str, **kwargs: Any) -> SourceAdapter:
    if name not in ADAPTERS:
        raise KeyError(f"unknown adapter {name!r}; registered: {sorted(ADAPTERS)}")
    return ADAPTERS[name](**kwargs)

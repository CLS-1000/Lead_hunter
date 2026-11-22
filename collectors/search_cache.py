"""On-disk search response cache: makes a live run replayable.

One JSON file per request, named by its key:

    key = sha256(canonical_json({"backend": name, "query": exact query text, "params": request params}))

The file holds the request, when it was fetched live, and the backend's response
body exactly as parsed from the wire. On a hit, the body goes through the same
backend parser as a live response, so a hit yields the same results as the live
call that recorded it.

Modes:
  record       serve from the cache when the entry exists, else go live and save it
  replay-only  never go live; a missing entry raises SearchCacheMiss, which stops the
               run (a missing response is never treated as "no results")

Request headers are not part of the key or the file: they can carry API keys.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pipeline.canonical import canonical_json, sha256_hex

CACHE_VERSION = 1
MODES = ("record", "replay-only")


class SearchCacheMiss(Exception):
    """replay-only mode: the request isn't in the cache. Not retryable, not skippable."""


class SearchCache:
    def __init__(self, directory: str | Path, mode: str = "record"):
        if mode not in MODES:
            raise ValueError(f"search cache mode must be one of {MODES}, not {mode!r}")
        self.dir = Path(directory)
        self.mode = mode
        self.stats = {"hits": 0, "misses": 0, "saved": 0}
        if mode == "replay-only" and not self.dir.is_dir():
            raise SearchCacheMiss(f"replay-only: cache directory {self.dir} does not exist")

    @staticmethod
    def key(backend: str, query_text: str, params: dict[str, Any]) -> str:
        return sha256_hex(canonical_json({"backend": backend, "query": query_text, "params": params}))

    def path(self, key: str) -> Path:
        return self.dir / f"{key}.json"

    def get(self, key: str) -> dict[str, Any] | None:
        p = self.path(key)
        if not p.exists():
            self.stats["misses"] += 1
            return None
        entry = json.loads(p.read_text(encoding="utf-8"))
        if entry.get("key") != key or entry.get("cache_version") != CACHE_VERSION:
            raise ValueError(f"cache entry {p} doesn't match its key or cache version")
        self.stats["hits"] += 1
        return entry

    def put(self, key: str, *, backend: str, query_text: str, request: dict[str, Any], fetched_at: str,
            response: Any) -> dict[str, Any]:
        entry = {"cache_version": CACHE_VERSION, "key": key, "backend": backend, "query_text": query_text,
                 "request": request, "fetched_at": fetched_at, "response": response}
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path(key).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(entry, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path(key))  # atomic: a crash never leaves a half-written entry
        self.stats["saved"] += 1
        return entry

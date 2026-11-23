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


def recorded_run_times(directory: str | Path) -> tuple[list[str], list[str]]:
    """(distinct run_now values in the cache, fetched_at of entries recorded without one)."""
    nows: set[str] = set()
    legacy: list[str] = []
    for p in sorted(Path(directory).glob("*.json")):
        e = json.loads(p.read_text(encoding="utf-8"))
        if e.get("run_now"):
            nows.add(e["run_now"])
        else:
            legacy.append(e.get("fetched_at") or "?")
    return sorted(nows), sorted(legacy)


def replay_now(directory: str | Path) -> str:
    """The `now` a replay-only run must use so it sends byte-identical requests (query text
    carries dates such as after:YYYY-MM-DD). Only when the cache holds exactly one recording
    run's time; otherwise raises AmbiguousReplayTime saying what to pass as --now."""
    nows, legacy = recorded_run_times(directory)
    if len(nows) == 1 and not legacy:
        return nows[0]
    parts = []
    if nows:
        parts.append("recorded run times: " + ", ".join(nows))
    if legacy:
        parts.append(f"{len(legacy)} entries without a recorded run time (fetched {legacy[0]} .. {legacy[-1]})")
    raise AmbiguousReplayTime(f"replay-only needs the recording run's time; pass --now. {'; '.join(parts) or 'cache is empty'}")


class AmbiguousReplayTime(Exception):
    """replay-only without --now, and the cache doesn't pin down a single recording run."""


class SearchCacheMiss(Exception):
    """replay-only mode: the request isn't in the cache. Not retryable, not skippable."""


class SearchCache:
    def __init__(self, directory: str | Path, mode: str = "record", run_now: str | None = None):
        if mode not in MODES:
            raise ValueError(f"search cache mode must be one of {MODES}, not {mode!r}")
        self.dir = Path(directory)
        self.mode = mode
        self.run_now = run_now  # the recording run's "now", stored on every new entry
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
                 "request": request, "fetched_at": fetched_at, "run_now": self.run_now, "response": response}
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path(key).with_suffix(".json.tmp")
        tmp.write_text(json.dumps(entry, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path(key))  # atomic: a crash never leaves a half-written entry
        self.stats["saved"] += 1
        return entry

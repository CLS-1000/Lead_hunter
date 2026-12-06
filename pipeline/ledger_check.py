"""Read-only ledger check: `uv run run.py --verify-ledger`.

Checks, in order:
  1. Every line is complete JSON (a torn last line or a corrupt line is a FAIL).
  2. The hash chain: each chained event's `prev_hash` matches the previous line, or, for the
     first chained event after older unchained lines, the sha256 of the whole file before it
     (see pipeline/store.py). A broken link, or an unchained event after the chain started,
     is a FAIL: something edited, removed or inserted a line.
  3. Event IDs are unique. Repeats among older, unchained events are a WARN (ledgers written
     before run IDs were made unique can hold them; nothing can fix them now). Repeats among
     chained events are a FAIL.
  4. The index matches the ledger: the ledger is replayed into a temporary index and compared
     with the one on disk (leads with their score, tier and hit count; raw records; runs).
     A difference is a FAIL: run --rebuild-index.

Nothing is written: the ledger is only read, the index is opened read-only, and the replay
goes to a temporary folder that is deleted afterwards.
"""

from __future__ import annotations

import collections
import hashlib
import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from pipeline.store import GENESIS_HASH, Store

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

LEVELS = ("OK", "WARN", "FAIL")
MAX_LISTED = 20


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def check_chain(data: bytes) -> dict[str, Any]:
    """Steps 1-3 over the ledger's bytes."""
    problems: list[tuple[str, str]] = []
    lines = data.split(b"\n")
    if data and not data.endswith(b"\n"):
        problems.append(("FAIL", f"line {len(lines)}: the last line has no newline (a torn write)"))
    lines = lines[:-1]  # after the final newline (or the torn tail, reported above)
    offset, prev_line, prev_chained, chain_started = 0, None, False, False
    chain_start_line = None
    ids_legacy: collections.Counter[str] = collections.Counter()
    ids_chained: collections.Counter[str] = collections.Counter()
    n_events = n_chained = 0
    for n, raw in enumerate(lines, start=1):
        start, offset = offset, offset + len(raw) + 1
        if not raw.strip():
            continue
        try:
            ev = json.loads(raw)
        except ValueError:
            problems.append(("FAIL", f"line {n}: not valid JSON"))
            prev_line, prev_chained = raw, False
            continue
        n_events += 1
        if "prev_hash" in ev:
            n_chained += 1
            if prev_chained:
                expected, against = _sha(prev_line), f"line {n - 1}"
            elif start == 0:
                expected, against = GENESIS_HASH, "the empty ledger (genesis)"
            else:
                expected, against = _sha(data[:start]), f"the {start} bytes before it (anchor)"
            if ev["prev_hash"] != expected:
                problems.append(("FAIL", f"line {n}: chain broken: prev_hash doesn't match {against}"))
            if not chain_started:
                chain_started, chain_start_line = True, n
            ids_chained[ev.get("event_id", "")] += 1
        else:
            if chain_started:
                problems.append(("FAIL", f"line {n}: an unchained event after the chain started at line "
                                         f"{chain_start_line}"))
            ids_legacy[ev.get("event_id", "")] += 1
        prev_line, prev_chained = raw, "prev_hash" in ev
    rep_chained = sum(c - 1 for c in ids_chained.values() if c > 1)
    rep_legacy = sum(c - 1 for c in ids_legacy.values() if c > 1)
    if rep_chained:
        problems.append(("FAIL", f"{rep_chained} repeated event ID(s) among chained events"))
    if rep_legacy:
        problems.append(("WARN", f"{rep_legacy} repeated event ID(s) among older, unchained events "
                                 f"(written before run IDs were made unique; left as they are)"))
    return {"events": n_events, "chained": n_chained, "legacy": n_events - n_chained,
            "chain_starts_at_line": chain_start_line, "problems": problems}


def _snapshot(db: sqlite3.Connection) -> dict[str, Any]:
    db.row_factory = sqlite3.Row
    leads = {r["lead_id"]: (r["score"], r["tier"], r["hit_count"], r["first_seen_at"])
             for r in db.execute("SELECT lead_id, score, tier, hit_count, first_seen_at FROM leads")}
    count = lambda t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]  # noqa: E731
    return {"leads": leads, "raw_records": count("raw_records"), "runs": count("runs")}


def compare_index(jsonl_path: Path, sqlite_path: Path) -> list[tuple[str, str]]:
    """Step 4: replay the ledger into a temporary index and compare it with the one on disk."""
    if not sqlite_path.exists():
        return [("WARN", f"no index at {sqlite_path}; run --rebuild-index to build it")]
    with tempfile.TemporaryDirectory(prefix="lh-verify-") as tmp:
        fresh = Store(jsonl_path, Path(tmp) / "index.sqlite")
        try:
            fresh.rebuild_index()
            want = _snapshot(fresh.db)
        except Exception as exc:  # noqa: BLE001 - any replay error is the finding
            return [("FAIL", f"the ledger doesn't replay: {exc}")]
        finally:
            fresh.close()
    con = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    try:
        have = _snapshot(con)
    finally:
        con.close()
    problems = []
    diff = sorted(k for k in set(want["leads"]) | set(have["leads"])
                  if want["leads"].get(k) != have["leads"].get(k))
    if diff:
        problems.append(("FAIL", f"index differs from the ledger on {len(diff)} lead(s) (e.g. {diff[0]}); "
                                 f"run --rebuild-index"))
    for key in ("raw_records", "runs"):
        if want[key] != have[key]:
            problems.append(("FAIL", f"index has {have[key]} {key}, the ledger replays to {want[key]}; "
                                     f"run --rebuild-index"))
    return problems


def run_in_progress(jsonl_path: Path) -> bool:
    lock = jsonl_path.with_name(jsonl_path.name + ".lock")
    if fcntl is None or not lock.exists():
        return False
    with lock.open("r") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    return False


def verify_ledger(jsonl_path: str | Path, sqlite_path: str | Path) -> dict[str, Any]:
    jsonl_path, sqlite_path = Path(jsonl_path), Path(sqlite_path)
    if not jsonl_path.exists():
        return {"status": "FAIL", "events": 0, "chained": 0, "legacy": 0, "chain_starts_at_line": None,
                "problems": [("FAIL", f"no ledger at {jsonl_path}")]}
    report = check_chain(jsonl_path.read_bytes())
    if run_in_progress(jsonl_path):
        report["problems"].append(("WARN", "a run is writing to this ledger now; the index check may see it mid-run"))
    unreadable = any(level == "FAIL" and ("JSON" in msg or "torn" in msg) for level, msg in report["problems"])
    if not unreadable:  # an unreadable ledger can't be replayed; the line problems are the finding
        report["problems"] += compare_index(jsonl_path, sqlite_path)
    worst = max((LEVELS.index(level) for level, _ in report["problems"]), default=0)
    report["status"] = LEVELS[worst]
    return report


def format_report(report: dict[str, Any], jsonl_path: str | Path) -> str:
    chain = (f"chain from line {report['chain_starts_at_line']}" if report["chain_starts_at_line"]
             else "no chained events yet")
    out = [f"ledger {jsonl_path}: {report['events']} events ({report['legacy']} older unchained, "
           f"{report['chained']} chained; {chain})"]
    probs = report["problems"]
    out += [f"  {level}: {msg}" for level, msg in probs[:MAX_LISTED]]
    if len(probs) > MAX_LISTED:
        out.append(f"  ... and {len(probs) - MAX_LISTED} more")
    out.append(f"{report['status']}: " + {"OK": "the ledger is intact and the index matches it",
                                          "WARN": "intact, with the warnings above",
                                          "FAIL": "see the failures above"}[report["status"]])
    return "\n".join(out)

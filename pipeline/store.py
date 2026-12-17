"""Append-only JSONL ledger + SQLite (WAL) index.

Write path for every change:
  1. serialize event -> append one line to the JSONL ledger -> flush + fsync
  2. apply the same event to SQLite inside a transaction

The ledger is the source of truth. If step 2 fails, the event is still on disk
and `rebuild_index()` replays the ledger into a fresh index. SQLite holds the
canonical/deduplicated view (one row per canonical_hash) for fast queries.

Integrity (hash_chain_version 1):
  * Every event written carries `prev_hash`: the sha256 of the previous ledger line's
    exact UTF-8 bytes (no newline). The first chained event in a ledger that already
    holds older, unchained lines anchors to the sha256 of the whole file before it,
    so editing any earlier line breaks the chain too. An empty ledger starts from
    GENESIS_HASH. Older lines are never rewritten. `verify_ledger()` checks it.
  * Writing takes an exclusive lock on `<ledger>.lock` (fcntl, held until close), so
    two processes can't interleave lines or reserve the same run ID.
  * A ledger whose last line has no newline (a torn write) is refused for appending.

Event types: run_started, raw_hit, lead_observed, lead_scored, pivot_issued, run_finished,
run_failed, investigation_started, investigation_pick, topic_curated, ledger_rescored.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pipeline.canonical import normalize_text
from pipeline.models import Lead, RawRecord, ScoreResult
from pipeline.bills import parse_bill
from pipeline.score import ScoringContext

try:  # POSIX (Linux, WSL, macOS); on Windows-native Python the lock is skipped
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

GENESIS_HASH = "0" * 64
SCHEMA_VERSION = "2"  # bump with any change to SCHEMA; an older index then needs --rebuild-index


class LedgerLocked(RuntimeError):
    """Another lead_hunter process is writing to this ledger."""


class LedgerTorn(RuntimeError):
    """The ledger's last line has no newline (a crash mid-write); appending would glue lines."""


def line_hash(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8")).hexdigest()

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, mode TEXT, started_at TEXT, finished_at TEXT,
  config_hash TEXT, stats TEXT
);
CREATE TABLE IF NOT EXISTS raw_records (
  raw_hash TEXT PRIMARY KEY, source_url TEXT, adapter TEXT,
  first_fetched_at TEXT, last_fetched_at TEXT, seen_count INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS leads (
  lead_id TEXT PRIMARY KEY,
  canonical_hash TEXT NOT NULL UNIQUE,
  normalized_url TEXT, content_hash TEXT, domain TEXT,
  title TEXT, snippet TEXT, published_at TEXT, topic_id TEXT,
  first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  hit_count INTEGER NOT NULL DEFAULT 1,
  query_ids TEXT NOT NULL DEFAULT '[]',
  first_novelty REAL NOT NULL DEFAULT 1.0,
  extracted TEXT NOT NULL DEFAULT '{}',
  parent_lead_id TEXT, hop INTEGER NOT NULL DEFAULT 0,
  score REAL, tier TEXT, tier_reasons TEXT, score_breakdown TEXT,
  verified_by TEXT, scored_at TEXT,
  source_meta TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_leads_url ON leads(normalized_url);
CREATE INDEX IF NOT EXISTS ix_leads_content ON leads(content_hash);
CREATE INDEX IF NOT EXISTS ix_leads_tier_score ON leads(tier, score DESC);
CREATE TABLE IF NOT EXISTS lead_evidence (
  lead_id TEXT NOT NULL, raw_hash TEXT NOT NULL, query_id TEXT, fetched_at TEXT,
  PRIMARY KEY (lead_id, raw_hash, query_id)
);
CREATE TABLE IF NOT EXISTS lead_terms (
  lead_id TEXT NOT NULL, term_type TEXT NOT NULL, term_value TEXT NOT NULL,
  PRIMARY KEY (lead_id, term_type, term_value)
);
CREATE INDEX IF NOT EXISTS ix_terms_value ON lead_terms(term_type, term_value);
CREATE TABLE IF NOT EXISTS lead_term_sources (
  lead_id TEXT NOT NULL, term_type TEXT NOT NULL, term_value TEXT NOT NULL, raw_hash TEXT NOT NULL,
  query_id TEXT, PRIMARY KEY (lead_id, term_type, term_value, raw_hash)
);
CREATE TABLE IF NOT EXISTS picks (
  inv_id TEXT NOT NULL, round TEXT NOT NULL, node TEXT NOT NULL, rank INTEGER, reason TEXT,
  run_id TEXT, picked_at TEXT, PRIMARY KEY (inv_id, round, node, run_id)
);
CREATE TABLE IF NOT EXISTS investigations (
  inv_id TEXT PRIMARY KEY, topic TEXT, topic_def TEXT, first_run_at TEXT, last_run_at TEXT, runs INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pivots (
  query_id TEXT PRIMARY KEY, term_type TEXT, term_value TEXT, parent_lead_id TEXT,
  topic_id TEXT, hop INTEGER, issued_at TEXT, run_id TEXT, query_text TEXT
);
-- Curation (pipeline/curate.py): the content decisions a brief shows, from topic_curated events.
CREATE TABLE IF NOT EXISTS lead_display (
  lead_id TEXT PRIMARY KEY, topic_id TEXT, display_title TEXT, title_group TEXT,
  group_rep INTEGER NOT NULL DEFAULT 0, group_pages INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS term_curation (
  topic_id TEXT NOT NULL, term_type TEXT NOT NULL, term_value TEXT NOT NULL, status TEXT NOT NULL,
  reason TEXT, canonical TEXT, PRIMARY KEY (topic_id, term_type, term_value)
);
CREATE TABLE IF NOT EXISTS topic_leads (
  topic_id TEXT NOT NULL, rank INTEGER NOT NULL, term TEXT NOT NULL, kind TEXT, weight REAL,
  carriers INTEGER, domains TEXT, best_lead_id TEXT, best_title TEXT, best_url TEXT, first_seen TEXT,
  pivoted INTEGER, state_unknown INTEGER, PRIMARY KEY (topic_id, term)
);
CREATE TABLE IF NOT EXISTS rescores (
  rescored_at TEXT, code_commit TEXT, source TEXT, run_id TEXT
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


class Store:
    def __init__(self, jsonl_path: str | Path, sqlite_path: str | Path, *, dry_run: bool = False):
        self.jsonl_path = Path(jsonl_path)
        self.sqlite_path = Path(sqlite_path)
        self.dry_run = dry_run
        self.dry_events: list[dict[str, Any]] = []
        self._seq = 0
        self._lock_fh = None
        self._prev_hash: str | None = None  # chain head, read from the ledger on first append
        if dry_run:
            # Work on an in-memory copy so dedup/novelty reflect real state,
            # but nothing touches disk.
            self.db = sqlite3.connect(":memory:")
            if self.sqlite_path.exists():
                src = sqlite3.connect(f"file:{self.sqlite_path}?mode=ro", uri=True)
                src.backup(self.db)
                src.close()
        else:
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            self.db = self._connect()
        self.db.row_factory = sqlite3.Row
        self.schema_version_on_file = self._init_schema(self.db)

    def _connect(self) -> sqlite3.Connection:
        """Open the index file (WAL) and remember which file it is, so a connection made before
        another process swapped in a rebuilt index is noticed and reopened (see acquire)."""
        db = sqlite3.connect(self.sqlite_path)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.row_factory = sqlite3.Row
        self._db_ino = os.stat(self.sqlite_path).st_ino
        return db

    def _reconnect_if_swapped(self) -> None:
        if self.dry_run:
            return
        try:
            swapped = os.stat(self.sqlite_path).st_ino != self._db_ino
        except FileNotFoundError:
            swapped = True
        if swapped:
            self.db.close()
            self.db = self._connect()
            self.schema_version_on_file = self._init_schema(self.db)

    @staticmethod
    def _init_schema(db: sqlite3.Connection) -> str:
        """Create missing tables; return the index's schema version (a new or pre-versioning
        index is stamped with the current one: it was built by this schema)."""
        db.executescript(SCHEMA)
        with db:
            db.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        return db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]

    def schema_is_current(self) -> bool:
        return self.schema_version_on_file == SCHEMA_VERSION

    @property
    def lock_path(self) -> Path:
        return self.jsonl_path.with_name(self.jsonl_path.name + ".lock")

    def acquire(self) -> None:
        """Take the ledger's write lock for the rest of this Store's life. Called before a
        run reserves its run ID and before the first append; a second writer fails fast."""
        if self.dry_run or self._lock_fh is not None:
            return
        fh = self.lock_path.open("a+")
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                raise LedgerLocked(f"another lead_hunter run is writing to {self.jsonl_path} "
                                   f"(lock {self.lock_path}); wait for it to finish") from None
        self._lock_fh = fh
        # a rebuild may have swapped the index file since this Store opened it: writing through
        # the old connection would land in the detached file and be lost
        self._reconnect_if_swapped()

    def ledger_run_ids(self) -> set[str]:
        """Run IDs started in the ledger itself (the source of truth). The index can lag it:
        an event is on disk before it's applied, and an apply can fail."""
        if self.dry_run:
            out = {e["run_id"] for e in self.dry_events if e.get("event_type") == "run_started"}
            src = self.jsonl_path if self.jsonl_path.exists() else None
        else:
            out, src = set(), self.jsonl_path if self.jsonl_path.exists() else None
        if src is not None:
            with src.open("rb") as fh:
                for raw in fh:
                    if b'"run_started"' not in raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(ev, dict) and ev.get("event_type") == "run_started":
                        out.add(str(ev.get("run_id")))
        return out

    def close(self) -> None:
        self.db.close()
        if self._lock_fh is not None:
            if fcntl is not None:
                fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            self._lock_fh.close()
            self._lock_fh = None

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------ write path

    def append(self, event_type: str, payload: dict[str, Any], run_id: str) -> dict[str, Any]:
        self.acquire()
        if self._prev_hash is None:
            self._prev_hash = self._chain_head()
        self._seq += 1
        event = {
            "event_id": f"{run_id}:{self._seq:06d}",
            "event_type": event_type,
            "run_id": run_id,
            "ts": utc_now_iso(),
            "prev_hash": self._prev_hash,
            "payload": payload,
        }
        line = json.dumps(event, sort_keys=True, ensure_ascii=False)
        if self.dry_run:
            self.dry_events.append(event)
        else:
            # newline="": write "\n" as is on every platform (Windows would add "\r", which
            # the chain would then hash into the next line's prev_hash but not this line's hash)
            with self.jsonl_path.open("a", encoding="utf-8", newline="") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        self._prev_hash = line_hash(line)
        with self.db:  # one transaction per event
            self._apply(event)
        return event

    def _chain_head(self) -> str:
        """The prev_hash for the next event: sha256 of the last line if it's chained; the
        sha256 of the whole file if the ledger so far is older, unchained lines (the anchor);
        GENESIS_HASH for an empty ledger."""
        if not self.jsonl_path.exists() or self.jsonl_path.stat().st_size == 0:
            return GENESIS_HASH
        data = self.jsonl_path.read_bytes()
        if not data.endswith(b"\n"):
            raise LedgerTorn(f"{self.jsonl_path} ends mid-line (a crash during a write?). "
                             f"Check it with --verify-ledger before writing to it again.")
        last = data.rstrip(b"\n").rsplit(b"\n", 1)[-1]
        try:
            chained = "prev_hash" in json.loads(last)
        except ValueError as exc:
            raise LedgerTorn(f"{self.jsonl_path}: last line is not valid JSON") from exc
        return hashlib.sha256(last).hexdigest() if chained else hashlib.sha256(data).hexdigest()

    def _apply(self, event: dict[str, Any]) -> None:
        p, t = event["payload"], event["event_type"]
        if t == "run_started":
            self.db.execute(
                "INSERT OR IGNORE INTO runs(run_id, mode, started_at, config_hash) VALUES (?,?,?,?)",
                (event["run_id"], p.get("mode"), p.get("started_at"), p.get("config_hash")),
            )
        elif t == "run_finished":
            self.db.execute(
                "UPDATE runs SET finished_at=?, stats=? WHERE run_id=?",
                (p.get("finished_at"), json.dumps(p.get("stats", {}), sort_keys=True), event["run_id"]),
            )
        elif t == "run_failed":
            self.db.execute(
                "UPDATE runs SET finished_at=?, stats=? WHERE run_id=?",
                (p.get("failed_at"), json.dumps({"failed": p.get("error", "")}, sort_keys=True), event["run_id"]),
            )
        elif t == "raw_hit":
            r = p["record"]
            self.db.execute(
                """INSERT INTO raw_records(raw_hash, source_url, adapter, first_fetched_at, last_fetched_at)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(raw_hash) DO UPDATE SET
                     seen_count = seen_count + 1,
                     last_fetched_at = max(last_fetched_at, excluded.last_fetched_at)""",
                (r["raw_hash"], r["source_url"], r["adapter"], r["fetched_at"], r["fetched_at"]),
            )
        elif t == "lead_observed":
            self._apply_lead_observed(p["lead"], float(p.get("first_novelty", 1.0)))
        elif t == "lead_scored":
            self.db.execute(
                """UPDATE leads SET score=?, tier=?, tier_reasons=?, score_breakdown=?, verified_by=?, scored_at=?
                   WHERE lead_id=?""",
                (p["score"], p["tier"], json.dumps(p["reasons"]), json.dumps(p["breakdown"], sort_keys=True),
                 p.get("verified_by"), p["scored_at"], p["lead_id"]),
            )
        elif t == "pivot_issued":
            self.db.execute(
                "INSERT OR IGNORE INTO pivots VALUES (?,?,?,?,?,?,?,?,?)",
                (p["query_id"], p["term_type"], p["term_value"], p["parent_lead_id"], p["topic_id"],
                 p["hop"], event["ts"], event["run_id"], p.get("query_text")),
            )
        elif t == "investigation_started":
            self.db.execute(
                """INSERT INTO investigations(inv_id, topic, topic_def, first_run_at, last_run_at, runs)
                   VALUES (?,?,?,?,?,1) ON CONFLICT(inv_id) DO UPDATE SET
                   last_run_at=excluded.last_run_at, topic_def=excluded.topic_def, runs=runs+1""",
                (p["inv_id"], p["topic"], json.dumps(p["topic_def"], sort_keys=True), event["ts"], event["ts"]),
            )
        elif t == "investigation_pick":
            self.db.execute(
                "INSERT OR REPLACE INTO picks VALUES (?,?,?,?,?,?,?)",
                (p["inv_id"], p["round"], p["node"], p.get("rank"), p.get("reason"), event["run_id"], event["ts"]),
            )
        elif t == "topic_curated":
            self._apply_curation(p)
        elif t == "ledger_rescored":
            self.db.execute("INSERT INTO rescores VALUES (?,?,?,?)",
                            (p.get("rescored_at"), p.get("code_commit"), p.get("source"), event["run_id"]))
        else:
            raise ValueError(f"unknown event type {t!r}")

    def _apply_curation(self, p: dict[str, Any]) -> None:
        """A topic's curation replaces the previous one: the latest decisions are the ones in force."""
        tid = p["topic_id"]
        for tbl in ("lead_display", "term_curation", "topic_leads"):
            self.db.execute(f"DELETE FROM {tbl} WHERE topic_id=?", (tid,))
        self.db.executemany(
            "INSERT OR REPLACE INTO lead_display VALUES (?,?,?,?,?,?)",
            [(lid, tid, d["display_title"], d["title_group"], d["group_rep"], d["group_pages"])
             for lid, d in sorted(p["display"].items())])
        self.db.executemany(
            "INSERT INTO term_curation VALUES (?,?,?,?,?,?)",
            [(tid, r["term_type"], r["term_value"], r["status"], r["reason"], r["canonical"]) for r in p["terms"]])
        self.db.executemany(
            "INSERT INTO topic_leads VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(tid, r["rank"], r["term"], r["kind"], r["weight"], r["carriers"], json.dumps(r["domains"]),
              r["best_lead_id"], r["best_title"], r["best_url"], r["first_seen"], r["pivoted"], r["state_unknown"])
             for r in p["leads"]])

    def _apply_lead_observed(self, ld: dict[str, Any], first_novelty: float) -> None:
        lid, seen = ld["lead_id"], ld["fetched_at"]
        meta = json.dumps(ld.get("source_meta") or {}, sort_keys=True)
        row = self.db.execute("SELECT query_ids, published_at FROM leads WHERE lead_id=?", (lid,)).fetchone()
        if row is None:
            self.db.execute(
                """INSERT INTO leads(lead_id, canonical_hash, normalized_url, content_hash, domain, title, snippet,
                     published_at, topic_id, first_seen_at, last_seen_at, hit_count, query_ids, first_novelty,
                     extracted, parent_lead_id, hop, source_meta)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?)""",
                (lid, ld["canonical_hash"], ld["normalized_url"], ld["content_hash"], ld["domain"], ld["title"],
                 ld["snippet"], ld["published_at"], ld["topic_id"], seen, seen, json.dumps([ld["query_id"]]),
                 first_novelty, json.dumps(ld["extracted"], sort_keys=True), ld.get("parent_lead_id"), ld.get("hop", 0),
                 json.dumps(ld.get("source_meta") or {}, sort_keys=True)),
            )
        else:
            qids = sorted(set(json.loads(row["query_ids"])) | {ld["query_id"]})
            self.db.execute(
                """UPDATE leads SET hit_count = hit_count + 1,
                     last_seen_at = max(last_seen_at, ?), first_seen_at = min(first_seen_at, ?),
                     query_ids = ?, published_at = COALESCE(published_at, ?),
                     source_meta = CASE WHEN ? = '{}' THEN source_meta ELSE ? END,
                     normalized_url = CASE WHEN ? LIKE 'file:%' AND ? >= last_seen_at THEN ?
                                           ELSE normalized_url END
                   WHERE lead_id = ?""",
                (seen, seen, json.dumps(qids), ld["published_at"], meta, meta,
                 ld["normalized_url"], seen, ld["normalized_url"], lid),
            )
        self.db.execute(
            "INSERT OR IGNORE INTO lead_evidence VALUES (?,?,?,?)", (lid, ld["raw_hash"], ld["query_id"], seen)
        )
        ex = ld["extracted"]
        terms = (
            [("identifier", v) for _, v in ex.get("identifiers", [])]
            + [("entity", e) for e in ex.get("entities_matched", []) + ex.get("entities_candidate", [])]
            + [("domain", d) for d in ex.get("domains", [])]
        )
        self.db.executemany("INSERT OR IGNORE INTO lead_terms VALUES (?,?,?)", [(lid, a, b) for a, b in terms])
        # lead_terms is the union over every hit of this page, while leads.extracted keeps the first
        # hit only; each term's own hit is filed here so a term the first snippet lacks is traceable.
        self.db.executemany("INSERT OR IGNORE INTO lead_term_sources VALUES (?,?,?,?,?)",
                            [(lid, a, b, ld["raw_hash"], ld["query_id"]) for a, b in terms])

    # ------------------------------------------------------- high-level writes

    def observe(self, record: RawRecord, lead: Lead, run_id: str) -> bool:
        """Append the raw hit and the lead observation. Returns True if the lead is new.

        Evidence we already hold stays with the lead that holds it: if this raw_hash is
        on file under another lead (a local file that was moved or renamed, so its
        path-based identity changed), the observation is filed under that lead instead
        of starting a duplicate."""
        known = self.db.execute(
            "SELECT e.lead_id, l.canonical_hash FROM lead_evidence e JOIN leads l USING(lead_id) "
            "WHERE e.raw_hash=? AND e.lead_id != ? ORDER BY l.first_seen_at, l.rowid LIMIT 1",
            (record.raw_hash, lead.lead_id)).fetchone()
        if not lead.domain:
            # Every lead needs a site: credibility, mirrors and one-per-site picks all key on it.
            # Search hits without a host are dropped in normalize_results; reaching here is a bug.
            raise ValueError(f"lead {lead.lead_id} has an empty domain (url {lead.normalized_url!r}, "
                             f"query {record.query_id}); refusing to record it")
        if known and self.get_lead(lead.lead_id) is None:
            lead = replace(lead, lead_id=known["lead_id"], canonical_hash=known["canonical_hash"])
        self.append("raw_hit", {"record": record.to_dict()}, run_id)
        is_new = self.get_lead(lead.lead_id) is None
        novelty = self._novelty_at_first_sight(lead) if is_new else 1.0
        self.append("lead_observed", {"lead": lead.to_dict(), "first_novelty": novelty}, run_id)
        return is_new

    def term_sources(self, lead_id: str) -> list[dict[str, Any]]:
        """Each of a lead's terms with the hit(s) it was read from, first hit first."""
        return [dict(r) for r in self.db.execute(
            """SELECT s.term_type, s.term_value, s.raw_hash, s.query_id, e.fetched_at
               FROM lead_term_sources s LEFT JOIN lead_evidence e
                 ON e.lead_id = s.lead_id AND e.raw_hash = s.raw_hash AND e.query_id IS s.query_id
               WHERE s.lead_id = ? ORDER BY s.term_type, s.term_value, e.fetched_at, s.raw_hash""", (lead_id,))]

    def record_score(self, lead_id: str, result: ScoreResult, run_id: str, scored_at: str) -> bool:
        """Append a lead_scored event only if score/tier/reasons changed. Returns True if written."""
        cur = self.get_lead(lead_id)
        if cur and cur["score"] == result.score and cur["tier"] == result.tier and \
                json.loads(cur["tier_reasons"] or "[]") == list(result.reasons):
            return False
        self.append(
            "lead_scored",
            {"lead_id": lead_id, "score": result.score, "tier": result.tier, "reasons": list(result.reasons),
             "breakdown": result.breakdown, "verified_by": result.verified_by, "scored_at": scored_at},
            run_id,
        )
        return True

    def _novelty_at_first_sight(self, lead: Lead) -> float:
        """Share of the lead's identifiers/entities not already known from other leads.
        Frozen at first sight so re-runs don't erode a lead's score."""
        e = lead.extracted
        terms = [("identifier", v) for _, v in e.identifiers] + [("entity", x) for x in (*e.entities_matched, *e.entities_candidate)]
        if not terms:
            return 0.5
        known = sum(
            1 for tt, tv in terms
            if self.db.execute("SELECT 1 FROM lead_terms WHERE term_type=? AND term_value=? LIMIT 1", (tt, tv)).fetchone()
        )
        return round(0.5 + 0.5 * (1 - known / len(terms)), 4)

    # ------------------------------------------------------------- read path

    def get_lead(self, lead_id: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM leads WHERE lead_id=?", (lead_id,)).fetchone()

    def iter_leads(self, tier: str | None = None, topic_id: str | None = None) -> Iterator[sqlite3.Row]:
        where, args = [], []
        if tier:
            where.append("tier=?")
            args.append(tier)
        if topic_id:
            where.append("topic_id=?")
            args.append(topic_id)
        sql = "SELECT * FROM leads" + (" WHERE " + " AND ".join(where) if where else "")
        yield from self.db.execute(sql + " ORDER BY score DESC, lead_id", args)

    def evidence_adapters(self, lead_id: str) -> set[str]:
        return {r[0] for r in self.db.execute(
            """SELECT DISTINCT r.adapter FROM lead_evidence e JOIN raw_records r USING(raw_hash)
               WHERE e.lead_id=?""", (lead_id,))}

    def evidence_for(self, lead_id: str) -> list[sqlite3.Row]:
        return list(self.db.execute(
            """SELECT e.raw_hash, e.query_id, e.fetched_at, r.source_url, r.adapter
               FROM lead_evidence e LEFT JOIN raw_records r USING(raw_hash)
               WHERE e.lead_id=? ORDER BY e.fetched_at, e.query_id""", (lead_id,)))

    def counts(self) -> dict[str, int]:
        q = lambda s: self.db.execute(s).fetchone()[0]  # noqa: E731
        return {
            "leads": q("SELECT COUNT(*) FROM leads"),
            "raw_records": q("SELECT COUNT(*) FROM raw_records"),
            "raw_hits": q("SELECT COALESCE(SUM(seen_count),0) FROM raw_records"),
        }

    def scoring_context(self, lead_id: str) -> ScoringContext:
        row = self.db.execute("SELECT rowid AS rid, * FROM leads WHERE lead_id=?", (lead_id,)).fetchone()
        if row is None:
            raise KeyError(lead_id)
        qids = json.loads(row["query_ids"])
        mirror = None  # earliest-observed copy (insertion order breaks ties) is the original
        if normalize_text(f"{row['title']} {row['snippet']}"):
            m = self.db.execute(
                """SELECT lead_id FROM leads WHERE content_hash=? AND lead_id != ?
                   AND (first_seen_at < ? OR (first_seen_at = ? AND rowid < ?))
                   ORDER BY first_seen_at, rowid LIMIT 1""",
                (row["content_hash"], lead_id, row["first_seen_at"], row["first_seen_at"], row["rid"]),
            ).fetchone()
            mirror = m["lead_id"] if m else None

        corroboration: dict[str, tuple[str, ...]] = {}
        for (ident,) in self.db.execute(
            "SELECT term_value FROM lead_terms WHERE lead_id=? AND term_type='identifier'", (lead_id,)
        ):
            if parse_bill(ident):
                doms = self.bill_corroborators(ident, row)
                if doms:
                    corroboration[ident] = doms
                continue
            doms = self.db.execute(
                """SELECT DISTINCT l.domain FROM lead_terms t JOIN leads l ON l.lead_id = t.lead_id
                   WHERE t.term_type='identifier' AND t.term_value=? AND l.lead_id != ?
                     AND l.domain != ? AND l.content_hash != ?""",
                (ident, lead_id, row["domain"], row["content_hash"]),
            ).fetchall()
            if doms:
                corroboration[ident] = tuple(sorted(d[0] for d in doms))

        extra = tuple(
            r[0] for r in self.db.execute(
                f"SELECT term_value FROM pivots WHERE query_id IN ({','.join('?' * len(qids))})", qids)
        ) if qids else ()
        return ScoringContext(
            first_novelty=row["first_novelty"],
            distinct_queries=len(qids),
            hit_count=row["hit_count"],
            mirror_of=mirror,
            corroboration=corroboration,
            extra_terms=extra,
        )

    def bill_corroborators(self, ident: str, row: sqlite3.Row) -> tuple[str, ...]:
        """Other domains carrying the same bill, under the bill corroboration rule:
        - same state + same session + same number: counts
        - a different known session: never counts
        - session unknown on one side (or both): counts only if this investigation (topic) has
          seen at most one session for that state + number; two or more = ambiguous
        The state must be known on both sides. Mirrors and the lead's own domain never count."""
        state, number, session = parse_bill(ident)
        if state is None:
            return ()
        rows = self.db.execute(
            """SELECT t.term_value, l.lead_id, l.domain, l.content_hash FROM lead_terms t
               JOIN leads l ON l.lead_id = t.lead_id
               WHERE t.term_type='identifier' AND l.topic_id=? AND t.term_value LIKE ?""",
            (row["topic_id"], f"{state} {number}%")).fetchall()
        same = [(r, parse_bill(r["term_value"])) for r in rows]
        same = [(r, p) for r, p in same if p and p[0] == state and p[1] == number]
        sessions = {p[2] for _, p in same if p[2]}
        out = set()
        for r, p in same:
            if r["lead_id"] == row["lead_id"] or r["domain"] == row["domain"] or r["content_hash"] == row["content_hash"]:
                continue
            if session and p[2]:
                ok = session == p[2]
            else:
                ok = len(sessions) <= 1
            if ok:
                out.add(r["domain"])
        return tuple(sorted(out))

    def leads_sharing_identifiers(self, lead_ids: list[str]) -> list[str]:
        if not lead_ids:
            return []
        ph = ",".join("?" * len(lead_ids))
        rows = self.db.execute(
            f"""SELECT DISTINCT t2.lead_id FROM lead_terms t1
                JOIN lead_terms t2 ON t1.term_type='identifier' AND t2.term_type='identifier'
                                   AND t1.term_value = t2.term_value
                WHERE t1.lead_id IN ({ph}) ORDER BY t2.lead_id""", lead_ids)
        out = [r[0] for r in rows]
        # bills: same state + number, any session, may corroborate (see bill_corroborators)
        for (ident,) in self.db.execute(
                f"SELECT DISTINCT term_value FROM lead_terms WHERE term_type='identifier' AND lead_id IN ({ph})",
                lead_ids).fetchall():
            pb = parse_bill(ident)
            if pb and pb[0]:
                for (lid, value) in self.db.execute(
                        "SELECT lead_id, term_value FROM lead_terms WHERE term_type='identifier' AND term_value LIKE ?",
                        (f"{pb[0]} {pb[1]}%",)).fetchall():
                    q = parse_bill(value)
                    if q and q[:2] == pb[:2] and lid not in out:
                        out.append(lid)
        return sorted(out)

    def pivot_rows(self, eligible_tiers: list[str], min_score: float, max_hops: int,
                   term_types: list[str]) -> list[sqlite3.Row]:
        tph, yph = ",".join("?" * len(eligible_tiers)), ",".join("?" * len(term_types))
        return list(self.db.execute(
            f"""SELECT t.term_type, t.term_value, l.lead_id, l.score, l.topic_id, l.hop
                FROM lead_terms t JOIN leads l ON l.lead_id = t.lead_id
                WHERE l.tier IN ({tph}) AND l.score >= ? AND l.hop < ? AND t.term_type IN ({yph})
                ORDER BY l.score DESC, l.lead_id, t.term_type, t.term_value""",
            (*eligible_tiers, min_score, max_hops, *term_types)))

    def issued_pivot_terms(self) -> set[tuple[str, str]]:
        return {(r[0], r[1].casefold()) for r in self.db.execute("SELECT term_type, term_value FROM pivots")}

    # --------------------------------------------------------------- replay

    def iter_ledger(self) -> Iterator[dict[str, Any]]:
        if self.dry_run:
            yield from self.dry_events
            return
        if not self.jsonl_path.exists():
            return
        with self.jsonl_path.open("r", encoding="utf-8") as fh:
            for n, line in enumerate(fh, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError as exc:
                    # A torn final line (crash mid-write) is reported, never silently skipped.
                    raise ValueError(f"corrupt ledger line {n} in {self.jsonl_path}") from exc

    def rebuild_index(self) -> int:
        """Rebuild the SQLite index purely from the JSONL ledger.

        The new index is built in a temporary file next to the old one and swapped in only
        when every event has applied, so a failure (a corrupt line, an unknown event) leaves
        the old index exactly as it was."""
        if self.dry_run:
            fresh = sqlite3.connect(":memory:")
        else:
            tmp = self.sqlite_path.with_name(f"{self.sqlite_path.name}.rebuild-{os.getpid()}")
            for f in (tmp, Path(f"{tmp}-wal"), Path(f"{tmp}-shm"), Path(f"{tmp}-journal")):
                f.unlink(missing_ok=True)
            fresh = sqlite3.connect(tmp)
        fresh.row_factory = sqlite3.Row
        fresh.executescript(SCHEMA)
        with fresh:
            fresh.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
        old, self.db = self.db, fresh
        n = 0
        try:
            for event in self.iter_ledger():
                with self.db:
                    self._apply(event)
                n += 1
        except BaseException:
            self.db = old
            fresh.close()
            if not self.dry_run:
                tmp.unlink(missing_ok=True)
            raise
        if self.dry_run:
            old.close()
        else:
            fresh.close()
            old.close()
            try:
                os.replace(tmp, self.sqlite_path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                self.db = self._connect()  # the old index is still in place: keep using it
                raise
            for f in (Path(f"{self.sqlite_path}-wal"), Path(f"{self.sqlite_path}-shm")):
                f.unlink(missing_ok=True)  # the old index's WAL must never be applied to the new file
            self.db = self._connect()
        self.schema_version_on_file = SCHEMA_VERSION
        return n

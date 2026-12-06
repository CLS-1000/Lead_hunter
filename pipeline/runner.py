"""Orchestration: collect -> extract -> store (append-only) -> score -> (pivot)."""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from pathlib import Path
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from collectors.search_client import PermanentSearchError, SearchClient, TransientSearchError
from collectors.query_compiler import QueryCompiler, build_compiler
from collectors.source_adapters import SearchAdapter, build_adapter
from pipeline.canonical import short_id
from pipeline.config import build_watchlist_queries, resolve_path, topic_by_id
from pipeline.extract import extract_lead
from pipeline.models import Extracted, Lead, Query, RawRecord
from pipeline.score import score_lead
from pipeline.curate import curate_all
from pipeline.store import Store

log = logging.getLogger("lead_hunter")


@dataclass
class RunStats:
    queries: int = 0
    query_errors: int = 0
    raw_hits: int = 0
    new_leads: int = 0
    repeat_leads: int = 0
    rescored: int = 0
    pivots: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__ | {"pivots": len(self.pivots)}


class Runner:
    def __init__(self, cfg: dict[str, Any], store: Store, client: SearchClient, *, now: datetime | None = None,
                 compiler: QueryCompiler | None = None):
        self.cfg, self.store, self.client = cfg, store, client
        self.compiler = compiler or build_compiler(cfg)
        self.now = (now or datetime.now(UTC)).replace(microsecond=0)
        self.now_iso = self.now.isoformat()
        base = "run_" + self.now.strftime("%Y%m%dT%H%M%SZ") + "_" + short_id(self.now_iso, cfg.get("_config_hash", ""), n=6)
        store.acquire()  # hold the ledger lock before reserving the ID: no other process can take it
        self.run_id = unique_run_id(store, base)
        self.search_adapter = SearchAdapter(client)

    # ------------------------------------------------------------------ modes

    def run(self, mode: str, top_pivots: int = 5, *, rescore_all: bool = False) -> RunStats:
        stats = RunStats()
        with record_failure(self.store, self.run_id):
            self.store.append("run_started", {"mode": mode, "started_at": self.now_iso,
                                               "config_hash": self.cfg.get("_config_hash")}, self.run_id)
            return self._run(mode, top_pivots, stats, rescore_all)

    def _run(self, mode: str, top_pivots: int, stats: RunStats, rescore_all: bool) -> RunStats:
        if rescore_all and mode != "report-only":
            raise ValueError("rescore_all is for report-only runs")
        if mode == "watchlist":
            self._collect(build_watchlist_queries(self.cfg, self.now), stats)
            self._collect_sources(stats)
        elif mode == "pivot":
            queries = self.plan_pivots(top_pivots)
            for q in queries:
                self.store.append("pivot_issued", {
                    "query_id": q.query_id, "term_type": q.angle.removeprefix("pivot_"), "term_value": q.term,
                    "parent_lead_id": q.parent_lead_id, "topic_id": q.topic_id, "hop": q.hop, "query_text": q.text}, self.run_id)
                stats.pivots.append({"query_id": q.query_id, "term": q.term, "parent_lead_id": q.parent_lead_id})
            self._collect(queries, stats)
        elif mode != "report-only":
            raise ValueError(f"unknown mode {mode!r}")
        if rescore_all:
            stats.rescored += self.rescore_all()
        # the content decisions behind a brief are made here and stored, never by the report
        curate_all(self.store, {w["id"]: w.get("topic") or w["id"] for w in self.cfg.get("watchlist", [])},
                   self.run_id)
        self.store.append("run_finished", {"finished_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
                                            "stats": stats.as_dict(),
                                            "search": {"dropped": self.client.stats.get("dropped", {}),
                                                       "rate_limit": self.client.stats.get("rate_limit", {})}},
                          self.run_id)
        return stats

    # ------------------------------------------------------------- collection

    def _collect(self, queries: list[Query], stats: RunStats) -> None:
        records: list[RawRecord] = []
        for base in queries:
            for q in self.compiler.compile(base):
                stats.queries += 1
                try:
                    records += self.search_adapter.fetch(q, fetched_at=self.now_iso)
                except (TransientSearchError, PermanentSearchError) as exc:
                    stats.query_errors += 1
                    log.warning("query %s [%s] failed: %s", q.query_id, q.engine or "raw", exc)
        self._ingest(records, stats)

    def _collect_sources(self, stats: RunStats) -> None:
        records: list[RawRecord] = []
        for src in self.cfg.get("sources", []) or []:
            if not src.get("enabled", True):
                continue
            kwargs = {k: v for k, v in src.items() if k not in {"adapter", "query_id", "topic_id", "enabled"}}
            for key in ("path", "data_dir"):
                if key in kwargs:
                    kwargs[key] = resolve_path(self.cfg, str(Path(str(kwargs[key])).expanduser()))
            if src["adapter"] == "threat_signal":
                kwargs["watchlist"] = self.cfg.get("watchlist", [])
            adapter = build_adapter(src["adapter"], **kwargs)
            q = Query(query_id=src["query_id"], topic_id=src.get("topic_id", ""), angle=f"source_{src['adapter']}", text="")
            stats.queries += 1
            try:
                records += adapter.fetch(q, fetched_at=self.now_iso)
            except Exception as exc:  # adapters are user-pluggable; one bad source shouldn't sink the run
                stats.query_errors += 1
                log.warning("source %s failed: %s", src["query_id"], exc)
        self._ingest(records, stats)

    def _ingest(self, records: list[RawRecord], stats: RunStats) -> None:
        touched: list[str] = []
        for rec in records:
            topic = topic_by_id(self.cfg, rec.topic_id)
            lead = extract_lead(rec, topic, self.cfg)
            stats.raw_hits += 1
            if self.store.observe(rec, lead, self.run_id):
                stats.new_leads += 1
            else:
                stats.repeat_leads += 1
            if lead.lead_id not in touched:
                touched.append(lead.lead_id)
        # Rescore touched leads plus anything sharing an identifier with them
        # (a new corroborating source can promote an older lead).
        for lid in dict.fromkeys(touched + self.store.leads_sharing_identifiers(touched)):
            if self.rescore(lid):
                stats.rescored += 1

    def rescore_all(self) -> int:
        """Rescore every lead at this run's "now" (report-only --rescore). Recency changes with
        time, and a lead is otherwise rescored only when a run touches it. Investigation topics
        come from the index, so their leads are judged against their own topic, never the empty
        topic an unknown ID would give. Only changed scores are written (lead_scored)."""
        topics = {r[0]: json.loads(r[1]) for r in self.store.db.execute(
            "SELECT inv_id, topic_def FROM investigations")}
        cfg = self.cfg
        known = {t["id"] for t in cfg.get("watchlist", [])}
        self.cfg = {**cfg, "watchlist": [*cfg.get("watchlist", []),
                                         *(t for tid, t in sorted(topics.items()) if tid not in known)]}
        try:
            ids = [r[0] for r in self.store.db.execute("SELECT lead_id FROM leads ORDER BY rowid")]
            return sum(self.rescore(lid) for lid in ids)
        finally:
            self.cfg = cfg

    def rescore(self, lead_id: str) -> bool:
        row = self.store.get_lead(lead_id)
        lead = lead_from_row(row)
        result = score_lead(lead, self.store.scoring_context(lead_id), topic_by_id(self.cfg, lead.topic_id),
                            self.cfg, self.now)
        return self.store.record_score(lead_id, result, self.run_id, self.now_iso)

    # ---------------------------------------------------------------- pivots

    def plan_pivots(self, top_n: int) -> list[Query]:
        p = self.cfg.get("pivot", {})
        types: list[str] = p.get("term_types", ["identifier", "entity", "domain"])
        rows = self.store.pivot_rows(p.get("eligible_tiers", ["tier_1_verified", "tier_2_unverified"]),
                                     float(p.get("min_parent_score", 50)), int(p.get("max_hops", 1)), types)
        issued = self.store.issued_pivot_terms()

        agg: dict[tuple[str, str], dict[str, Any]] = defaultdict(lambda: {"total": 0.0, "best": None})
        for r in rows:
            key = (r["term_type"], r["term_value"])
            topic = topic_by_id(self.cfg, r["topic_id"])
            if self._already_watched(key, topic) or (key[0], key[1].casefold()) in issued:
                continue
            a = agg[key]
            a["total"] += r["score"]
            if a["best"] is None:  # rows arrive score DESC, lead_id ASC -> first is best parent
                a["best"] = dict(r)

        ranked = sorted(agg.items(), key=lambda kv: (types.index(kv[0][0]), -kv[1]["total"], kv[0][1]))
        queries = []
        for (ttype, value), a in ranked[:top_n]:
            parent = a["best"]
            topic = topic_by_id(self.cfg, parent["topic_id"])
            if ttype == "domain":
                anchor = (topic.get("entities") or [value])[0]
                text = f'site:{value} "{anchor}"'
            else:
                text = f'"{value}"'
            queries.append(Query(
                query_id=f"{parent['topic_id']}:pivot_{ttype}:{short_id(ttype, value, n=8)}",
                topic_id=parent["topic_id"], angle=f"pivot_{ttype}", text=text, term=value,
                parent_lead_id=parent["lead_id"], hop=int(parent["hop"]) + 1,
            ))
        return queries

    @staticmethod
    def _already_watched(key: tuple[str, str], topic: dict[str, Any]) -> bool:
        ttype, value = key
        v = value.casefold()
        if ttype == "domain":
            return v in {d.casefold() for d in topic.get("target_domains", [])} or v == "local-file"
        return v in {x.casefold() for x in (*topic.get("entities", []), *topic.get("identifiers", []))}


@contextmanager
def record_failure(store: Store, run_id: str):
    """A run that raises leaves a run_failed event (with the error) before the error goes on,
    so the ledger never holds a run that started and silently never ended."""
    try:
        yield
    except BaseException as exc:
        msg = "interrupted" if isinstance(exc, KeyboardInterrupt) else f"{type(exc).__name__}: {exc}"
        try:
            store.append("run_failed", {"failed_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
                                        "error": msg[:500]}, run_id)
        except Exception:  # the ledger itself may be what failed; the original error matters more
            log.warning("could not record run_failed for %s", run_id)
        raise


def unique_run_id(store: Store, base: str) -> str:
    """`base` unless a run with that ID is already on file; then `base-r2`, `base-r3`, ...

    The base ID comes from "now" and the config hash, so two runs pinned to the same --now
    (a replay-only run defaults to the recorded time) would otherwise share one run ID and
    write the same event IDs into the ledger. A first run keeps the plain base ID."""
    taken = {r[0] for r in store.db.execute(
        "SELECT run_id FROM runs WHERE run_id = ? OR run_id LIKE ?", (base, base + "-r%"))}
    taken |= {r for r in store.ledger_run_ids() if r == base or r.startswith(base + "-r")}  # the ledger rules
    if base not in taken:
        return base
    n = 2
    while f"{base}-r{n}" in taken:
        n += 1
    return f"{base}-r{n}"


def lead_from_row(row: Any) -> Lead:
    return Lead(
        lead_id=row["lead_id"], canonical_hash=row["canonical_hash"], normalized_url=row["normalized_url"],
        content_hash=row["content_hash"], domain=row["domain"], title=row["title"], snippet=row["snippet"],
        published_at=row["published_at"], topic_id=row["topic_id"], query_id=json.loads(row["query_ids"])[0],
        raw_hash="", fetched_at=row["first_seen_at"], extracted=Extracted.from_dict(json.loads(row["extracted"])),
        parent_lead_id=row["parent_lead_id"], hop=row["hop"],
        source_meta=json.loads(row["source_meta"] or "{}"),
    )

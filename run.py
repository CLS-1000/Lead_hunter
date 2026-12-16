"""lead_hunter CLI.

    uv run run.py --mode watchlist
    uv run run.py --mode pivot --top-pivots 5
    uv run run.py --mode report-only --json
    uv run run.py --mode watchlist --dry-run
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime

from collectors.search_cache import AmbiguousReplayTime, SearchCacheMiss, replay_now
from collectors.search_client import SearchClient
from pipeline.config import build_watchlist_queries, load_config, resolve_path
from pipeline.investigate import Investigation, topic_from_text
from pipeline.runner import Runner
from pipeline.ledger_check import format_report, verify_ledger
from pipeline.store import LedgerLocked, LedgerTorn, Store
from report.export_stix import export_bundle
from report.render_brief import build_brief, build_web, collect, render_markdown, write_report


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="lead_hunter", description="Deterministic lead collection, scoring and pivoting.")
    p.add_argument("--config", default="config/queries.yaml")
    p.add_argument("--mode", choices=["watchlist", "pivot", "investigate", "report-only"], default="watchlist")
    p.add_argument("--topic", help="investigate mode: the topic to investigate, in plain words")
    p.add_argument("--pick-leads", type=int, help="investigate: leads followed after round 1 (default 4)")
    p.add_argument("--clues-per-lead", type=int, help="investigate: clues taken from each picked lead (default 3)")
    p.add_argument("--pick-clues", type=int, help="investigate: clues that get the two search paths (default 3)")
    p.add_argument("--top-pivots", type=int, default=5, metavar="N", help="pivot terms to expand in pivot mode")
    p.add_argument("--dry-run", action="store_true",
                   help="run in memory against a copy of the index; write nothing (prints the brief)")
    p.add_argument("--json", action="store_true", help="also write a JSON summary next to the Markdown brief")
    p.add_argument("--no-report", action="store_true", help="skip writing the brief after a run")
    p.add_argument("--export-stix", metavar="PATH",
                   help="after the run, write tier 1/2 leads as a STIX 2.1 bundle for threat-signal-console")
    p.add_argument("--title", default="Lead Ledger", help="edition title printed under the brief masthead")
    p.add_argument("--check-search", nargs="?", const="Oregon Legislature", metavar="QUERY",
                   help="send one test query to the configured search backend and exit")
    p.add_argument("--backend", help="override search.backend for this run (fixture, searxng, http)")
    p.add_argument("--search-cache", metavar="DIR",
                   help="store every search response in DIR (one JSON file per request) and serve repeats from it")
    p.add_argument("--search-cache-mode", choices=["record", "replay-only"], default="record",
                   help="record (default): cache hit if present, else live + save. "
                        "replay-only: never go live; a missing entry stops the run with an error")
    p.add_argument("--rebuild-index", action="store_true", help="rebuild SQLite from the JSONL ledger, then exit")
    p.add_argument("--verify-ledger", action="store_true",
                   help="read-only: check the ledger's lines, hash chain and event IDs, and that the index "
                        "matches it; exit 0 OK, 2 WARN, 1 FAIL")
    p.add_argument("--rescore", action="store_true",
                   help="report-only: rescore every lead at --now (or now) before writing the brief")
    p.add_argument("--now", help="ISO timestamp to use as 'now' (reproducible scoring)")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="%(levelname)s %(message)s")
    cfg = load_config(args.config)
    if args.backend:
        cfg.setdefault("search", {})["backend"] = args.backend
    if args.search_cache:
        cfg.setdefault("search", {})["cache"] = {"dir": args.search_cache, "mode": args.search_cache_mode}
    elif args.search_cache_mode != "record":
        print("--search-cache-mode needs --search-cache DIR", file=sys.stderr)
        return 2
    if args.rescore and args.mode != "report-only":
        print("--rescore works with --mode report-only", file=sys.stderr)
        return 2
    try:
        return _main(args, cfg)
    except SearchCacheMiss as exc:
        print(f"search cache miss: {exc}", file=sys.stderr)
        return 3
    except (LedgerLocked, LedgerTorn) as exc:
        print(str(exc), file=sys.stderr)
        return 4


def _main(args: argparse.Namespace, cfg: dict) -> int:
    if args.check_search:
        return check_search(cfg, args.check_search)
    if args.verify_ledger:  # read-only: needs no search cache, no "now"
        st = cfg.get("storage", {})
        jsonl = resolve_path(cfg, st.get("jsonl_path", "data/ledger.jsonl"))
        report = verify_ledger(jsonl, resolve_path(cfg, st.get("sqlite_path", "data/index.sqlite")))
        print(format_report(report, jsonl))
        return {"OK": 0, "WARN": 2}.get(report["status"], 1)
    cache_cfg = cfg.get("search", {}).get("cache") or {}
    if not args.now and cache_cfg.get("mode") == "replay-only":
        # The query text carries dates (after:YYYY-MM-DD) and recency uses "now": a replay at
        # today's date would send different requests than the run it replays.
        try:
            args.now = replay_now(resolve_path(cfg, str(cache_cfg["dir"])))
        except AmbiguousReplayTime as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"replay-only: --now defaults to the recorded run time {args.now}")
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    if cache_cfg:
        cache_cfg["run_now"] = now.replace(microsecond=0).isoformat()
    st = cfg.get("storage", {})
    store = Store(resolve_path(cfg, st.get("jsonl_path", "data/ledger.jsonl")),
                  resolve_path(cfg, st.get("sqlite_path", "data/index.sqlite")), dry_run=args.dry_run)

    with store:
        if args.rebuild_index:
            store.acquire()  # no run may write while the index is swapped
            n = store.rebuild_index()
            print(f"rebuilt index from {n} ledger events -> {store.counts()}")
            return 0
        if not store.schema_is_current():
            print(f"the index at {store.sqlite_path} has schema version {store.schema_version_on_file}; this code "
                  f"needs a rebuild: uv run run.py --rebuild-index", file=sys.stderr)
            return 2

        if args.dry_run and args.mode == "watchlist":
            qs = build_watchlist_queries(cfg, now)
            print(f"[dry-run] {len(qs)} watchlist queries:")
            for q in qs:
                print(f"  {q.query_id:<34} {q.text}")

        topic_id = None
        if args.mode == "investigate" or (args.mode == "report-only" and args.topic):
            if not args.topic:
                print("investigate mode needs --topic \"...\"", file=sys.stderr)
                return 2
            topic_id = topic_from_text(args.topic, cfg)["id"]
            if args.title == "Lead Ledger":
                args.title = f"Investigation: {args.topic}"
        if args.mode == "investigate":
            inv = Investigation(cfg, store, SearchClient.from_config(cfg), args.topic, now=now,
                                pick_leads=args.pick_leads, clues_per_lead=args.clues_per_lead,
                                pick_clues=args.pick_clues)
            if cfg.get("search", {}).get("backend", "fixture") != "fixture":
                print_request_plan(inv.request_plan())
            ist = inv.run()
            print(f"{ist.run_id} [investigate] {ist.inv_id} " + json.dumps(ist.as_dict()))
            print_dropped(inv.runner.client)
            print_rate_limit(inv.runner.client)
            if inv.runner.client.cache is not None:
                print(f"  search cache {inv.runner.client.cache.dir}: " + json.dumps(inv.runner.client.cache.stats))
            for p in ist.picked_leads:
                print(f"  lead  {p['title'][:70]!r}  ({p['reason']})")
            for c in ist.picked_clues:
                print(f"  clue  {c['term']!r}  ({c['reason']})")
            for p in ist.paths:
                print(f"  path  {p['path']:<13} {p['text']}")
            cfg = inv.cfg  # brief needs the ad hoc topic
        runner = Runner(cfg, store, SearchClient.from_config(cfg), now=now)
        stats = (runner.run(args.mode, top_pivots=args.top_pivots, rescore_all=args.rescore)
                 if args.mode != "investigate" else None)
        if args.rescore:
            print(f"{runner.run_id} [report-only] rescored at {runner.now_iso}: {stats.rescored} lead(s) changed")
        if args.mode not in ("report-only", "investigate"):
            print(f"{runner.run_id} [{args.mode}] " + json.dumps(stats.as_dict()))
            print_dropped(runner.client)
            print_rate_limit(runner.client)
            for pv in stats.pivots:
                print(f"  pivot {pv['term']!r} <- {pv['parent_lead_id']} ({pv['query_id']})")

        topic_names = {w["id"]: w.get("topic") or w["id"] for w in cfg.get("watchlist", [])}
        if args.dry_run:
            print("\n[dry-run] nothing written. Brief preview:\n")
            print(render_markdown(build_brief(collect(store, topic_id=topic_id, topic_names=topic_names), now=now.replace(microsecond=0),
                                              title=args.title, web=build_web(store, topic_id) if topic_id else None)))
            return 0
        if not args.no_report:
            paths = write_report(store, resolve_path(cfg, st.get("reports_dir", "reports")),
                                 json_summary=args.json, stamp=now.replace(microsecond=0).isoformat(),
                                 title=args.title, topic_id=topic_id, topic_names=topic_names)
            for kind, path in paths.items():
                print(f"{kind}: {path}")
        if args.export_stix:
            out = resolve_path(cfg, args.export_stix)
            print(f"stix: {out} " + json.dumps(export_bundle(store, out)))
    return 0


def print_dropped(client: SearchClient) -> None:
    """Results dropped because they can't carry provenance, per engine. A broken engine shows here."""
    labels = {"no_host": "no host in URL", "no_url": "no URL"}
    for reason, per in sorted(client.stats.get("dropped", {}).items()):
        detail = ", ".join(f"{eng} {n}" for eng, n in sorted(per.items(), key=lambda kv: (-kv[1], kv[0])))
        print(f"  search dropped {sum(per.values())} result(s), {labels.get(reason, reason)}: {detail}")


def print_request_plan(p: dict) -> None:
    """Cost warning before a live investigate run."""
    print(f"request plan ({p['backend']}): round 1: {p['round1']} queries, {p['round1_cached']} answered by the "
          f"cache, {p['round1_live']} live")
    print(f"  rounds 2-3: at most {p['clues_max']} clue + {p['paths_max']} path queries; the cache answers any "
          f"already recorded (which ones depends on round 1)")
    if p["replay_only"]:
        print("  replay-only: nothing goes live; a request missing from the cache stops the run")
    else:
        print(f"  at most {p['live_max']} live requests in all, plus up to {p['max_retries']} retries each")


def print_rate_limit(client: SearchClient) -> None:
    """The rate-limit headers of the last live response (x-ratelimit-*, Retry-After). Never the key."""
    rl = client.stats.get("rate_limit")
    if rl:
        parts = " | ".join(f"{k.removeprefix('x-ratelimit-')} {v}" for k, v in rl.items())
        print(f"  rate limit ({client.backend.name}, last live response): {parts}")


def check_search(cfg: dict, text: str, site_suffix: str = ".gov") -> int:
    """Live health check, never through the search cache: the phrase in quotes, then the phrase
    + site:<suffix>. Prints per-engine health and OK / DEGRADED / FAIL (exit 0 / 2 / 1)."""
    import collectors.engine_health as eh
    from collectors.search_client import PermanentSearchError, TransientSearchError, normalize_results
    from pipeline.models import Query

    name = cfg.get("search", {}).get("backend", "fixture")
    live_cfg = {**cfg, "search": {k: v for k, v in cfg.get("search", {}).items() if k != "cache"}}
    # brave is metered: no retries, so the check costs at most 2 requests
    client = SearchClient.from_config(live_cfg, max_retries=0 if name == "brave" else 1)
    b = client.backend
    plain_q = Query(query_id="check", topic_id="check", angle="entity", text=f'"{text}"')
    op_q = Query(query_id="check_site", topic_id="check", angle="entity", text=f'"{text}" site:{site_suffix}')
    bodies, results, requested = [], [], []
    try:
        for q in (plain_q, op_q):
            if all(hasattr(b, m) for m in ("request_for", "execute", "results_from")):
                req = b.request_for(q)
                requested = [e for e in str(req["params"].get("engines", "")).split(",") if e]
                body = client._with_retries(lambda req=req: b.execute(req))
                bodies.append(body if isinstance(body, dict) else {"results": body})
                results.append(normalize_results(b.results_from(body), client.max_results, {"source": "live"},
                                                 client.stats["dropped"]))
            else:  # a custom backend without the request/response split: no per-engine detail
                results.append(client.search(q))
                bodies.append({"results": []})
    except (PermanentSearchError, TransientSearchError) as exc:
        print(f"[{name}] FAIL: {exc}")
        if "refused" in str(exc).lower():
            print("  Nothing is listening there. For SearXNG: cd deploy/searxng && docker compose up -d")
        return 1

    print(f"[{name}] {len(results[0])} usable result(s) for {plain_q.text}, "
          f"{len(results[1])} for {op_q.text}")
    for r in results[0][:5]:
        print(f"  {r.rank:>2}. {r.title[:80]}\n      {r.url}  ({r.published_at or 'no date'})")
    print_dropped(client)
    print_rate_limit(client)
    if name == "brave":
        health = {"brave": eh.brave_health(site_suffix, bodies[0], bodies[1])}
    else:
        health = eh.engine_health(requested, text, site_suffix, bodies[0], bodies[1])
    print("\nengine health:")
    print(eh.format_health(health))
    notes = eh.quota_notes(name, client.stats.get("rate_limit") or {})
    for note in notes:
        print(f"\nQUOTA: {note}")
    status, why = eh.verdict(health)
    print(f"\n{status}: {why}")
    return {"OK": 0, "DEGRADED": 2}.get(status, 1)


if __name__ == "__main__":
    sys.exit(main())

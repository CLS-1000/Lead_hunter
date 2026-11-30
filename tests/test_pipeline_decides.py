"""Design rule: the pipeline decides content; the brief only explains it.

report/ may format, order and lay out stored results, never decide what counts. Every count and
every lead in a brief must match a query against the index (scripts/verify_brief.py)."""

import re
from pathlib import Path

from collectors.search_client import SearchClient
from pipeline.models import TIER_3
from report.render_brief import build_brief, build_web, collect, render_html, render_markdown
from scripts.verify_brief import verify
from tests.conftest import NOW, ROOT
from tests.test_investigate import run_inv
from tests.test_session_names_status import TwoSessionsBackend

CONTENT_RULES = ("is_generic_term(", "only_topic_words(", "is_state_fragment(", "is_junk_title(",
                 "status_key(", "display_title(", "_merge_bill_forms", "compatible(", "parse_bill(",
                 "norm_title(", "top_pivots(")


def _brief(store, inv):
    return build_brief(collect(store, topic_id=inv.inv_id), now=NOW, web=build_web(store, inv.inv_id))


def test_report_holds_no_content_rules():
    for f in (ROOT / "report").glob("*.py"):
        src = f.read_text(encoding="utf-8")
        for rule in CONTENT_RULES:
            assert rule not in src, f"{f.name} decides content: {rule}"


def test_curation_is_stored_in_the_index_and_survives_a_rebuild(cfg, store, client):
    inv, _ = run_inv(cfg, store, client)
    q = "SELECT * FROM topic_leads WHERE topic_id=? ORDER BY rank"
    leads = [tuple(r) for r in store.db.execute(q, (inv.inv_id,))]
    shown = [tuple(r) for r in store.db.execute("SELECT * FROM lead_display ORDER BY lead_id")]
    assert leads and shown
    store.rebuild_index()
    assert [tuple(r) for r in store.db.execute(q, (inv.inv_id,))] == leads
    assert [tuple(r) for r in store.db.execute("SELECT * FROM lead_display ORDER BY lead_id")] == shown


def test_brief_follows_the_stored_order_it_does_not_rank_itself(cfg, store, client):
    inv, _ = run_inv(cfg, store, client)
    rows = list(store.db.execute("SELECT term FROM topic_leads WHERE topic_id=? ORDER BY rank", (inv.inv_id,)))
    assert len(rows) >= 2
    first, second = rows[0][0], rows[1][0]
    with store.db:  # a stored decision changes: the brief must follow it
        store.db.execute("UPDATE topic_leads SET rank = -rank WHERE topic_id=? AND term IN (?,?)",
                         (inv.inv_id, first, second))
        store.db.execute("UPDATE topic_leads SET rank = rank - 1000 WHERE topic_id=? AND term=?", (inv.inv_id, second))
    terms = [ld["term_id"] for ld in _brief(store, inv)["leads"]]
    assert terms.index(second) < terms.index(first)


def test_every_count_and_lead_matches_the_index(cfg, store, client):
    inv, _ = run_inv(cfg, store, client)
    assert verify(store, _brief(store, inv), inv.inv_id) == []


def test_hb2052_session_case_matches_the_index(cfg, store):
    client = SearchClient(TwoSessionsBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    inv, _ = run_inv(cfg, store, client, topic="Oregon Zeta Registry", clues_per_lead=10)
    brief = _brief(store, inv)
    assert verify(store, brief, inv.inv_id) == []
    terms = [ld["term_id"] for ld in brief["leads"]]
    assert "OR HB 2052 (2023)" in terms and "OR HB 2052" in terms      # 2025 on a discarded page: no fold


def test_rescored_brief_says_so_and_marks_trail_items_now_discarded(cfg, store, client):
    from pipeline.curate import curate_all
    inv, st = run_inv(cfg, store, client)
    picked = st.picked_leads[0]["lead_id"]
    store.append("lead_scored", {"lead_id": picked, "score": 10.0, "tier": TIER_3, "reasons": ["low_score<40"],
                                 "breakdown": {}, "verified_by": None, "scored_at": NOW.isoformat()}, "rescore")
    curate_all(store, {}, "rescore")
    store.append("ledger_rescored", {"code_commit": "abc1234", "rescored_at": "2026-11-23T10:00:00+00:00",
                                     "source": "data_x/ledger.jsonl"}, "rescore")
    brief = _brief(store, inv)
    line = "Scores were re-judged with code abc1234 on 2026-11-23; the trail is from the original run."
    assert line in brief["bottom_line"]
    assert line in render_markdown(brief) and line in render_html(brief)
    trail = [t for _, t in brief["web"]["trail"]]
    assert any("(now discarded)" in t for t in trail)
    assert verify(store, brief, inv.inv_id) == []

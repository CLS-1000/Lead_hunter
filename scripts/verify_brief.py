"""Independent verifier: checks a rendered brief against direct queries on the SQLite index."""

from __future__ import annotations

from typing import Any

from pipeline.models import TIER_1, TIER_2, TIER_3, TIERS


def _one(store, sql: str, args: tuple = ()) -> int:
    return store.db.execute(sql, args).fetchone()[0] or 0


def verify(store, brief: dict[str, Any], topic_id: str | None = None, *, max_per_tier: int = 40) -> list[str]:
    """Return a list of discrepancies between `brief` and independent index queries ([] = clean)."""
    errors: list[str] = []
    where, args = ("WHERE topic_id=?", (topic_id,)) if topic_id else ("", ())

    # 1. Verify bottom-line ledger counts directly from SQLite
    n_leads = _one(store, f"SELECT COUNT(*) FROM leads {where}", args)
    n_hits = _one(store, f"SELECT COALESCE(SUM(hit_count), 0) FROM leads {where}", args)
    n_raw = (
        _one(store, "SELECT COUNT(DISTINCT e.raw_hash) FROM lead_evidence e JOIN leads l USING(lead_id) WHERE l.topic_id=?", (topic_id,))
        if topic_id else _one(store, "SELECT COUNT(*) FROM raw_records")
    )
    t1 = _one(store, f"SELECT COUNT(*) FROM leads {where} {'AND' if where else 'WHERE'} tier=?", (*args, TIER_1))
    t2 = _one(store, f"SELECT COUNT(*) FROM leads {where} {'AND' if where else 'WHERE'} tier=?", (*args, TIER_2))
    t3 = _one(store, f"SELECT COUNT(*) FROM leads {where} {'AND' if where else 'WHERE'} tier=?", (*args, TIER_3))
    unscored = _one(store, f"SELECT COUNT(*) FROM leads {where} {'AND' if where else 'WHERE'} tier IS NULL", args)

    expected_head = (
        f"The ledger holds {n_leads} canonical leads drawn from {n_hits} raw hits "
        f"({n_raw} distinct payloads). {t1} are verified, {t2} are plausible but "
        f"unverified, and {t3} were discarded."
    )
    bl_text = "\n".join(brief.get("bottom_line") or [])
    if expected_head not in bl_text:
        errors.append(f"bottom_line count mismatch: expected {expected_head!r}")

    if brief.get("unscored", 0) != unscored:
        errors.append(f"unscored mismatch: brief={brief.get('unscored')} index={unscored}")

    # 2. Verify rescore notice if rescores table has entries
    rs = store.db.execute("SELECT code_commit, rescored_at FROM rescores ORDER BY rowid DESC LIMIT 1").fetchone()
    if rs:
        expected_rs = f"Scores were re-judged with code {rs[0]} on {(rs[1] or '')[:10]}; the trail is from the original run."
        if expected_rs not in (brief.get("bottom_line") or []):
            errors.append(f"missing rescore notice: {expected_rs!r}")

    # 3. Verify signals, discarded, and sources against the max_per_tier collected slices
    collected_by_tier: dict[str, list[Any]] = {t: [] for t in TIERS}
    for row in store.iter_leads(topic_id=topic_id):
        if row["tier"] is not None and len(collected_by_tier[row["tier"]]) < max_per_tier:
            collected_by_tier[row["tier"]].append(row)

    exp_signals = len(collected_by_tier[TIER_1]) + len(collected_by_tier[TIER_2])
    exp_discarded = len(collected_by_tier[TIER_3])
    if len(brief.get("signals") or []) != exp_signals:
        errors.append(f"signals count mismatch: brief={len(brief.get('signals') or [])} index={exp_signals}")
    if len(brief.get("discarded") or []) != exp_discarded:
        errors.append(f"discarded count mismatch: brief={len(brief.get('discarded') or [])} index={exp_discarded}")

    # 4. Verify status rows match stored lead_display representatives within the collected usable slice
    collected_usable_ids = {r["lead_id"] for r in collected_by_tier[TIER_1] + collected_by_tier[TIER_2]}
    disp_sql = (
        "SELECT l.lead_id, l.domain, d.display_title, l.tier, l.score, d.group_pages "
        "FROM leads l JOIN lead_display d USING(lead_id) "
        f"WHERE l.tier IN (?,?) AND d.group_rep = 1{' AND l.topic_id=?' if topic_id else ''} "
        "ORDER BY CASE l.tier WHEN ? THEN 0 ELSE 1 END, l.score DESC, l.lead_id ASC"
    )
    expected_status = []
    for row in store.db.execute(disp_sql, (TIER_1, TIER_2, *args, TIER_1)):
        if row["lead_id"] not in collected_usable_ids:
            continue
        lbl = row["display_title"] + (f" ({row['group_pages']} pages)" if row["group_pages"] > 1 else "")
        expected_status.append((row["domain"], lbl, row["tier"], f"{row['score']:.1f}"))
    actual_status = [(r["domain"], r["lead"], r["tier"], r["score"]) for r in (brief.get("status") or [])]
    if actual_status != expected_status:
        errors.append(f"status mismatch: brief={actual_status!r} index={expected_status!r}")

    # 5. Verify leads list matches stored topic_leads order, term_id, status, and carrier counts
    tl_sql = (
        "SELECT term, carriers, pivoted, state_unknown FROM topic_leads"
        + (" WHERE topic_id=?" if topic_id else "")
        + " ORDER BY rank ASC, topic_id ASC, term ASC"
    )
    stored_leads = list(store.db.execute(tl_sql, args))
    brief_leads = brief.get("leads") or []
    if [r["term_id"] for r in brief_leads] != [r["term"] for r in stored_leads]:
        errors.append(
            f"leads order/term mismatch: brief={[r['term_id'] for r in brief_leads]!r} "
            f"index={[r['term'] for r in stored_leads]!r}"
        )
    for b_ld, s_ld in zip(brief_leads, stored_leads):
        exp_status = "already pivoted" if s_ld["pivoted"] else "not yet pivoted"
        if b_ld.get("status") != exp_status:
            errors.append(f"lead {s_ld['term']!r} pivot status mismatch: {b_ld.get('status')!r} != {exp_status!r}")
        if f"appears in {s_ld['carriers']} scored lead(s)" not in b_ld.get("prompt", ""):
            errors.append(f"lead {s_ld['term']!r} carrier count mismatch in prompt")

    # 6. Verify sources count matches distinct URLs of the collected slice
    n_urls = len({r["normalized_url"] for t in TIERS for r in collected_by_tier[t]})
    if len(brief.get("sources") or []) != n_urls:
        errors.append(f"sources count mismatch: brief={len(brief.get('sources') or [])} index={n_urls}")

    # 7. Verify investigation counts in bottom_line if web is present
    if topic_id and brief.get("web"):
        inv = store.db.execute("SELECT topic, runs FROM investigations WHERE inv_id=?", (topic_id,)).fetchone()
        if inv:
            n_clues = _one(store, "SELECT COUNT(*) FROM pivots WHERE topic_id=? AND term_type LIKE 'clue_%'", (topic_id,))
            n_picked_clues = _one(store, "SELECT COUNT(*) FROM picks WHERE inv_id=? AND round='clues'", (topic_id,))
            n_paths = _one(store, "SELECT COUNT(*) FROM pivots WHERE topic_id=? AND term_type LIKE 'path_%'", (topic_id,))
            expected_web_frag = f'The investigation of "{inv["topic"]}" has run {inv["runs"]} time(s):'
            if expected_web_frag not in bl_text:
                errors.append(f"investigation header mismatch: {expected_web_frag!r}")
            if (
                f"searched {n_clues} clues from them, gave {n_picked_clues} of those clues two search paths each ({n_paths} paths)"
                not in bl_text
            ):
                errors.append("investigation clue/path count mismatch in bottom_line")

    return errors

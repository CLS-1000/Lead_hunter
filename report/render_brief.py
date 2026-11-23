"""Render the lead ledger as a Notitia Civica World State Brief.

One structured brief (`build_brief`) feeds two renderers that print the same
text: `render_markdown` and `render_html` (the print layout: pearl paper,
broadsheet serif, three ruled columns, full masthead on page 1, running head
with the section name on every later page). Layout never cuts or rewords text.

Everything here is a deterministic statement of stored facts and rule outcomes.
The optional `Summarizer` hook is the one place an LLM may add prose; it runs
after scoring, its text is labelled as such, and it can't change a score or tier.
"""

from __future__ import annotations

import html
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from pipeline.bills import compatible, parse_bill
from pipeline.canonical import short_id
from pipeline.models import TIER_1, TIER_2, TIER_3, TIERS
from pipeline.store import Store
from report.display import (display_title, fix_glyphs, is_generic_term, is_state_fragment, only_topic_words,
                            status_key, time_limited)
from report.web import build_web, render_svg, trail_lines, web_summary

__all__ = ["build_brief", "build_web", "collect", "render_html", "render_markdown", "write_report"]

VERIFICATION_LABELS = {
    "primary_source": "Primary record",
    "corroboration": "Multiple outlets",
}
SECTION_ORDER = ("Bottom Line", "Status", "Signals", "Discarded", "Leads", "Sources")


class Summarizer(Protocol):
    """Optional post-scoring hook, e.g. an LLM call. Input is scored leads only."""

    def summarize(self, tier: str, leads: list[dict[str, Any]]) -> str: ...


# ------------------------------------------------------------------ data


def collect(store: Store, *, max_per_tier: int = 40, topic_id: str | None = None,
            topic_names: dict[str, str] | None = None) -> dict[str, Any]:
    """`topic_names` maps watchlist topic IDs to their text (config `watchlist[].topic`);
    investigations carry their own topic text in the index."""
    tiers: dict[str, list[dict[str, Any]]] = {t: [] for t in TIERS}
    unscored = 0
    for row in store.iter_leads(topic_id=topic_id):
        if row["tier"] is None:
            unscored += 1
            continue
        if len(tiers[row["tier"]]) >= max_per_tier:
            continue
        ex = json.loads(row["extracted"])
        tiers[row["tier"]].append({
            "lead_id": row["lead_id"], "title": row["title"], "url": row["normalized_url"],
            "domain": row["domain"], "topic_id": row["topic_id"], "score": row["score"], "tier": row["tier"],
            "reasons": json.loads(row["tier_reasons"] or "[]"), "verified_by": row["verified_by"],
            "breakdown": json.loads(row["score_breakdown"] or "{}"), "published_at": row["published_at"],
            "first_seen_at": row["first_seen_at"], "last_seen_at": row["last_seen_at"],
            "hit_count": row["hit_count"], "parent_lead_id": row["parent_lead_id"], "hop": row["hop"],
            "snippet": row["snippet"], "source_meta": json.loads(row["source_meta"] or "{}"),
            "pivots": {
                "identifiers": [v for _, v in ex.get("identifiers", [])],
                "entities": ex.get("entities_candidate", [])[:6],
                "domains": ex.get("domains", []),
            },
            "evidence": [dict(e) for e in store.evidence_for(row["lead_id"])],
        })
    totals = Counter(r["tier"] for r in store.iter_leads(topic_id=topic_id) if r["tier"])
    issued = {v.casefold() for _, v in store.issued_pivot_terms()}
    counts = store.counts()
    if topic_id:
        counts = {"leads": sum(totals.values()) + unscored,
                  "raw_hits": store.db.execute("SELECT COALESCE(SUM(hit_count),0) FROM leads WHERE topic_id=?",
                                               (topic_id,)).fetchone()[0],
                  "raw_records": store.db.execute(
                      "SELECT COUNT(DISTINCT e.raw_hash) FROM lead_evidence e JOIN leads l USING(lead_id) "
                      "WHERE l.topic_id=?", (topic_id,)).fetchone()[0]}
    names = dict(topic_names or {})
    names.update({r["inv_id"]: r["topic"] for r in store.db.execute("SELECT inv_id, topic FROM investigations")})
    # every bill form on every lead (any tier, not capped): session folding must see them all
    bill_forms = {r[0] for r in store.db.execute(
        "SELECT DISTINCT t.term_value FROM lead_terms t JOIN leads l USING(lead_id) WHERE t.term_type='identifier'"
        + (" AND l.topic_id=?" if topic_id else ""), (topic_id,) if topic_id else ())}
    return {"tiers": tiers, "totals": {t: totals.get(t, 0) for t in TIERS}, "unscored": unscored,
            "store": counts, "issued_pivots": sorted(issued), "topic_names": names, "bill_forms": bill_forms}


def _known_parts(bill: str) -> int:
    state, _, session = parse_bill(bill)
    return (state is not None) + (session is not None)


def _merge_bill_forms(weight: Counter[str], carriers: dict[str, list[dict[str, Any]]], kind: dict[str, str],
                      all_forms: set[str] = frozenset()) -> None:
    """'OR HB 2052' and 'HB 2052' fold into 'OR HB 2052 (2023)' when that is the only most specific
    form of the bill seen anywhere: `all_forms` holds every bill form on every lead of the topic,
    discarded ones included. Two sessions (or states) seen: every form stays, nothing guessed."""
    bills = [t for t in weight if kind.get(t) == "identifier" and parse_bill(t)]
    pool = set(bills) | {f for f in all_forms if parse_bill(f)}

    def more_specific(t: str) -> list[str]:
        return [u for u in pool if u != t and compatible(t, u) and _known_parts(u) > _known_parts(t)]

    targets = {}
    for t in bills:
        tops = [u for u in more_specific(t) if not more_specific(u)]
        if len(tops) == 1 and tops[0] in weight:
            targets[t] = tops[0]
    for t, top in targets.items():
        weight[top] += weight.pop(t)
        seen = {c["lead_id"] for c in carriers[top]}
        carriers[top] += [c for c in carriers.pop(t) if c["lead_id"] not in seen and not seen.add(c["lead_id"])]


def top_pivots(data: dict[str, Any], n: int = 8, skip=None) -> list[dict[str, Any]]:
    """Terms carried by tier 1/2 leads, weighted by the scores of the leads carrying them."""
    weight: Counter[str] = Counter()
    carriers: dict[str, list[dict[str, Any]]] = {}
    kind: dict[str, str] = {}
    for t in (TIER_1, TIER_2):
        for ld in data["tiers"][t]:
            for term, w, k in ([(i, 1.0, "identifier") for i in ld["pivots"]["identifiers"]]
                               + [(e, 0.5, "entity") for e in ld["pivots"]["entities"]]):
                weight[term] += ld["score"] * w
                carriers.setdefault(term, []).append(ld)
                kind.setdefault(term, k)
    all_forms = data.get("bill_forms")
    if all_forms is None:  # every lead of every tier, discarded included
        all_forms = {i for t in TIERS for ld in data["tiers"][t] for i in ld["pivots"]["identifiers"]}
    _merge_bill_forms(weight, carriers, kind, set(all_forms))
    ranked = [kv for kv in sorted(weight.items(), key=lambda kv: (-kv[1], kv[0]))
              if not (kind[kv[0]] == "entity" and (is_generic_term(kv[0]) or is_state_fragment(kv[0])
                                                    or (skip and skip(kv[0], carriers[kv[0]]))))][:n]
    return [{"term": t, "weight": round(w, 1), "kind": kind[t], "carriers": carriers[t],
             "pivoted": t.casefold() in data["issued_pivots"]} for t, w in ranked]


def _date(value: str | None) -> str:
    return value[:10] if value else "date unknown"


def verification_level(ld: dict[str, Any]) -> str:
    if ld["tier"] == TIER_1:
        return VERIFICATION_LABELS.get(ld["verified_by"] or "", "Primary record")
    return "Single outlet" if ld["tier"] == TIER_2 else "Unverified"


# ------------------------------------------------------------ the brief


def build_brief(data: dict[str, Any], *, now: datetime, title: str = "Lead Ledger",
                summarizer: Summarizer | None = None, web: dict[str, Any] | None = None) -> dict[str, Any]:
    tot, st = data["totals"], data["store"]
    t1, t2, t3 = data["tiers"][TIER_1], data["tiers"][TIER_2], data["tiers"][TIER_3]
    brief_id = "LH-" + now.strftime("%Y%m%d") + "-" + short_id(
        now.isoformat(), *sorted(ld["lead_id"] + str(ld["score"]) for t in TIERS for ld in data["tiers"][t]), n=6).upper()
    names = data.get("topic_names") or {}

    def topic_text(tid: str) -> str:
        return names.get(tid) or tid

    def headline(ld: dict[str, Any]) -> str:
        return display_title(ld["title"], ld["url"], ld["snippet"], ld["domain"])

    topics = sorted({topic_text(ld["topic_id"]) for t in (TIER_1, TIER_2) for ld in data["tiers"][t]})

    # 1. Bottom line: facts and rule outcomes only.
    bl = [
        f"The ledger holds {st['leads']} canonical leads drawn from {st['raw_hits']} raw hits "
        f"({st['raw_records']} distinct payloads). {tot[TIER_1]} are verified, {tot[TIER_2]} are plausible but "
        f"unverified, and {tot[TIER_3]} were discarded."
    ]
    if t1:
        n_primary = sum(1 for x in t1 if x["verified_by"] == "primary_source")
        bl.append(f"Of the verified leads, {n_primary} rest on a primary record and {len(t1) - n_primary} on "
                  f"corroboration across independent credible outlets.")
    if t2:
        bl.append(f"The {len(t2)} unverified leads each need a primary record or a second credible source "
                  f"before they can be relied on.")
    if topics:
        bl.append("Topics with live leads: " + ", ".join(topics) + ".")
    if web:
        w = web_summary(web)
        rounds = web.get("lead_rounds") or []
        followed = "; ".join(
            f"{'it' if len(rounds) == 1 else f'run {i}'} followed {r['picked']} of {r['usable']} usable leads"
            for i, r in enumerate(rounds, 1)) or "it followed no leads"
        bl.append(
            f"The investigation of \"{web['topic']}\" has run {web['runs']} time(s): {followed} (tier 1 and 2, "
            f"not yet followed when picked). It searched {w['clues']} clues from them, gave {w['picked_clues']} of "
            f"those clues two search paths each ({w['paths']} paths), and reached {w['findings']} further findings; "
            f"{w['crossings']} search(es) came back to something already on the web.")
    bottom = [" ".join(bl)]
    if summarizer and (t1 or t2):
        bottom.append("Machine summary (post-scoring, not verified): " + summarizer.summarize(TIER_1, t1 + t2))

    # 2. Status table.
    status_all = [{"topic": topic_text(ld["topic_id"]), "lead": headline(ld), "domain": ld["domain"], "tier": ld["tier"],
               "score": f"{ld['score']:.1f}", "verification": verification_level(ld), "date": _date(ld["published_at"])}
              for t in (TIER_1, TIER_2) for ld in data["tiers"][t]]

    # Same page title on the same site (case and punctuation aside): one row, the best-scored one.
    status: list[dict[str, Any]] = []
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for r in status_all:
        key = (r["domain"], status_key(r["lead"]))
        if key in by_key:
            by_key[key]["pages"] += 1
            continue
        by_key[key] = r | {"pages": 1}
        status.append(by_key[key])
    for r in status:  # rows come verified first, then by score: the first of each title is its best
        n = r.pop("pages")
        if n > 1:
            r["lead"] += f" ({n} pages)"
    # 3. Signals.
    signals = []
    for ld in t1 + t2:  # layout never cuts text: tier 2 prints in full, only in a more compact style
        meta = ld["source_meta"]
        prov = [f"{ld['url']} ({ld['domain']}), first seen {ld['first_seen_at']}, seen {ld['hit_count']} times"]
        for ev in ld["evidence"][:4]:
            prov.append(f"raw {ev['raw_hash'][:12]} via {ev['query_id']} ({ev.get('adapter')}) at {ev['fetched_at']}")
        if meta.get("origin") == "threat_signal":
            prov.append(f"threat-signal-console: {meta.get('source_name')} (tier {meta.get('source_tier')}), "
                        f"signal {meta.get('tsc_signal_id')} {meta.get('tsc_state')} / {meta.get('tsc_reason')}")
        if ld["parent_lead_id"]:
            prov.append(f"pivoted from {ld['parent_lead_id']} (hop {ld['hop']})")
        counter = []
        if meta.get("analyst_call"):
            counter.append(f"Analyst call upstream: {meta['analyst_call']}.")
        if ld["tier"] == TIER_2:
            counter.append("No primary record or independent corroboration on file yet.")
        b = ld["breakdown"]
        signals.append({
            "tier": ld["tier"],
            "headline": headline(ld),
            "what": (f"{_date(ld['published_at'])}: {fix_glyphs(ld['snippet'])}" if ld["snippet"]
                     else _date(ld["published_at"])),
            "provenance": prov,
            "verification": f"{verification_level(ld)}. Rule outcome: {'; '.join(ld['reasons'])}.",
            "score": (f"Score {ld['score']:.1f} = credibility {b.get('credibility', 0)} + density {b.get('density', 0)}"
                      f" + novelty {b.get('novelty', 0)} + recency/velocity {b.get('recency_velocity', 0)}."),
            "counter": " ".join(counter) or "None recorded.",
        })

    # 4. Discarded.
    discarded = [f"{ld['score']:.1f} · {headline(ld)} ({ld['domain']}): {'; '.join(ld['reasons'])}" for ld in t3]

    # 5. Leads as paste-ready research prompts.
    leads = []
    def topic_words_only(term: str, carriers: list[dict[str, Any]]) -> bool:
        return only_topic_words(term, topic_text(carriers[0]["topic_id"]))

    # generic names ('Business Services') and the topic's own words ('Data Broker') are left out
    for p in top_pivots(data, skip=topic_words_only):
        carriers = sorted(p["carriers"], key=lambda x: -x["score"])
        topic = topic_text(carriers[0]["topic_id"])
        scope = (f"Scope: reporting dated on or after {_date(min(c['first_seen_at'] for c in carriers))}. "
                 if time_limited(topic) else "Scope: any date; the topic names no time window. ")
        seen_on = sorted({c["domain"] for c in carriers})
        best = carriers[0]
        confirm = ("an official record (NVD, a CISA KEV entry or the vendor's own advisory) naming it"
                   if p["kind"] == "identifier" and p["term"].upper().startswith(("CVE", "GHSA"))
                   else "a primary record (the official docket, bill page or filing) naming it"
                   if p["kind"] == "identifier"
                   else "a primary source that names it in connection with this topic")
        bill = parse_bill(p["term"]) if p["kind"] == "identifier" else None
        unknown_state = bool(bill and bill[0] is None)
        state_note = (f"State unknown: first confirm which state's {p['term']} this is. "
                      if unknown_state else "")
        leads.append({
            "term": p["term"] + (" (state unknown)" if unknown_state else ""),
            "status": "already pivoted" if p["pivoted"] else "not yet pivoted",
            "prompt": (
                f"Research \"{p['term']}\" in connection with \"{topic}\". {state_note}{scope}"
                f"It currently appears in {len(carriers)} scored lead(s) on {', '.join(seen_on)}; the strongest is "
                f"\"{headline(best)}\" ({best['url']}). Check: the primary source for this term, any filings or "
                f"advisories that name it, and coverage from outlets not listed here. Confirmed if {confirm} is found "
                f"and matches the details above. Ruled out if the primary source contradicts them or the term only "
                f"appears in copies of one original article. Report each finding with its URL and date."
            ),
        })

    # 6. Sources.
    sources: dict[str, dict[str, Any]] = {}
    for t in TIERS:
        for ld in data["tiers"][t]:
            sources.setdefault(ld["url"], {"title": headline(ld), "domain": ld["domain"],
                                           "date": _date(ld["published_at"]), "url": ld["url"], "tier": t})
    web_block = None
    if web:
        web_block = {"svg": render_svg(web), "trail": trail_lines(web), "summary": web_summary(web)}
    return {
        "web": web_block,
        "title": title,
        "edition": now.strftime("%B %-d, %Y"),
        "as_of": now.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "brief_id": brief_id,
        "bottom_line": bottom,
        "status": status,
        "signals": signals,
        "discarded": discarded,
        "leads": leads,
        "sources": sorted(sources.values(), key=lambda s: (s["domain"], s["title"])),
        "unscored": data["unscored"],
    }


# -------------------------------------------------------------- markdown


def _by_topic(rows: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    """Status rows grouped by topic, in first-seen order, so each topic prints once."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        groups.setdefault(r["topic"], []).append(r)
    return list(groups.items())


def render_markdown(brief: dict[str, Any]) -> str:
    out = ["# NOTITIA CIVICA NEWSROOM", "## WORLD STATE BRIEF", "",
           f"**{brief['edition']}** · As of {brief['as_of']} · Brief ID {brief['brief_id']}", "",
           f"### {brief['title']}", "", "## BOTTOM LINE", "", *[p + "\n" for p in brief["bottom_line"]],
           "## STATUS", ""]
    if brief["status"]:
        for topic, rows in _by_topic(brief["status"]):
            out += [f"Topic: {topic}", "", "| Lead | Tier | Score | Verification | Date |", "|---|---|---|---|---|"]
            out += [f"| {r['lead'].replace('|', '/')} | {r['tier']} | {r['score']} | {r['verification']} | {r['date']} |"
                    for r in rows]
            out.append("")
    else:
        out.append("No verified or unverified leads.")
    if brief.get("web"):
        out += ["", "## WEB OF POSSIBILITIES", "",
                "Topic → leads → clues → two search paths per followed clue → findings. "
                "The HTML brief draws this as a diagram.", ""]
        out += [f"{'  ' * d}- {txt}" for d, txt in brief["web"]["trail"]]
    out += ["", "## SIGNALS", ""]
    first_t2 = next((i for i, x in enumerate(brief["signals"]) if x.get("tier") != TIER_1), None)
    for i, s in enumerate(brief["signals"]):
        if i == first_t2:
            out += ["**Unverified (tier 2).**", ""]
        out += [f"### {s['headline']}", "", f"**What happened.** {s['what']}", "", "**Evidence and provenance.**",
                *[f"- {p}" for p in s["provenance"]], "", f"**Verification level.** {s['verification']} {s['score']}", "",
                f"**Counter-evidence or resolution.** {s['counter']}", ""]
    if not brief["signals"]:
        out += ["None.", ""]
    out += ["## DISCARDED", "", *([f"- {d}" for d in brief["discarded"]] or ["None."]), "", "## LEADS", ""]
    for i, ld in enumerate(brief["leads"], 1):
        out += [f"**{i}. {ld['term']}** ({ld['status']})", "", "```", ld["prompt"], "```", ""]
    if not brief["leads"]:
        out += ["None.", ""]
    out += ["## SOURCES", "", *[f"- {s['title']}, {s['domain']}, {s['date']}. {s['url']}" for s in brief["sources"]]]
    if brief["unscored"]:
        out += ["", f"{brief['unscored']} lead(s) stored but not yet scored."]
    return "\n".join(out).rstrip() + "\n"


# ------------------------------------------------------------------ html

CSS = """
@page { size: letter; margin: 0.6in 0.55in; background: #F7F4EC; }
html, body { background: #F7F4EC; color: #1C1A17; }
body { margin: 0; font-family: "Libre Caslon Text", "Old Standard TT", Georgia, "Times New Roman", serif;
       font-size: 10.5pt; line-height: 1.42; -webkit-print-color-adjust: exact; print-color-adjust: exact; }
.sheet { max-width: 8.5in; margin: 0 auto; padding: 0.4in 0.45in; }
.masthead { text-align: center; padding-bottom: 6pt; border-bottom: 3px double #1C1A17; margin-bottom: 10pt; }
.masthead .brand { display: flex; align-items: center; justify-content: center; gap: 12pt; }
.masthead .brand svg { flex: none; width: 48px; height: 48px; }
.masthead .names { text-align: center; }
.masthead .org { font-size: 26pt; letter-spacing: 0.16em; font-weight: 700; margin: 0; }
.masthead .pub { font-size: 13pt; letter-spacing: 0.32em; margin: 2pt 0 4pt; }
.masthead .line { font-size: 9pt; letter-spacing: 0.06em; font-variant: small-caps; }
.edition-title { text-align: center; font-size: 17pt; font-weight: 700; margin: 4pt 0 10pt; }
table.section { width: 100%; border-collapse: collapse; }
table.section > thead td { padding: 0 0 4pt; }
.runhead { font-size: 8pt; letter-spacing: 0.14em; text-transform: uppercase; border-bottom: 1px solid #1C1A17;
           padding-bottom: 3pt; margin-bottom: 8pt; text-align: center; }
table.section.first > thead { display: none; }
h2 { break-after: avoid; page-break-after: avoid;
     font-variant: small-caps; letter-spacing: 0.1em; font-size: 13pt; margin: 6pt 0 8pt; padding-top: 5pt;
     border-top: 1px solid #1C1A17; display: inline-block; min-width: 1.4in; }
.cols { column-count: 3; column-gap: 0.22in; column-rule: 0.5px solid #8a8478; text-align: justify; hyphens: auto;
        overflow-wrap: anywhere; }
.cols p, .cols li, .signal, .lead, .cols .row { break-inside: avoid; page-break-inside: avoid; }
.cols p { margin: 0 0 6pt; }
.signal { margin: 0 0 10pt; padding-bottom: 6pt; border-bottom: 0.5px solid #b9b2a4; }
.signal h3 { font-size: 11.5pt; line-height: 1.25; margin: 0 0 4pt; text-align: left;
             break-after: avoid; page-break-after: avoid; }
.vline { text-align: left; overflow-wrap: anywhere; hyphens: manual; }
.label { font-variant: small-caps; font-weight: 700; letter-spacing: 0.04em; }
.signal ul { margin: 2pt 0 4pt 12pt; padding: 0; font-size: 9pt; text-align: left; word-break: break-word; }
.lead { margin: 0 0 9pt; }
.lead pre { white-space: pre-wrap; font-family: inherit; font-size: 9.5pt; margin: 3pt 0 0; padding: 5pt 6pt;
            border-left: 2px solid #1C1A17; background: rgba(28,26,23,0.035); text-align: left;
            overflow-wrap: anywhere; max-width: 100%; box-sizing: border-box; }
table.status { width: 100%; border-collapse: collapse; font-size: 9pt; margin-bottom: 6pt; }
table.status th { font-variant: small-caps; text-align: left; border-bottom: 1px solid #1C1A17; padding: 3pt 4pt; }
table.status td { border-bottom: 0.5px solid #b9b2a4; padding: 3pt 4pt; vertical-align: top; text-align: left; }
table.status tr { break-inside: avoid; page-break-inside: avoid; }
.sources { font-size: 9pt; text-align: left; word-break: break-word; }
.sources p { margin: 0 0 4pt; }
.later { break-before: page; page-break-before: always; }
table.section.flow { margin-top: 10pt; }
.runmask { position: relative; height: 31pt; margin: -31pt -3pt 0; background: #F7F4EC; z-index: 1; }
.topicline { font-variant: small-caps; font-weight: 700; letter-spacing: 0.04em; margin: 0 0 3pt;
              break-after: avoid; page-break-after: avoid; }
.t2-head { margin: 0 0 5pt; padding-bottom: 2pt; border-bottom: 1px solid #1C1A17; break-after: avoid;
            page-break-after: avoid; }
.signal.t2 { font-size: 9pt; line-height: 1.32; margin: 0 0 7pt; padding-bottom: 4pt; }
.signal.t2 h3 { font-size: 10pt; margin: 0 0 2pt; }
.signal.t2 p { margin: 0 0 3pt; }
.signal.t2 ul { font-size: 8pt; margin: 1pt 0 2pt 10pt; }
.webfig { margin: 0 0 8pt; break-inside: avoid; page-break-inside: avoid; }
.webfig svg { width: 100%; height: auto; max-height: 7.6in; font-family: inherit; fill: #1C1A17; }
.webnote { font-style: italic; font-size: 9.5pt; margin: 0 0 4pt; }
.trailcols { font-size: 9pt; text-align: left; }
.trail { margin: 0 0 3pt; break-inside: avoid; page-break-inside: avoid; }
.trail.d0 { font-weight: 700; } .trail.d1 { padding-left: 0; font-weight: 700; }
.trail.d2 { padding-left: 10pt; } .trail.d3 { padding-left: 20pt; } .trail.d4 { padding-left: 30pt; }
.trail.d5 { padding-left: 40pt; }
footer { margin-top: 12pt; font-size: 8pt; text-align: center; border-top: 1px solid #1C1A17; padding-top: 4pt; }
@media screen and (max-width: 900px) { .cols { column-count: 2; } }
@media screen and (max-width: 560px) { .cols { column-count: 2; column-gap: 0.15in; } }
@media print { .sheet { padding: 0; max-width: none; } }
"""


# Masthead mark: a static globe in ink (the brief has no accent colour). Circle r=72, two
# latitude lines and the equator, meridian ellipses rx 24 and 50, a centre meridian, and an
# orbit tilted -20 degrees with its satellite dot fixed on it. No script, no animation, and no
# external references (inline SVG in HTML needs no xmlns URL).
INK = "#1C1A17"
GLOBE_SVG = (
    '<svg viewBox="-96 -96 192 192" width="48" height="48" role="img" aria-label="Globe">'
    f'<g fill="none" stroke="{INK}" stroke-width="3">'
    '<line x1="-72" y1="0" x2="72" y2="0"/>'
    '<line x1="-62.35" y1="-36" x2="62.35" y2="-36"/><line x1="-62.35" y1="36" x2="62.35" y2="36"/>'
    '<ellipse cx="0" cy="0" rx="24" ry="72"/><ellipse cx="0" cy="0" rx="50" ry="72"/>'
    '<line x1="0" y1="-72" x2="0" y2="72"/>'
    '<circle cx="0" cy="0" r="72" stroke-width="5"/></g>'
    f'<g transform="rotate(-20)"><ellipse cx="0" cy="0" rx="90" ry="26" fill="none" stroke="{INK}" '
    f'stroke-width="3.5"/><circle cx="57.85" cy="-19.92" r="7" fill="{INK}"/></g></svg>'
)


def _e(s: Any) -> str:
    return html.escape(str(s), quote=True)


def _section(name: str, body: str, *, first: bool = False, flow: bool = False) -> str:
    # The <thead> repeats at the top of every printed page the section spans,
    # giving each page a running head with its own section name. A `flow` section
    # follows the previous one on the same page: its first running head (inline, mid-page)
    # is covered by a paper-coloured mask, so only the repeats on later pages show.
    cls = "section first" if first else "section flow" if flow else "section later"
    mask = '<div class="runmask"></div>' if flow else ""
    return (f'<table class="{cls}"><thead><tr><td><div class="runhead">Notitia Civica Newsroom · '
            f'World State Brief · {_e(name)}</div></td></tr></thead><tbody><tr><td>'
            f'{mask}<h2>{_e(name)}</h2>{body}</td></tr></tbody></table>')


def render_html(brief: dict[str, Any]) -> str:
    parts = []
    bottom = "".join(f"<p>{_e(p)}</p>" for p in brief["bottom_line"])
    if brief["status"]:
        status = ""
        for topic, group in _by_topic(brief["status"]):
            rows = "".join(
                f"<tr><td>{_e(r['lead'])}</td><td>{_e(r['tier'])}</td><td>{_e(r['score'])}</td>"
                f"<td>{_e(r['verification'])}</td><td>{_e(r['date'])}</td></tr>" for r in group)
            status += (f'<p class="topicline">Topic: {_e(topic)}</p><table class="status"><thead><tr><th>Lead</th>'
                       f'<th>Tier</th><th>Score</th><th>Verification</th><th>Date</th></tr></thead>'
                       f'<tbody>{rows}</tbody></table>')
    else:
        status = "<p>No verified or unverified leads.</p>"
    parts.append(_section("Bottom Line", f'<div class="cols">{bottom}</div>', first=True))
    parts.append(_section("Status", status, flow=True))
    if brief.get("web"):
        trail = "".join(f'<p class="trail d{min(d, 5)}">{_e(t)}</p>' for d, t in brief["web"]["trail"])
        parts.append(_section(
            "Web of Possibilities",
            '<p class="webnote">Topic → leads → clues → two search paths per followed clue → findings.</p>'
            f'<figure class="webfig">{brief["web"]["svg"]}</figure><h2>The Trail</h2>'
            f'<div class="cols trailcols">{trail}</div>'))

    def card(sg: dict[str, Any], lead_in: str = "") -> str:
        cls = "t1" if sg["tier"] == TIER_1 else "t2"
        return (f'<div class="signal {cls}">{lead_in}<h3>{_e(sg["headline"])}</h3>'
                f'<p><span class="label">What happened.</span> {_e(sg["what"])}</p>'
                f'<p><span class="label">Evidence and provenance.</span></p><ul>'
                + "".join(f"<li>{_e(x)}</li>" for x in sg["provenance"]) + "</ul>"
                f'<p class="vline"><span class="label">Verification level.</span> {_e(sg["verification"])} '
                f'{_e(sg["score"])}</p>'
                f'<p><span class="label">Counter-evidence or resolution.</span> {_e(sg["counter"])}</p></div>')

    t1_cards = "".join(card(sg) for sg in brief["signals"] if sg["tier"] == TIER_1)
    # The tier-2 heading opens the first tier-2 card, which can't be split, so the two always
    # move together (break-after: avoid alone doesn't hold in a column flow).
    t2 = [sg for sg in brief["signals"] if sg["tier"] != TIER_1]
    t2_cards = "".join(card(sg, '<p class="label t2-head">Unverified (tier 2).</p>' if i == 0 else "")
                       for i, sg in enumerate(t2))
    body = f'<div class="cols">{t1_cards}</div>' if t1_cards else ""
    if t2_cards:
        body += f'<div class="cols">{t2_cards}</div>'
    parts.append(_section("Signals", body or "<p>None.</p>"))

    disc = "".join(f'<p style="text-align:left">{_e(d)}</p>' for d in brief["discarded"]) or "<p>None.</p>"
    leads = "".join(
        f'<div class="lead"><p style="text-align:left"><span class="label">{i}. {_e(ld["term"])}</span> ({_e(ld["status"])})</p>'
        f'<pre>{_e(ld["prompt"])}</pre></div>' for i, ld in enumerate(brief["leads"], 1)) or "<p>None.</p>"
    parts.append(_section("Discarded", f'<div class="cols">{disc}</div>'))
    parts.append(_section("Leads", f'<div class="cols">{leads}</div>'))

    src = "".join(f"<p>{_e(s['title'])}, {_e(s['domain'])}, {_e(s['date'])}. {_e(s['url'])}</p>" for s in brief["sources"])
    unscored = f"<p>{brief['unscored']} lead(s) stored but not yet scored.</p>" if brief["unscored"] else ""
    parts.append(_section("Sources", f'<div class="cols sources">{src}{unscored}</div>'))

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>World State Brief · {_e(brief['brief_id'])}</title><style>{CSS}</style></head>
<body><div class="sheet">
<header class="masthead"><div class="brand">{GLOBE_SVG}<div class="names"><p class="org">NOTITIA CIVICA NEWSROOM</p>
<p class="pub">WORLD STATE BRIEF</p></div></div>
<p class="line">{_e(brief['edition'])} · As of {_e(brief['as_of'])} · Brief ID {_e(brief['brief_id'])}</p></header>
<p class="edition-title">{_e(brief['title'])}</p>
{''.join(parts)}
<footer>Generated by lead_hunter from stored, rule-scored records. Verification levels are rule outcomes; nothing here was written by a model.</footer>
</div></body></html>
"""


# ----------------------------------------------------------------- write


def write_report(store: Store, reports_dir: str | Path, *, json_summary: bool = False,
                 summarizer: Summarizer | None = None, stamp: str | None = None,
                 title: str = "Lead Ledger", topic_id: str | None = None,
                 topic_names: dict[str, str] | None = None) -> dict[str, Path]:
    reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.fromisoformat(stamp) if stamp else datetime.now(UTC).replace(microsecond=0)
    web = build_web(store, topic_id) if topic_id else None
    brief = build_brief(collect(store, topic_id=topic_id, topic_names=topic_names), now=now, title=title, summarizer=summarizer, web=web)
    tag = brief["brief_id"]
    paths = {"markdown": reports_dir / f"{tag}.md", "html": reports_dir / f"{tag}.html"}
    paths["markdown"].write_text(render_markdown(brief), encoding="utf-8")
    paths["html"].write_text(render_html(brief), encoding="utf-8")
    if json_summary:
        paths["json"] = reports_dir / f"{tag}.json"
        paths["json"].write_text(json.dumps({k: v for k, v in brief.items() if k != "web"} | {
            "web": web}, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return paths

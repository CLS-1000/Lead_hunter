"""The web of possibilities for one investigation: built from the ledger, drawn as SVG.

Rings, centre outward: topic -> leads -> clues -> paths -> findings, and one more
lead -> clue -> path layer each time the investigation is run again.
Solid dot = tier 1 (verified), open dot = tier 2 (unverified), outer ring = picked
and followed. A dashed line means a search came back to something already on the
web (a finding that was also a round-1 lead): where trails cross.
"""

from __future__ import annotations

import html
import json
import math
import re
from typing import Any

from pipeline.models import TIER_1, TIER_2, TIER_3
from pipeline.store import Store
from report.display import fix_glyphs

USABLE = (TIER_1, TIER_2)
PATH_LABEL = {"path_primary": "official record", "path_corroboration": "independent coverage"}


def _leads_for_query(store: Store, query_id: str) -> list[Any]:
    return list(store.db.execute(
        """SELECT * FROM leads WHERE tier IN (?,?) AND EXISTS
           (SELECT 1 FROM json_each(leads.query_ids) WHERE value = ?) ORDER BY score DESC, lead_id""",
        (*USABLE, query_id)))


def build_web(store: Store, inv_id: str, max_leads: int = 10) -> dict[str, Any] | None:
    inv = store.db.execute("SELECT * FROM investigations WHERE inv_id=?", (inv_id,)).fetchone()
    if inv is None:
        return None
    picks = {(r["round"], r["node"]): r for r in store.db.execute(
        "SELECT * FROM picks WHERE inv_id=? ORDER BY picked_at, rank", (inv_id,))}
    titles = {r[0]: r[1] for r in store.db.execute(
        "SELECT lead_id, display_title FROM lead_display WHERE topic_id=?", (inv_id,))}
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, str]] = []

    def lead_node(row: Any, kind: str) -> str:
        nid = f"lead:{row['lead_id']}"
        if nid not in nodes:
            label = titles.get(row["lead_id"]) or fix_glyphs(row["title"]) or row["normalized_url"]
            nodes[nid] = {"id": nid, "kind": kind, "label": label,
                          "url": row["normalized_url"], "tier": row["tier"], "score": row["score"],
                          "lead_id": row["lead_id"], "picked": None}
        return nid

    nodes["topic"] = {"id": "topic", "kind": "topic", "label": inv["topic"], "picked": None}
    round1 = [r for r in store.iter_leads(topic_id=inv_id) if r["hop"] == 0 and r["tier"] in USABLE]
    round1.sort(key=lambda r: (r["tier"] != TIER_1, -r["score"], r["lead_id"]))
    picked_ids = {node for (rnd, node) in picks if rnd == "leads"}
    shown = [r for r in round1 if r["lead_id"] in picked_ids] + [r for r in round1 if r["lead_id"] not in picked_ids]
    for row in shown[:max_leads]:
        nid = lead_node(row, "lead")
        pk = picks.get(("leads", row["lead_id"]))
        nodes[nid]["picked"] = pk["reason"] if pk else None
        edges.append({"src": "topic", "dst": nid, "kind": "tree"})

    pivots = list(store.db.execute(
        "SELECT * FROM pivots WHERE topic_id=? ORDER BY issued_at, rowid", (inv_id,)))
    clue_by_term: dict[str, str] = {}
    for pv in pivots:  # issue order: a later run's clue can hang off an earlier run's finding
        if pv["term_type"].startswith("clue_"):
            cid = f"clue:{pv['query_id']}"
            pk = picks.get(("clues", pv["query_id"]))
            nodes[cid] = {"id": cid, "kind": "clue", "label": pv["term_value"], "term_type": pv["term_type"][5:],
                          "picked": pk["reason"] if pk else None, "query_id": pv["query_id"]}
            clue_by_term[pv["term_value"].casefold()] = cid
            parent = f"lead:{pv['parent_lead_id']}"
            if parent not in nodes:
                prow = store.get_lead(pv["parent_lead_id"])
                if prow is None:
                    continue
                lead_node(prow, "lead")
                edges.append({"src": "topic", "dst": parent, "kind": "tree"})
            edges.append({"src": parent, "dst": cid, "kind": "tree"})
            for row in _leads_for_query(store, pv["query_id"]):
                _attach_finding(nodes, edges, lead_node, row, cid)
        elif pv["term_type"].startswith("path_"):
            clue = clue_by_term.get(pv["term_value"].casefold())
            if clue is None:
                continue
            pid = f"path:{pv['query_id']}"
            nodes[pid] = {"id": pid, "kind": "path", "label": PATH_LABEL.get(pv["term_type"], pv["term_type"]),
                          "term": pv["term_value"], "picked": None, "query_id": pv["query_id"],
                          "query_text": pv["query_text"] or ""}
            edges.append({"src": clue, "dst": pid, "kind": "tree"})
            for row in _leads_for_query(store, pv["query_id"]):
                _attach_finding(nodes, edges, lead_node, row, pid)

    for (rnd, node), pk in picks.items():  # findings followed in a later run are picked leads too
        if rnd == "leads" and f"lead:{node}" in nodes:
            nodes[f"lead:{node}"]["picked"] = pk["reason"]

    # Per run: how many leads were followed out of how many usable ones, the same numbers the
    # pick reasons state ("#1 of 24 usable leads not yet followed"), not the diagram's node count.
    lead_rounds: dict[str, dict[str, int]] = {}
    for r in store.db.execute("SELECT run_id, reason FROM picks WHERE inv_id=? AND round='leads' "
                              "ORDER BY picked_at, rank", (inv_id,)):
        m = re.search(r"of (\d+) usable leads", r["reason"] or "")
        rd = lead_rounds.setdefault(r["run_id"], {"picked": 0, "usable": 0})
        rd["picked"] += 1
        rd["usable"] = max(rd["usable"], int(m.group(1)) if m else 0)
    return {"inv_id": inv_id, "topic": inv["topic"], "runs": inv["runs"], "nodes": nodes, "edges": edges,
            "lead_rounds": list(lead_rounds.values())}


def _attach_finding(nodes, edges, lead_node, row, parent_id: str) -> None:
    nid = f"lead:{row['lead_id']}"
    existed = nid in nodes
    lead_node(row, "finding")
    if any(e["src"] == parent_id and e["dst"] == nid for e in edges):
        return
    edges.append({"src": parent_id, "dst": nid, "kind": "cross" if existed else "tree"})


# ----------------------------------------------------------------- trail


def trail_lines(web: dict[str, Any]) -> list[tuple[int, str]]:
    """The web as an indented list of (depth, text). Full text, nothing truncated."""
    nodes, children = web["nodes"], {}
    for e in web["edges"]:
        children.setdefault(e["src"], []).append(e)
    out: list[tuple[int, str]] = []
    seen: set[str] = set()

    def describe(n: dict[str, Any], cross: bool) -> str:
        k = n["kind"]
        if k == "topic":
            return f"Topic: {n['label']}"
        if k in ("lead", "finding"):
            mark = "verified" if n["tier"] == TIER_1 else ("discarded" if n["tier"] == TIER_3 else "unverified")
            disc = " (now discarded)" if n["tier"] == TIER_3 else ""
            base = f"{'Lead' if k == 'lead' else 'Finding'}: {n['label']} ({mark}, score {n['score']:.1f}) {n['url']}"
            if cross:
                return f"Crosses back to: {n['label']} ({mark}, score {n['score']:.1f}){disc}"
            tail = f". Picked: {n['picked']}" if n['picked'] else (". Not followed" if k == "lead" else "")
            return base + tail + disc
        if k == "clue":
            follow = f"Picked for two paths: {n['picked']}" if n["picked"] else "Not given paths"
            return f"Clue ({n['term_type']}): {n['label']}. {follow}"
        return f"Path, {n['label']}: searched {n['query_text'] or n['term']}"

    def walk(nid: str, depth: int, cross: bool = False) -> None:
        out.append((depth, describe(nodes[nid], cross)))
        if cross or nid in seen:
            return
        seen.add(nid)
        kids = children.get(nid, [])
        if nodes[nid]["kind"] in ("lead", "finding", "clue", "path"):
            has = [e for e in kids if e["dst"] in nodes]
            if nodes[nid]["kind"] in ("clue", "path") and not has:
                out.append((depth + 1, "No usable results."))
        for e in kids:
            walk(e["dst"], depth + 1, cross=(e["kind"] == "cross"))

    walk("topic", 0)
    return out


# ------------------------------------------------------------------- svg


def _layout(web: dict[str, Any]) -> dict[str, tuple[float, float, float]]:
    tree: dict[str, list[str]] = {}
    for e in web["edges"]:
        if e["kind"] == "tree":
            tree.setdefault(e["src"], []).append(e["dst"])

    def leaves(n: str) -> int:
        kids = tree.get(n, [])
        return max(1, sum(leaves(k) for k in kids))

    pos: dict[str, tuple[float, float, float]] = {"topic": (0.0, 0.0, 0.0)}

    def depth(n: str) -> int:
        return 1 + max((depth(k) for k in tree.get(n, [])), default=0)

    step = 430 / max(1, depth("topic") - 1)  # every ring fits, however far the trail has gone

    def place(n: str, a0: float, a1: float, d: int = 0) -> None:
        kids = tree.get(n, [])
        total = sum(leaves(k) for k in kids) or 1
        a = a0
        for k in kids:
            span = (a1 - a0) * leaves(k) / total
            mid = a + span / 2
            r = step * (d + 1)
            pos[k] = (r * math.cos(mid), r * math.sin(mid) * 0.86, mid)
            place(k, a, a + span, d + 1)
            a += span

    place("topic", -math.pi / 2, 3 * math.pi / 2)
    return pos


def _short(s: str, n: int = 30) -> str:
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


# Print geometry: the figure spans the text width of a letter page (8.5in - 2 x 0.55in = 7.4in),
# so one viewBox unit prints at PRINT_WIDTH_PT / VIEWBOX width points.
VIEWBOX = (-600, -470, 1200, 980)
PRINT_WIDTH_PT = 532.8
LABEL_FONT = 19          # 19 units x 0.444 = 8.4pt in print
MAX_LABELS = 7           # plus the topic in the hub: at most 8 labelled nodes
HUB_R = 72
INK, PAPER = "#1C1A17", "#F7F4EC"


def label_box(x: float, y: float, anchor: str, fs: float, text: str) -> tuple[float, float, float, float]:
    """Conservative box (left, top, right, bottom) for a serif label: 0.55 em per character."""
    w = len(text) * 0.55 * fs
    left = x if anchor == "start" else x - w if anchor == "end" else x - w / 2
    return (left, y - 0.9 * fs, left + w, y + 0.3 * fs)


def _overlaps(a, b) -> bool:
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


def _label_priority(n: dict[str, Any]) -> tuple:
    k = n["kind"]
    return (0 if n.get("picked") and k in ("lead", "finding") else 1 if n.get("picked") and k == "clue"
            else 2 if k == "clue" else 3 if n.get("tier") == TIER_1 else 4 if k != "path" else 5,
            -(n.get("score") or 0), n["id"])


def render_svg(web: dict[str, Any]) -> str:
    nodes, pos = web["nodes"], _layout(web)
    e = html.escape
    vx, vy, vw, vh = VIEWBOX
    parts = [f'<svg class="web" viewBox="{vx} {vy} {vw} {vh}" role="img" '
             f'aria-label="Web of possibilities for {e(web["topic"])}">',
             '<g fill="none" stroke="#8a8478" stroke-width="0.6">']
    rings = sorted({round(math.hypot(x, y / 0.86)) for nid, (x, y, _) in pos.items() if nid != "topic"})
    for r in rings:
        parts.append(f'<ellipse cx="0" cy="0" rx="{r}" ry="{r * 0.86:.1f}" stroke-dasharray="1 4" opacity="0.6"/>')
    for ed in web["edges"]:
        if ed["src"] in pos and ed["dst"] in pos:
            (x1, y1, _), (x2, y2, _) = pos[ed["src"]], pos[ed["dst"]]
            dash = (f' stroke-dasharray="3 4" stroke="{INK}" stroke-width="0.7" opacity="0.35"'
                    if ed["kind"] == "cross" else f' stroke="{INK}" stroke-width="1.1" opacity="0.8"')
            parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}"{dash}/>')
    parts.append("</g>")

    # Shapes: every node is drawn, labelled or not. Each shape is also an obstacle for labels.
    obstacles: list[tuple[float, float, float, float]] = [(-HUB_R, -HUB_R, HUB_R, HUB_R)]
    for nid, n in nodes.items():
        if nid not in pos:
            continue
        x, y, _ = pos[nid]
        k = n["kind"]
        title = e(n["label"] + (f" — {n.get('url', '')}" if n.get("url") else ""))
        parts.append(f'<g class="node"><title>{title}</title>')
        if k == "topic":
            parts.append(f'<circle cx="0" cy="0" r="{HUB_R}" fill="{PAPER}" stroke="{INK}" stroke-width="2"/>'
                         f'<circle cx="0" cy="0" r="{HUB_R - 6}" fill="none" stroke="{INK}" stroke-width="0.7"/>')
            words, lines, cur = n["label"].split(), [], ""
            for w in words:
                if len(cur) + len(w) > 11 and cur:
                    lines.append(cur)
                    cur = w
                else:
                    cur = (cur + " " + w).strip()
            lines = (lines + [cur])[:4]
            y0 = -11 * (len(lines) - 1) + 7
            spans = "".join(f'<tspan x="0" y="{y0 + 22 * i}">{e(_short(ln, 12))}</tspan>' for i, ln in enumerate(lines))
            parts.append(f'<text font-size="{LABEL_FONT + 1}" font-weight="700" text-anchor="middle">{spans}</text></g>')
            continue
        filled = n.get("tier") == TIER_1
        r = 9
        if k in ("lead", "finding"):
            r = 9 if k == "lead" else 7
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{INK if filled else PAPER}" '
                         f'stroke="{INK}" stroke-width="1.2"/>')
        elif k == "clue":
            parts.append(f'<polygon points="{x:.1f},{y - 9:.1f} {x + 9:.1f},{y:.1f} {x:.1f},{y + 9:.1f} '
                         f'{x - 9:.1f},{y:.1f}" fill="{INK if n["picked"] else PAPER}" '
                         f'stroke="{INK}" stroke-width="1.2"/>')
        else:
            r = 5
            parts.append(f'<rect x="{x - 5:.1f}" y="{y - 5:.1f}" width="10" height="10" fill="{PAPER}" '
                         f'stroke="{INK}" stroke-width="1.1"/>')
        if n.get("picked") and k in ("lead", "finding"):
            r = 14
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="14" fill="none" stroke="{INK}" stroke-width="1.1"/>')
        parts.append("</g>")
        obstacles.append((x - r, y - r, x + r, y + r))

    # Labels: the most important nodes first; a label goes in only if it fits the frame and
    # touches no other label or node (shortened if that helps). The Trail lists every node in full.
    legend_top = vy + vh - 2.2 * LABEL_FONT
    frame = (vx + 4, vy + 4, vx + vw - 4, legend_top - 6)
    placed: list[tuple[float, float, float, float]] = []
    labels = []
    for nid, n in sorted(((i, n) for i, n in nodes.items() if i in pos and n["kind"] != "topic"),
                         key=lambda kv: _label_priority(kv[1])):
        if len(labels) >= MAX_LABELS:
            break
        x, y, ang = pos[nid]
        cos, sin = math.cos(ang), math.sin(ang)
        own = [o for o in obstacles if o[0] <= x <= o[2] and o[1] <= y <= o[3]]
        tries = []
        side = "start" if cos >= 0 else "end"
        for anchor in (side, "end" if side == "start" else "start"):
            dx = 18 if anchor == "start" else -18
            tries.append((anchor, x + dx, y + 0.3 * LABEL_FONT))
        tries.append(("middle", x, y + (2.0 * LABEL_FONT if sin > 0 else -1.0 * LABEL_FONT)))
        done = False
        for limit in (28, 20, 14):
            text = _short(n["label"], limit)
            for anchor, tx, ty in tries:
                box = label_box(tx, ty, anchor, LABEL_FONT, text)
                if not (frame[0] <= box[0] and box[2] <= frame[2] and frame[1] <= box[1] and box[3] <= frame[3]):
                    continue
                if any(_overlaps(box, b) for b in placed) or any(
                        _overlaps(box, o) for o in obstacles if o not in own):
                    continue
                style = ' font-style="italic"' if n["kind"] == "path" else (
                    ' font-weight="700"' if n["kind"] == "clue" else "")
                labels.append(f'<text x="{tx:.1f}" y="{ty:.1f}" text-anchor="{anchor}" font-size="{LABEL_FONT}"'
                              f'{style}>{e(text)}</text>')
                placed.append(box)
                done = True
                break
            if done:
                break
    parts.append('<g class="labels">' + "".join(labels) + "</g>")

    # Legend: one line along the bottom, at label size.
    fs, x, ly = LABEL_FONT, vx + 10, vy + vh - 0.9 * LABEL_FONT
    items = [("verified", f'<circle cx="{{x}}" cy="{ly - 6:.1f}" r="6" fill="{INK}"/>'),
             ("unverified", f'<circle cx="{{x}}" cy="{ly - 6:.1f}" r="6" fill="{PAPER}" stroke="{INK}"/>'),
             ("picked lead", f'<circle cx="{{x}}" cy="{ly - 6:.1f}" r="10" fill="none" stroke="{INK}"/>'
                             f'<circle cx="{{x}}" cy="{ly - 6:.1f}" r="5" fill="{INK}"/>'),
             ("clue followed", f'<polygon points="{{x}},{ly - 14:.1f} {{x8}},{ly - 6:.1f} {{x}},{ly + 2:.1f} '
                               f'{{xm8}},{ly - 6:.1f}" fill="{INK}"/>'),
             ("search path", f'<rect x="{{xm5}}" y="{ly - 11:.1f}" width="10" height="10" fill="{PAPER}" '
                             f'stroke="{INK}"/>'),
             ("trail crosses back", f'<line x1="{{xm10}}" y1="{ly - 6:.1f}" x2="{{x10}}" y2="{ly - 6:.1f}" '
                                    f'stroke="{INK}" stroke-dasharray="4 3"/>')]
    leg = []
    for text, icon in items:
        cx = x + 12
        leg.append(icon.format(x=f"{cx:.0f}", x8=f"{cx + 8:.0f}", xm8=f"{cx - 8:.0f}", xm5=f"{cx - 5:.0f}",
                               xm10=f"{cx - 10:.0f}", x10=f"{cx + 10:.0f}"))
        leg.append(f'<text x="{cx + 18:.0f}" y="{ly:.1f}" font-size="{fs}">{e(text)}</text>')
        x = cx + 18 + len(text) * 0.55 * fs + 26
    parts.append('<g class="legend">' + "".join(leg) + "</g>")
    parts.append("</svg>")
    return "".join(parts)


def web_summary(web: dict[str, Any]) -> dict[str, int]:
    n = web["nodes"].values()
    return {
        "leads": sum(1 for x in n if x["kind"] == "lead"),
        "picked_leads": sum(1 for x in n if x["kind"] == "lead" and x["picked"]),
        "clues": sum(1 for x in n if x["kind"] == "clue"),
        "picked_clues": sum(1 for x in n if x["kind"] == "clue" and x["picked"]),
        "paths": sum(1 for x in n if x["kind"] == "path"),
        "findings": sum(1 for x in n if x["kind"] == "finding"),
        "crossings": sum(1 for e in web["edges"] if e["kind"] == "cross"),
    }


def to_json(web: dict[str, Any]) -> str:
    return json.dumps(web, indent=2, ensure_ascii=False, default=str)


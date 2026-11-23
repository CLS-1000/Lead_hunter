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

from pipeline.models import TIER_1, TIER_2
from pipeline.store import Store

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
    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, str]] = []

    def lead_node(row: Any, kind: str) -> str:
        nid = f"lead:{row['lead_id']}"
        if nid not in nodes:
            nodes[nid] = {"id": nid, "kind": kind, "label": row["title"] or row["normalized_url"],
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
            mark = "verified" if n["tier"] == TIER_1 else "unverified"
            base = f"{'Lead' if k == 'lead' else 'Finding'}: {n['label']} ({mark}, score {n['score']:.1f}) {n['url']}"
            if cross:
                return f"Crosses back to: {n['label']} ({mark}, score {n['score']:.1f})"
            return base + (f". Picked: {n['picked']}" if n["picked"] else (". Not followed" if k == "lead" else ""))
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


def render_svg(web: dict[str, Any]) -> str:
    nodes, pos = web["nodes"], _layout(web)
    e = html.escape
    parts = ['<svg class="web" viewBox="-600 -470 1200 980" xmlns="http://www.w3.org/2000/svg" role="img" '
             f'aria-label="Web of possibilities for {e(web["topic"])}">',
             '<g fill="none" stroke="#8a8478" stroke-width="0.6">']
    rings = sorted({round(math.hypot(x, y / 0.86)) for nid, (x, y, _) in pos.items() if nid != "topic"})
    for r in rings:
        parts.append(f'<ellipse cx="0" cy="0" rx="{r}" ry="{r * 0.86:.1f}" stroke-dasharray="1 4" opacity="0.6"/>')
    for ed in web["edges"]:
        if ed["src"] in pos and ed["dst"] in pos:
            (x1, y1, _), (x2, y2, _) = pos[ed["src"]], pos[ed["dst"]]
            dash = (' stroke-dasharray="3 4" stroke="#1C1A17" stroke-width="0.7" opacity="0.35"'
                    if ed["kind"] == "cross" else ' stroke="#1C1A17" stroke-width="1.1" opacity="0.8"')
            parts.append(f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}"{dash}/>')
    parts.append("</g>")
    ink = "#1C1A17"
    for nid, n in nodes.items():
        if nid not in pos:
            continue
        x, y, ang = pos[nid]
        k = n["kind"]
        title = e(n["label"] + (f" — {n.get('url', '')}" if n.get("url") else ""))
        parts.append(f"<g><title>{title}</title>")
        if k == "topic":
            parts.append(f'<circle cx="0" cy="0" r="50" fill="#F7F4EC" stroke="{ink}" stroke-width="2"/>'
                         f'<circle cx="0" cy="0" r="45" fill="none" stroke="{ink}" stroke-width="0.7"/>')
            words, lines, cur = n["label"].split(), [], ""
            for w in words:
                if len(cur) + len(w) > 12 and cur:
                    lines.append(cur)
                    cur = w
                else:
                    cur = (cur + " " + w).strip()
            lines.append(cur)
            lines = lines[:4]
            y0 = -8 * (len(lines) - 1)
            for i, ln in enumerate(lines):
                parts.append(f'<text x="0" y="{y0 + 16 * i + 5}" text-anchor="middle" font-size="14" '
                             f'font-weight="700">{e(ln)}</text>')
            parts.append("</g>")
            continue
        filled = n.get("tier") == TIER_1
        if k in ("lead", "finding"):
            r = 9 if k == "lead" else 7
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" fill="{ink if filled else "#F7F4EC"}" '
                         f'stroke="{ink}" stroke-width="1.2"/>')
        elif k == "clue":
            s = 9
            parts.append(f'<polygon points="{x:.1f},{y - s:.1f} {x + s:.1f},{y:.1f} {x:.1f},{y + s:.1f} '
                         f'{x - s:.1f},{y:.1f}" fill="{"#1C1A17" if n["picked"] else "#F7F4EC"}" '
                         f'stroke="{ink}" stroke-width="1.2"/>')
        else:
            parts.append(f'<rect x="{x - 5:.1f}" y="{y - 5:.1f}" width="10" height="10" fill="#F7F4EC" '
                         f'stroke="{ink}" stroke-width="1.1"/>')
        if n.get("picked") and k in ("lead", "finding"):
            parts.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="14" fill="none" stroke="{ink}" stroke-width="1.1"/>')
        cos = math.cos(ang)
        anchor = "start" if cos > 0.2 else "end" if cos < -0.2 else "middle"
        dx = 16 if anchor == "start" else -16 if anchor == "end" else 0
        dy = 5 if anchor != "middle" else (24 if math.sin(ang) > 0 else -16)
        label = _short(n["label"], 22 if k == "path" else 26)
        style = ' font-style="italic"' if k == "path" else (' font-weight="700"' if k == "clue" else "")
        parts.append(f'<text x="{x + dx:.1f}" y="{y + dy:.1f}" text-anchor="{anchor}" font-size="13"{style}>'
                     f"{e(label)}</text></g>")
    parts.append(
        '<g font-size="13" transform="translate(-590,470) scale(1.25)">'
        f'<circle cx="6" cy="0" r="5" fill="{ink}"/><text x="16" y="4">verified</text>'
        f'<circle cx="86" cy="0" r="5" fill="#F7F4EC" stroke="{ink}"/><text x="96" y="4">unverified</text>'
        f'<circle cx="176" cy="0" r="9" fill="none" stroke="{ink}"/><circle cx="176" cy="0" r="5" fill="{ink}"/>'
        '<text x="190" y="4">picked lead</text>'
        f'<polygon points="276,-6 282,0 276,6 270,0" fill="{ink}"/><text x="288" y="4">clue followed</text>'
        f'<rect x="372" y="-4" width="8" height="8" fill="#F7F4EC" stroke="{ink}"/><text x="386" y="4">search path</text>'
        f'<line x1="462" y1="0" x2="490" y2="0" stroke="{ink}" stroke-dasharray="4 3"/>'
        '<text x="496" y="4">trail crosses back</text></g>')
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

"""The brief is shorter and readable: compact tier-2 rows, no forced page break, left-aligned
text, topic shown once, and a Web of Possibilities whose labels can be read in print."""

import math
import re

from pipeline.models import TIER_1, TIER_2
from report.render_brief import CSS, build_brief, render_html, render_markdown
from report.web import LABEL_FONT, MAX_LABELS, PRINT_WIDTH_PT, VIEWBOX, label_box, render_svg
from tests.conftest import NOW
from tests.test_brief_content import _data, _ld


def _brief():
    lds = [_ld("v1", "Zeta Registry enrolled bill", tier=TIER_1, score=78.0, domain="cisa.gov",
               snippet="The act creates the Zeta Registry."),
           _ld("u1", "Zeta Registry explainer", score=55.0, domain="news.example",
               snippet="A long explainer about Zeta Registry that should not print in full for tier 2."),
           _ld("u2", "Zeta Registry blog", score=48.0, domain="blog.example", snippet="Blog text.")]
    for ld in lds[1:]:
        ld["reasons"] = ["plausible: needs primary confirmation or pivot"]
    return build_brief(_data(lds), now=NOW)


def test_tier2_signals_are_compact_rows_tier1_keeps_the_card():
    b = _brief()
    assert [s["headline"] for s in b["signals"]] == ["Zeta Registry enrolled bill"]
    rows = b["signal_rows"]
    assert [r["headline"] for r in rows] == ["Zeta Registry explainer", "Zeta Registry blog"]
    assert rows[0]["domain"] == "news.example" and rows[0]["score"] == "55.0"
    assert "\n" not in rows[0]["reason"] and "needs primary" in rows[0]["reason"]
    page, md = render_html(b), render_markdown(b)
    assert "should not print in full" not in page and "should not print in full" not in md
    assert page.count('class="signal"') == 1 and page.count('class="srow"') == 2
    for r in rows:
        assert r["headline"] in md and r["reason"] in md


def test_status_follows_the_bottom_line_without_a_page_break():
    page = render_html(_brief())
    status = page[page.index("<h2>Status</h2>") - 400:page.index("<h2>Status</h2>")]
    assert "later" not in status and "break-before" not in status
    assert page.index("<h2>Status</h2>") < page.index('class="section later"')   # still the first section's page


def test_status_keeps_a_running_head_for_its_later_pages():
    page = render_html(_brief())
    assert "World State Brief · Status</div>" in page


def test_body_text_is_left_aligned():
    assert not re.search(r"text-align:\s*justify", CSS)


def test_status_shows_the_topic_once_above_the_table():
    b = _brief()
    page, md = render_html(b), render_markdown(b)
    assert "<th>Topic</th>" not in page and "| Topic |" not in md
    assert page.count("Topic: Zeta Registry") == 1 and md.count("Topic: Zeta Registry") == 1


# --- Web of Possibilities -----------------------------------------------------------------------

def _big_web(n_leads=14, n_findings=30):
    nodes = {"topic": {"id": "topic", "kind": "topic", "label": "Oregon data broker registry", "picked": None}}
    edges = []
    for i in range(n_leads):
        nid = f"lead:{i}"
        nodes[nid] = {"id": nid, "kind": "lead", "label": f"Lead number {i} with a fairly long title text",
                      "tier": TIER_1 if i % 2 else TIER_2, "score": 80 - i, "picked": "#1" if i < 3 else None,
                      "url": f"https://x.gov/{i}"}
        edges.append({"src": "topic", "dst": nid, "kind": "tree"})
    for c in range(2):
        cid = f"clue:{c}"
        nodes[cid] = {"id": cid, "kind": "clue", "label": f"OR HB 20{c}2 (2023)", "picked": "#1", "term_type": "identifier"}
        edges.append({"src": f"lead:{c}", "dst": cid, "kind": "tree"})
        for j in range(n_findings // 2):
            fid = f"lead:f{c}{j}"
            nodes[fid] = {"id": fid, "kind": "finding", "label": f"Finding {c}-{j} on another site entirely",
                          "tier": TIER_2, "score": 50 - j, "picked": None, "url": f"https://y.org/{c}{j}"}
            edges.append({"src": cid, "dst": fid, "kind": "tree"})
    return {"topic": "Oregon data broker registry", "nodes": nodes, "edges": edges}


def _labels(svg):
    body = svg.split('<g class="legend"')[0]
    return [(float(x), float(y), a, float(fs), t) for x, y, a, fs, t in re.findall(
        r'<text x="([-\d.]+)" y="([-\d.]+)" text-anchor="(\w+)" font-size="([\d.]+)"[^>]*>([^<]*)</text>', body)]


def test_web_labels_at_most_eight_nodes_and_still_draws_the_rest():
    web = _big_web()
    svg = render_svg(web)
    assert MAX_LABELS <= 8 and len(_labels(svg)) <= MAX_LABELS
    drawn = svg.count('class="node"')
    assert drawn == len(web["nodes"])   # every node still drawn, labelled or not


def test_web_labels_are_at_least_8pt_in_print():
    scale = PRINT_WIDTH_PT / VIEWBOX[2]
    assert LABEL_FONT * scale >= 8
    for *_, fs, _ in _labels(render_svg(_big_web())):
        assert fs * scale >= 8


def test_web_labels_never_overlap_or_leave_the_frame():
    x0, y0, w, h = VIEWBOX
    boxes = [label_box(x, y, a, fs, t) for x, y, a, fs, t in _labels(render_svg(_big_web()))]
    assert boxes
    for i, (l, t, r, b) in enumerate(boxes):
        assert x0 <= l and r <= x0 + w and y0 <= t and b <= y0 + h, (l, t, r, b)
        for (l2, t2, r2, b2) in boxes[i + 1:]:
            assert r <= l2 or r2 <= l or b <= t2 or b2 <= t, ((l, t, r, b), (l2, t2, r2, b2))


def test_web_and_trail_use_the_display_headline(cfg, store):
    from collectors.search_client import SearchClient
    from report.web import build_web, trail_lines
    from tests.test_investigate import run_inv

    class JunkTitles:
        name = "junk"

        def search(self, query):
            if "zeta registry" not in query.text.casefold():
                return []
            return [{"url": "https://cisa.gov/liz/HB12/Enrolled", "title": "1 2 3 4 5 6 7 8 9 10",
                     "snippet": "Zeta Registry act. More.", "published_at": None},
                    {"url": "https://nvd.nist.gov/z", "title": "Zeta Registry notes",
                     "snippet": "Zeta Registry notes here.", "published_at": None}]

    inv, _ = run_inv(cfg, store, SearchClient(JunkTitles(), rate_limit_per_sec=0, sleep=lambda s: None),
                     topic="Zeta Registry")
    web = build_web(store, inv.inv_id)
    text = " ".join(t for _, t in trail_lines(web)) + render_svg(web)
    assert "1 2 3 4 5 6 7 8 9 10" not in text and "liz/HB12/Enrolled" in text

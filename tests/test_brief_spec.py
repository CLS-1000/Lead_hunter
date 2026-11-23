"""World State Brief spec: justified body text, layout never cuts text, two columns at the narrowest."""

import html as h
import re

from pipeline.models import TIER_1, TIER_2
from report.render_brief import CSS, build_brief, render_html, render_markdown
from tests.conftest import NOW
from tests.test_brief_content import _data, _ld


def _brief():
    lds = [_ld("v1", "Zeta Registry enrolled bill", tier=TIER_1, score=78.0, domain="cisa.gov",
               snippet="The act creates the Zeta Registry."),
           _ld("u1", "Zeta Registry explainer", score=55.0, domain="news.example",
               snippet="A long explainer about Zeta Registry that must print in full for tier 2, every word of it."),
           _ld("u2", "Zeta Registry blog", score=48.0, domain="blog.example", snippet="Blog text, also in full.")]
    for ld in lds[1:]:
        ld["reasons"] = ["plausible: needs primary confirmation or pivot"]
        ld["evidence"] = [{"raw_hash": "ab" * 16, "query_id": "q:entity:1", "adapter": "search",
                           "fetched_at": "2026-11-20T00:00:00+00:00"}]
    return build_brief(_data(lds), now=NOW)


def _rule(selector):
    m = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
    assert m, selector
    return m.group(1)


def test_body_text_is_justified_with_hyphenation_and_a_language():
    cols = _rule(".cols")
    assert re.search(r"text-align:\s*justify", cols) and re.search(r"hyphens:\s*auto", cols)
    assert '<html lang="en">' in render_html(_brief())


def test_justify_is_turned_off_where_it_breaks_things():
    for sel in (".sources", ".lead pre", "table.status td", ".signal ul"):
        assert re.search(r"text-align:\s*left", _rule(sel)), sel


def test_narrow_screens_keep_two_columns():
    assert not re.search(r"column-count:\s*1\b", CSS)
    narrow = re.search(r"@media screen and \(max-width: 560px\)\s*\{(.*?)\}\s*\}", CSS, re.S)
    assert narrow and "column-count: 2" in narrow.group(1)


def test_tier2_signals_print_their_full_text_in_markdown_and_html():
    b = _brief()
    t2 = [s for s in b["signals"] if s["tier"] == TIER_2]
    assert [s["headline"] for s in t2] == ["Zeta Registry explainer", "Zeta Registry blog"]
    md, page = render_markdown(b), h.unescape(render_html(b))
    for s in t2:
        for piece in [s["headline"], s["what"], *s["provenance"], s["verification"], s["score"], s["counter"]]:
            assert piece in md, piece
            assert piece in page, piece
    assert "every word of it" in s["what"] or "every word of it" in t2[0]["what"]
    assert page.count('class="signal t2"') == 2 and page.count('class="signal t1"') == 1

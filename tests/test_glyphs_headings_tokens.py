"""Real broken-ligature code points, headings that stay with their content, long tokens that don't
stretch justified lines."""

import html as h
import re

from pipeline.models import TIER_1, TIER_2
from report.display import fix_glyphs
from report.render_brief import CSS, build_brief, render_html, render_markdown
from tests.conftest import NOW
from tests.test_brief_content import _data, _ld

# From the "Data Broker Registration on eGov" card (dfr.oregon.gov), as stored in the ledger
EGOV = ("Data Broker Registration on eGov · This process takes place on eGov: hƩps://ordcbs.mylicense.com/eGov/ "
        "Have the following informaƟon ready before registering. The Ɵme needed to complete registraƟon varies; "
        "the system Ɵmes out 45 minutes aŌer logging in.")


def test_real_ligature_code_points_are_repaired_and_greek_ones_still_are():
    assert fix_glyphs("informaƟon") == "information"          # U+019F
    assert fix_glyphs("hƩps") == "https"                       # U+01A9
    assert fix_glyphs("registraƟon") == "registration"
    assert fix_glyphs("aŌer") == "after"                       # U+014C
    assert fix_glyphs("informaΘon hΣps") == "information https"  # Greek forms kept


def test_egov_card_prints_repaired_text_in_both_renders():
    ld = _ld("e", "Data Broker Registration on eGov", tier=TIER_2, domain="dfr.oregon.gov", snippet=EGOV)
    b = build_brief(_data([ld]), now=NOW)
    md, page = render_markdown(b), h.unescape(render_html(b))
    for good in ("information ready", "https://ordcbs.mylicense.com", "registration varies", "after logging"):
        assert good in md and good in page, good
    for bad in ("Ɵ", "Ʃ", "Ō"):
        assert bad not in b["signals"][0]["what"]


def _rule(selector):
    m = re.search(r"(?:^|\})\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
    assert m, selector
    return m.group(1)


def test_section_and_tier_headings_never_end_a_page_or_column():
    for sel in ("h2", ".t2-head", ".signal h3", ".topicline"):
        assert re.search(r"break-after:\s*avoid", _rule(sel)), sel


def test_tier2_heading_is_inside_the_first_tier2_card_so_they_cannot_split():
    # break-after: avoid alone doesn't hold in Chromium's column flow (seen in print): the heading
    # must live inside the first card, which is break-inside: avoid.
    ld = [_ld("a", "Verified page", tier=TIER_1), _ld("b", "Unverified page", tier=TIER_2),
          _ld("c", "Second unverified page", tier=TIER_2)]
    page = render_html(build_brief(_data(ld), now=NOW))
    first_t2 = page.index('<div class="signal t2">')
    head = page.index("Unverified (tier 2).")
    assert first_t2 < head < page.index("</h3>", first_t2)
    assert page.count("Unverified (tier 2).") == 1
    assert re.search(r"break-inside:\s*avoid", _rule(".cols p, .cols li, .signal, .lead, .cols .row"))


def test_verification_lines_with_long_tokens_are_left_aligned_and_breakable():
    ld = _ld("v", "Enrolled bill", tier=TIER_1, domain="olis.oregonlegislature.gov")
    ld["reasons"] = ["primary_source:olis.oregonlegislature.gov(cred=1)"]
    page = render_html(build_brief(_data([ld]), now=NOW))
    assert '<p class="vline"><span class="label">Verification level.</span>' in page
    rule = _rule(".vline")
    assert re.search(r"text-align:\s*left", rule) and re.search(r"overflow-wrap:\s*anywhere", rule)

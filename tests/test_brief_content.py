"""The brief says the right things: topic text, honest counts, usable leads, clean headlines."""

import re

import pytest

from pipeline.bills import qualify
from pipeline.extract import DEFAULT_ID_PATTERNS, extract_lead, find_identifiers
from pipeline.investigate import topic_from_text
from pipeline.models import TIER_1, TIER_2, TIER_3
from pipeline.score import ScoringContext, score_lead
from pipeline.curate import display_title, is_generic_term, is_junk_title
from report.display import fix_glyphs, time_limited
from report.render_brief import build_brief, build_web, collect, render_html, render_markdown
from tests.conftest import NOW
from tests.helpers import with_curation, make_record
from tests.test_investigate import run_inv


def _ld(lead_id, title, *, tier=TIER_2, score=60.0, domain="example.org", url=None, snippet="",
        topic_id="inv_zeta_registry", identifiers=(), entities=()):
    return {"lead_id": lead_id, "title": title, "url": url or f"https://{domain}/{lead_id}", "domain": domain,
            "topic_id": topic_id, "score": score, "tier": tier, "reasons": ["primary_source"], "verified_by": None,
            "breakdown": {}, "published_at": None, "first_seen_at": "2026-11-20T00:00:00+00:00",
            "last_seen_at": "2026-11-20T00:00:00+00:00", "hit_count": 1, "parent_lead_id": None, "hop": 0,
            "snippet": snippet, "source_meta": {}, "evidence": [],
            "pivots": {"identifiers": list(identifiers), "entities": list(entities), "domains": [domain]}}


def _data(leads, topics=None):
    tiers = {TIER_1: [], TIER_2: [], TIER_3: []}
    for ld in leads:
        tiers[ld["tier"]].append(ld)
    return with_curation({"tiers": tiers, "totals": {t: len(v) for t, v in tiers.items()}, "unscored": 0,
                          "store": {"leads": len(leads), "raw_hits": len(leads), "raw_records": len(leads)},
                          "issued_pivots": [], "topic_names": topics or {"inv_zeta_registry": "Zeta Registry"}})


# 1. topic text, never the internal ID ------------------------------------------------------------

def test_brief_shows_topic_text_not_topic_id(cfg, store, client):
    inv, _ = run_inv(cfg, store, client)
    brief = build_brief(collect(store, topic_id=inv.inv_id), now=NOW, web=build_web(store, inv.inv_id))
    assert brief["status"] and brief["leads"]
    assert all(r["topic"] == "Acme Gateway" for r in brief["status"])
    for text in [*brief["bottom_line"], *(ld["prompt"] for ld in brief["leads"])]:
        assert "inv_" not in text, text
    # provenance keeps query IDs ("via inv_acme_gateway:clue_domain:…"); the bare topic ID never shows
    for page in (render_markdown(brief), render_html(brief)):
        assert not re.search(r"inv_acme_gateway(?!:)", page)


def test_watchlist_topic_text_comes_from_config(cfg, store, client):
    from pipeline.runner import Runner
    Runner(cfg, store, client, now=NOW).run("watchlist")
    names = {w["id"]: w["topic"] for w in cfg["watchlist"]}
    brief = build_brief(collect(store, topic_names=names), now=NOW)
    assert brief["status"] and {r["topic"] for r in brief["status"]} <= set(names.values())


# 2. bottom line counts match the pick reasons ----------------------------------------------------

def test_bottom_line_counts_match_the_pick_reasons(cfg, store, client):
    inv, st = run_inv(cfg, store, client)
    usable = {int(re.search(r"of (\d+) usable leads", p["reason"]).group(1)) for p in st.picked_leads}
    assert len(usable) == 1
    # the diagram draws only 2 lead nodes; the bottom line must still count every usable lead
    brief = build_brief(collect(store, topic_id=inv.inv_id), now=NOW, web=build_web(store, inv.inv_id, max_leads=2))
    text = " ".join(brief["bottom_line"])
    assert f"followed {len(st.picked_leads)} of {usable.pop()} usable leads" in text


# 3. lead prompts: no run-date scope, no generic-word leads ----------------------------------------

def test_lead_prompt_has_no_run_date_scope_unless_topic_is_time_limited():
    lds = [_ld("a", "Zeta Registry filing", identifiers=["HB 12"]), _ld("b", "Zeta again", identifiers=["HB 12"])]
    brief = build_brief(_data(lds), now=NOW)
    assert brief["leads"] and all("on or after" not in ld["prompt"] for ld in brief["leads"])
    assert all("Scope: any date" in ld["prompt"] for ld in brief["leads"])
    timed = build_brief(_data(lds, {"inv_zeta_registry": "Zeta Registry filings since 2025"}), now=NOW)
    assert all("on or after" in ld["prompt"] for ld in timed["leads"])
    assert time_limited("data broker rules in 2026") and time_limited("breaches last month")
    assert not time_limited("Oregon data broker registry") and not time_limited("motorcycle right to repair")


def test_generic_word_terms_are_not_leads():
    ents = ["Business Services", "Regular Session", "House Committee On Business", "Marlow Systems"]
    lds = [_ld(x, f"Zeta {x}", entities=ents) for x in "ab"]
    terms = [ld["term"] for ld in build_brief(_data(lds), now=NOW)["leads"]]
    assert "Marlow Systems" in terms
    assert not {"Business Services", "Regular Session", "House Committee On Business"} & set(terms)
    assert is_generic_term("Business Services") and is_generic_term("Regular Session")
    assert not is_generic_term("Attorney General Ellen Rosenblum") and not is_generic_term("HB 2052")


# 4. bill numbers without a space -----------------------------------------------------------------

LEGISCAN = ("https://legiscan.com/OR/supplement/HB2052/id/341805",
            "Supplement: OR HB2052 | 2023 | Regular Session | HB 2052 Preliminary SMS | LegiScan")
BILLTRACK = ("https://billtrack50.com/billdetail/1512573", "OR HB2052 | BillTrack50")


def test_bills_without_a_space_normalize_like_spaced_ones():
    for joined, spaced in [("HB2052", "HB 2052"), ("SB619", "SB 619"), ("HB1660", "HB 1660")]:
        assert find_identifiers(f"see {joined} now", DEFAULT_ID_PATTERNS) == \
            find_identifiers(f"see {spaced} now", DEFAULT_ID_PATTERNS) == [("us_state_bill", spaced)]
    for url, title in (LEGISCAN, BILLTRACK):  # the postal code in front of the bill is its state
        assert qualify(["HB 2052"], title, url) == qualify(["HB 2052"], title.replace("HB2052", "HB 2052"), url)
        assert "OR HB 2052" in qualify(["HB 2052"], title, url)


def test_legiscan_and_billtrack_hb2052_pages_are_on_target(cfg):
    topic = topic_from_text("Oregon data broker registry", cfg)
    for url, title in (LEGISCAN, BILLTRACK):
        lead = extract_lead(make_record(url, title=title, snippet="Requires data brokers to register.",
                                        topic_id=topic["id"]), topic, cfg)
        res = score_lead(lead, ScoringContext(extra_terms=("OR HB 2052 (2023)",)), topic, cfg, NOW)
        assert not res.reasons[0].startswith("off_target"), (url, res.reasons)


# 5. junk titles are not headlines ----------------------------------------------------------------

PAGES = "1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29"


def test_junk_titles_fall_back_to_snippet_or_url_path():
    assert is_junk_title(PAGES, "olis.oregonlegislature.gov")
    assert is_junk_title("Oregonlegislature", "olis.oregonlegislature.gov")
    assert is_junk_title("Page 1 of 3", "dfr.oregon.gov")
    assert not is_junk_title("HB 4017 LWVOR Testimony", "olis.oregonlegislature.gov")
    snip = "Relating to registration of data brokers. Be It Enacted by the People."
    assert display_title(PAGES, "https://olis.oregonlegislature.gov/liz/2022R1/Downloads/MeasureDocument/HB4017",
                         snip, "olis.oregonlegislature.gov") == "Relating to registration of data brokers"
    for fragment in ("B-Eng. HB 2052 SECTION 2.", "January 18, 2023 · To: Representative",
                     "peace, health and safety, an emergency is declared."):
        assert display_title(PAGES, "https://olis.oregonlegislature.gov/liz/2023R1/HB2052/B-Engrossed", fragment,
                             "olis.oregonlegislature.gov") == "liz/2023R1/HB2052/B-Engrossed"
    assert display_title("Oregonlegislature", "https://olis.oregonlegislature.gov/liz/2023R1/Measures/HB2052", "",
                         "olis.oregonlegislature.gov") == "liz/2023R1/Measures/HB2052"


def test_junk_titles_never_reach_the_brief_headlines():
    lds = [_ld("a", PAGES, domain="olis.oregonlegislature.gov", snippet="Relating to data brokers. More."),
           _ld("b", "Oregonlegislature", tier=TIER_1, domain="olis.oregonlegislature.gov",
               url="https://olis.oregonlegislature.gov/liz/2023R1/Measures/HB2052")]
    brief = build_brief(_data(lds), now=NOW)
    heads = [s["headline"] for s in brief["signals"]] + [r["lead"] for r in brief["status"]]
    assert PAGES not in heads and "Oregonlegislature" not in heads
    assert "Relating to data brokers" in heads and "liz/2023R1/Measures/HB2052" in heads


# 6. PDF glyph repair, display only ---------------------------------------------------------------

def test_broken_pdf_ligatures_are_repaired_for_display():
    assert fix_glyphs("informaΘon") == "information"
    assert fix_glyphs("hΣps://ordcbs.mylicense.com") == "https://ordcbs.mylicense.com"
    assert fix_glyphs("Respondent¶s website") == "Respondent's website"
    ld = _ld("a", "Registration on eGov", tier=TIER_1,
             snippet="Have the following informaΘon ready. hΣps://x Respondent¶s")
    s = build_brief(_data([ld]), now=NOW)["signals"][0]
    assert "information" in s["what"] and "https://x" in s["what"] and "Respondent's" in s["what"]


def test_glyph_repair_leaves_the_evidence_hash_alone(cfg):
    from pipeline.canonical import evidence_hash
    payload = {"url": "https://x.org/a", "title": "informaΘon", "snippet": "hΣps", "published_at": None}
    before = evidence_hash("search", dict(payload))
    fix_glyphs(payload["title"])
    assert evidence_hash("search", payload) == before
    rec = make_record("https://x.org/a", title="informaΘon", snippet="hΣps")
    assert rec.payload["title"] == "informaΘon"   # stored evidence keeps the bytes as received


# no silent cap ------------------------------------------------------------------------------------

def test_collect_keeps_every_lead_and_counts_match(cfg, store, client):
    """The brief never drops leads for length: what's on file is what's shown and counted."""
    from pipeline.runner import Runner
    Runner(cfg, store, client, now=NOW).run("watchlist")
    data = collect(store)
    on_file = {t: n for t, n in store.db.execute("SELECT tier, COUNT(*) FROM leads WHERE tier IS NOT NULL GROUP BY tier")}
    assert {t: len(v) for t, v in data["tiers"].items() if v} == on_file
    assert not any(data["omitted"].values())


def test_unverified_count_uses_the_full_total():
    leads = [_ld(f"ld_{i:03d}", f"Zeta Registry item {i}") for i in range(45)]
    data = _data(leads) | {"display_map": {}, "curated_leads": [], "summary": {}}
    data["tiers"][TIER_2] = data["tiers"][TIER_2][:5]      # a shortened preview
    data["omitted"] = {TIER_1: 0, TIER_2: 40, TIER_3: 0}
    text = " ".join(build_brief(data, now=NOW)["bottom_line"])
    assert "The 45 unverified leads" in text
    assert "40 unverified lead(s) are on file but not shown" in text


# the brief never curates on its own ----------------------------------------------------------------

def test_brief_refuses_data_without_stored_curation():
    data = _data([])
    data.pop("curated_leads")
    with pytest.raises(ValueError, match="stored curation"):
        build_brief(data, now=NOW)


def test_one_glyph_table():
    import pipeline.curate
    import report.display
    assert report.display.GLYPHS is pipeline.curate.GLYPHS and report.display.fix_glyphs is pipeline.curate.fix_glyphs

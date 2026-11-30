"""Leads that say something, headlines that aren't boilerplate, one Status row per page title."""

from pipeline.models import TIER_1
from pipeline.curate import display_title, is_junk_title
from report.render_brief import build_brief
from tests.conftest import NOW
from tests.test_brief_content import _data, _ld

TOPIC = {"inv_zeta_registry": "Oregon data broker registry"}


def _brief(lds):
    return build_brief(_data(lds, TOPIC), now=NOW)


# 2. a lead made only of the topic's own words ------------------------------------------------------

def test_lead_made_only_of_topic_words_is_dropped():
    lds = [_ld(x, f"Page {x}", entities=["Data Broker", "Data Brokers Registry", "Marlow Systems"]) for x in "ab"]
    terms = [ld["term"] for ld in _brief(lds)["leads"]]
    assert "Marlow Systems" in terms
    assert "Data Broker" not in terms and "Data Brokers Registry" not in terms


# 3. boilerplate titles and long URL-path fallbacks ---------------------------------------------------

def test_boilerplate_titles_are_junk():
    for t in ("COPYRIGHT NOTICE", "Privacy Policy", "Terms of Use", "Page Not Found", "404 Page Not Found"):
        assert is_junk_title(t, "static.nhtsa.gov"), t
    assert not is_junk_title("Copyright Office rules on repair manuals", "copyright.gov")


def test_long_url_path_fallback_is_shortened_to_its_last_meaningful_segment():
    url = "https://olis.oregonlegislature.gov/liz/2022R1/Downloads/MeasureDocument/HB4017/House Amendments to Introduced"
    assert display_title("1 2 3", url, "", "olis.oregonlegislature.gov") == "House Amendments to Introduced"
    url = "https://olis.oregonlegislature.gov/liz/2023R1/Downloads/PublicTestimonyDocument/Testimony/408540000000"
    assert display_title("1 2 3", url, "", "olis.oregonlegislature.gov") == "Testimony"   # skips a bare number
    short = "https://olis.oregonlegislature.gov/liz/2023R1/HB2052/B-Engrossed"
    assert display_title("1 2 3", short, "", "olis.oregonlegislature.gov") == "liz/2023R1/HB2052/B-Engrossed"


def test_copyright_notice_never_heads_a_signal():
    ld = _ld("a", "COPYRIGHT NOTICE", tier=TIER_1, domain="static.nhtsa.gov",
             url="https://static.nhtsa.gov/odi/tsbs/2025/MC-11014521-0001.pdf",
             snippet="Motorcycles that are affected must not be sold until the front brake caliper check.")
    s = _brief([ld])["signals"][0]
    assert s["headline"] == "Motorcycles that are affected must not be sold until the front brake caliper check"


# 4. bill leads with no state -------------------------------------------------------------------------

def test_bill_lead_without_a_state_says_so():
    lds = [_ld(x, f"Page {x}", identifiers=["HB 2475", "MO HB 1660"]) for x in "ab"]
    leads = {ld["term"]: ld for ld in _brief(lds)["leads"]}
    assert "HB 2475 (state unknown)" in leads and "HB 2475" not in leads
    assert "state unknown" in leads["HB 2475 (state unknown)"]["prompt"].casefold()
    assert "MO HB 1660" in leads and "state unknown" not in leads["MO HB 1660"]["prompt"]


# 5. one Status row per page title on a site ----------------------------------------------------------

def test_status_merges_same_title_rows_from_one_domain():
    t = "82nd OREGON LEGISLATIVE ASSEMBLY--2023 Regular Session Enrolled House Bill 2052"
    lds = [_ld("a", t, tier=TIER_1, score=75.9, domain="olis.oregonlegislature.gov"),
           _ld("b", t.lower() + " ", tier=TIER_1, score=74.0, domain="olis.oregonlegislature.gov"),
           _ld("c", t, score=60.0, domain="elsewhere.org"),                   # another site: its own row
           _ld("d", "HB 4017 LWVOR Testimony", tier=TIER_1, domain="olis.oregonlegislature.gov")]
    rows = _brief(lds)["status"]
    olis = [r for r in rows if r["lead"].casefold().startswith("82nd") and r["domain"] == "olis.oregonlegislature.gov"]
    assert len(olis) == 1 and olis[0]["score"] == "75.9" and "2 pages" in olis[0]["lead"]
    assert len([r for r in rows if r["lead"].casefold().startswith("82nd")]) == 2
    assert len(rows) == 3

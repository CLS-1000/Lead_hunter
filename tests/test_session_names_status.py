"""Session folding sees every lead (discarded too); cut-off state names aren't leads;
Status ignores phone numbers when matching titles."""

from collectors.search_client import SearchClient
from pipeline.models import TIER_1, TIER_2, TIER_3
from pipeline.curate import is_state_fragment, status_key
from report.render_brief import build_brief
from tests.conftest import NOW
from tests.test_brief_content import _data, _ld
from tests.test_investigate import run_inv

TOPIC = {"inv_zeta_registry": "Oregon data broker registry"}


# 1. a session seen only on a discarded page still counts -----------------------------------------

def test_leads_do_not_fold_a_plain_bill_when_a_discarded_page_shows_another_session():
    lds = [_ld("a", "Enrolled HB 2052", tier=TIER_1, identifiers=["OR HB 2052 (2023)"]),
           _ld("b", "HB 2052 page", identifiers=["OR HB 2052"]),
           _ld("c", "HB 2052 introduced 2025", tier=TIER_3,
               url="https://olis.oregonlegislature.gov/liz/2025r1/Downloads/MeasureDocument/HB2052/Introduced",
               identifiers=["OR HB 2052 (2025)"])]
    terms = [ld["term"] for ld in build_brief(_data(lds, TOPIC), now=NOW)["leads"]]
    assert "OR HB 2052 (2023)" in terms and "OR HB 2052" in terms      # plain form stays separate
    assert "OR HB 2052 (2025)" not in terms                           # discarded pages aren't leads


def test_leads_still_fold_when_one_session_appears_anywhere():
    lds = [_ld("a", "Enrolled HB 2052", tier=TIER_1, identifiers=["OR HB 2052 (2023)"]),
           _ld("b", "HB 2052 page", identifiers=["OR HB 2052"]),
           _ld("c", "Discarded HB 2052 2023 page", tier=TIER_3, identifiers=["OR HB 2052 (2023)"])]
    terms = [ld["term"] for ld in build_brief(_data(lds, TOPIC), now=NOW)["leads"]]
    assert [t for t in terms if "2052" in t] == ["OR HB 2052 (2023)"]


class TwoSessionsBackend:
    """Usable pages name HB 2052 plain and with 2023; one off-target page names its 2025 session."""
    name = "two-sessions"

    def search(self, query):
        t = query.text.casefold()
        if "zeta registry" not in t or "2052" in t:
            return []
        return [
            {"url": "https://cisa.gov/bare", "title": "Oregon Zeta Registry HB 2052",
             "snippet": "Oregon Zeta Registry: HB 2052 would create it.", "published_at": None},
            {"url": "https://nvd.nist.gov/2023", "title": "Oregon Zeta Registry HB 2052 (2023)",
             "snippet": "Oregon Zeta Registry under HB 2052 (2023).", "published_at": None},
            {"url": "https://olis.oregonlegislature.gov/liz/2025R1/Measures/HB2052", "title": "HB 2052 (2025)",
             "snippet": "Fishing license fees.", "published_at": None},   # off-target: discarded
        ]


def test_clue_dedupe_keeps_the_plain_bill_when_a_discarded_page_shows_another_session(cfg, store):
    client = SearchClient(TwoSessionsBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    inv, st = run_inv(cfg, store, client, topic="Oregon Zeta Registry", clues_per_lead=10)
    tiers = {r["normalized_url"]: r["tier"] for r in store.iter_leads(topic_id=inv.inv_id)}
    assert any("2025" in u and t == TIER_3 for u, t in tiers.items())
    assert sorted(c["term"] for c in st.clues if "2052" in c["term"]) == ["OR HB 2052", "OR HB 2052 (2023)"]


# 2. cut-off state names ------------------------------------------------------------------------

def test_state_name_plus_one_generic_word_is_not_a_lead():
    assert is_state_fragment("Oregon Secretary") and is_state_fragment("Oregon Department")
    assert is_state_fragment("New York Department")
    for keep in ("Oregon Governor Tina Kotek", "Attorney General Ellen Rosenblum", "Oregon Ducks", "Oregon"):
        assert not is_state_fragment(keep), keep
    lds = [_ld(x, f"Page {x}", entities=["Oregon Secretary", "Oregon Department", "Marlow Systems"]) for x in "ab"]
    terms = [ld["term"] for ld in build_brief(_data(lds, TOPIC), now=NOW)["leads"]]
    assert "Marlow Systems" in terms and not {"Oregon Secretary", "Oregon Department"} & set(terms)


# 3. Status: phone numbers and trailing punctuation don't make a different title -------------------

DOJ_A = "Oregon Department of Justice | 1162 Court Street NE, Salem, OR 97301 | 503-378-6002 |…"
DOJ_B = "Oregon Department of Justice 1162 Court Street NE, Salem, OR 97301 (503)"


def test_status_key_ignores_phone_numbers_and_trailing_punctuation():
    assert status_key(DOJ_A) == status_key(DOJ_B)
    assert status_key("HB 4017 Testimony") != status_key("HB 2052 Testimony")   # bill numbers still count


def test_status_merges_the_two_oregon_doj_titles():
    lds = [_ld("a", DOJ_A, tier=TIER_1, score=79.9, domain="olis.oregonlegislature.gov"),
           _ld("b", DOJ_B, tier=TIER_1, score=79.4, domain="olis.oregonlegislature.gov"),
           _ld("c", "Other page", tier=TIER_2, domain="olis.oregonlegislature.gov")]
    rows = build_brief(_data(lds, TOPIC), now=NOW)["status"]
    doj = [r for r in rows if r["lead"].startswith("Oregon Department of Justice")]
    assert len(doj) == 1 and doj[0]["score"] == "79.9" and doj[0]["lead"].endswith("(2 pages)")

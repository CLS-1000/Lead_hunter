"""Bill identifiers: spelled-out / dotted forms, and (later) state + session identity."""

import pytest

from pipeline.extract import DEFAULT_ID_PATTERNS, candidate_entities, find_identifiers

P = DEFAULT_ID_PATTERNS


def bills(text):
    return [v for k, v in find_identifiers(text, P) if k == "us_state_bill"]


def test_house_bill_spelled_out_yields_hb():
    assert bills("House Bill 2052, enacted during the 2023 Oregon Legislative Session") == ["HB 2052"]


@pytest.mark.parametrize("text,expected", [
    ("H.B. 2052 passed", ["HB 2052"]),
    ("H. B. 2052 passed", ["HB 2052"]),
    ("Senate Bill 619 and SB 619", ["SB 619"]),
    ("Senate Bill No. 619", ["SB 619"]),
    ("S.B. 619", ["SB 619"]),
    ("house bill 2052", ["HB 2052"]),
    ("Senate Joint Resolution 5", ["SJR 5"]),
    ("H.J.R. 12", ["HJR 12"]),
    ("House Concurrent Resolution 3", ["HCR 3"]),
    ("HB2052 and HB 2052", ["HB 2052"]),
])
def test_forms_normalize(text, expected):
    assert bills(text) == expected


def test_not_bills():
    assert bills("House of Representatives voted 2052 to 3") == []
    assert bills("the Senate billed 619 hours") == []


def test_spelled_out_bill_is_not_a_candidate_name():
    names = candidate_entities("Lawmakers passed House Bill 2052 last year. Senate Bill 619 followed.", P, set())
    assert not any("Bill" in n for n in names)


# --- 2b: identity = state + session + number when known -----------------------------------

from pipeline.bills import compatible, parse_bill  # noqa: E402
from pipeline.extract import extract_signals  # noqa: E402


def ids(cfg, url, title, snippet=""):
    return [v for k, v in extract_signals(f"{title}\n{snippet}", {}, cfg, url, body=snippet).identifiers
            if k == "us_state_bill"]


@pytest.mark.parametrize("url,title,snippet,expected", [
    # OLIS paths carry the session (the stray tier-1 HB 4017s from the first Brave run)
    ("https://olis.oregonlegislature.gov/liz/2016R1/Downloads/MeasureAnalysisDocument/33305",
     "Page 1 of 2 HB 4017 - A FISCAL IMPACT OF PROPOSED LEGISLATION", "", ["OR HB 4017 (2016)"]),
    ("https://olis.leg.state.or.us/liz/2018R1/Measures/Overview/HB4017",
     "HB4017 2018 Regular Session - Oregon Legislative Information System", "", ["OR HB 4017 (2018)"]),
    ("https://olis.oregonlegislature.gov/liz/2024R1/Measures/Overview/HB4017",
     "HB4017 2024 Regular Session - Oregon Legislative Information System", "", ["OR HB 4017 (2024)"]),
    ("https://olis.oregonlegislature.gov/liz/2022R1/Downloads/PublicTestimonyDocument/32852",
     "OREGON DATA BROKER REGISTRY Problem", "HB 4017 will create a data broker registry", ["OR HB 4017 (2022)"]),
    ("https://olis.oregonlegislature.gov/liz/2023r1/Measures/Overview/HB2052",     # lowercase r1
     "HB2052 2023 Regular Session - Oregon Legislative Information System", "", ["OR HB 2052 (2023)"]),
    ("https://olis.oregonlegislature.gov/liz/2020S1/Measures/Overview/HB4212", "HB4212", "", ["OR HB 4212 (2020S1)"]),
    # text cues
    ("https://oregonlegislature.gov/bills_laws/lawsstatutes/2023orlaw0395.pdf",
     "OREGON LAWS 2023 Chap. 395 CHAPTER 395 AN ACT HB 2052", "", ["OR HB 2052 (2023)"]),
    ("https://example.org/a", "Notes", "House Bill 2052, enacted during the 2023 Oregon Legislative Session",
     ["OR HB 2052 (2023)"]),
    # a year next to the bill wins, per bill, when the page names several sessions
    ("https://sos.oregon.gov/manual", "Campaign Finance Manual",
     "implements HB 4024 (2024), SB 224 (2025), HB 4017 (2026)",
     ["OR HB 4017 (2026)", "OR HB 4024 (2024)", "OR SB 224 (2025)"]),
    # unknown parts stay unknown, never guessed
    ("https://example.org/b", "HB 4017 explained", "", ["HB 4017"]),
    ("https://example.org/c", "Texas and Oregon data broker laws", "HB 4017", ["HB 4017"]),   # two states
    ("https://flsenate.gov/Session/Bill/2026/4017", "House Bill 4017 (2026) - The Florida Senate", "",
     ["FL HB 4017 (2026)"]),
])
def test_bill_identity(cfg, url, title, snippet, expected):
    assert sorted(ids(cfg, url, title, snippet)) == expected


def test_two_sessions_without_adjacency_leave_the_session_unknown(cfg):
    assert ids(cfg, "https://example.org/d", "HB 4017 in the 2016 Regular Session and the 2024 Regular Session",
               "Oregon") == ["OR HB 4017"]


def test_parse_and_compatible():
    assert parse_bill("OR HB 4017 (2016)") == ("OR", "HB 4017", "2016")
    assert parse_bill("HB 4017") == (None, "HB 4017", None)
    assert parse_bill("CVE-2099-10001") is None
    assert compatible("OR HB 4017 (2022)", "HB 4017") and compatible("OR HB 4017 (2022)", "OR HB 4017")
    assert not compatible("OR HB 4017 (2022)", "OR HB 4017 (2016)")      # same number, different session
    assert not compatible("OR HB 4017", "FL HB 4017")
    assert not compatible("OR HB 4017", "OR SB 4017")


def test_other_session_bill_is_not_a_clue_match(cfg):
    from pipeline.investigate import topic_from_text
    from pipeline.score import ScoringContext, score_lead
    from tests.conftest import NOW
    from tests.helpers import make_record
    t = topic_from_text("Oregon data broker registry", cfg)
    cfg["scoring"]["weights"] = {"credibility": 100, "density": 0, "novelty": 0, "recency_velocity": 0}

    def reason(url, title, snippet):
        lead = extract_lead(make_record(url, title=title, snippet=snippet, topic_id=t["id"]), t, cfg)
        return score_lead(lead, ScoringContext(extra_terms=("OR HB 4017 (2022)",)), t, cfg, NOW).reasons[0]
    # 2016's HB 4017 (a different bill) with a topic word: still not the 2022 clue
    assert reason("https://olis.oregonlegislature.gov/liz/2016R1/x", "HB 4017 B 2016 Session",
                  "House Bill 4017 data plan").startswith("off_target")
    # same bill, session unknown on the hit: compatible
    assert not reason("https://example.org/x", "HB 4017 testimony", "Oregon data notes").startswith("off_target")


def test_session_qualified_bill_clue_searches_carry_the_year(cfg, store, client):
    from pipeline.investigate import Investigation
    from tests.conftest import NOW
    inv = Investigation(cfg, store, client, "Oregon data broker registry", now=NOW)
    assert inv._clue_text("identifier", "OR HB 4017 (2022)") == '"HB 4017" Oregon 2022'
    assert inv._path_text("primary", "identifier", "OR HB 4017 (2022)") == \
        '"HB 4017" Oregon 2022 (site:.gov OR filetype:pdf)'
    assert inv._path_text("corroboration", "identifier", "OR HB 4017 (2022)") == \
        '"HB 4017" 2022 Oregon data broker registry'


from pipeline.extract import extract_lead  # noqa: E402


# --- 2c: the state alone never counts as the topic word; exact bill identity needs none -----

def _clue_reason(cfg, url, title, snippet, clue):
    from pipeline.investigate import topic_from_text
    from pipeline.score import ScoringContext, score_lead
    from tests.conftest import NOW
    from tests.helpers import make_record
    t = topic_from_text("Oregon data broker registry", cfg)
    cfg["scoring"]["weights"] = {"credibility": 100, "density": 0, "novelty": 0, "recency_velocity": 0}
    lead = extract_lead(make_record(url, title=title, snippet=snippet, topic_id=t["id"]), t, cfg)
    return score_lead(lead, ScoringContext(extra_terms=(clue,)), t, cfg, NOW).reasons[0]


def test_state_alone_is_not_the_topic_word_for_a_clue_hit(cfg):
    # The 2016 HB 4017 fiscal page: the bill plus "Oregon", nothing else of the topic
    assert _clue_reason(cfg, "https://example.org/a", "HB 4017 fiscal impact", "78th Oregon Legislative Assembly",
                        "HB 4017").startswith("off_target")
    assert not _clue_reason(cfg, "https://example.org/a", "HB 4017 fiscal impact", "Oregon data broker",
                            "HB 4017").startswith("off_target")


def test_exact_bill_identity_needs_no_topic_word(cfg):
    page = ("https://olis.oregonlegislature.gov/liz/2023r1/Measures/Overview/HB2052",
            "HB2052 2023 Regular Session - Oregon Legislative Information System",
            "After that time, the registration system will close.")
    assert not _clue_reason(cfg, *page, "OR HB 2052 (2023)").startswith("off_target")   # all three known, equal
    assert _clue_reason(cfg, *page, "OR HB 2052").startswith("off_target")              # session unknown: not exact
    assert _clue_reason(cfg, *page, "OR HB 2052 (2021)").startswith("off_target")       # other session

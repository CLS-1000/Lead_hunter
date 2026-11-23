"""Fix 2: bill numbers are tied to the state the topic names (every state has an HB 4017)."""

from pipeline.extract import extract_lead
from pipeline.investigate import Investigation, topic_from_text
from pipeline.models import TIER_3
from pipeline.score import ScoringContext, score_lead
from pipeline.us_states import find_state, state_in_hit
from tests.conftest import NOW
from tests.helpers import make_record


def test_find_state():
    assert find_state("Oregon data broker registry") == "Oregon"
    assert find_state("new york SHIELD Act") == "New York"
    assert find_state("West Virginia HB 4017") == "West Virginia"   # not plain "Virginia"
    assert find_state("Acme Gateway CVE-2099-10001") is None
    assert find_state("OR HB 4017") is None                          # postal codes alone are too ambiguous


def test_topic_records_its_state(cfg):
    assert topic_from_text("Oregon data broker registry", cfg)["state"] == "Oregon"
    assert topic_from_text("Acme Gateway", cfg)["state"] is None


def test_bill_clue_and_official_path_searches_carry_the_state(cfg, store, client):
    inv = Investigation(cfg, store, client, "Oregon data broker registry", now=NOW)
    assert inv._clue_text("identifier", "HB 4017") == '"HB 4017" Oregon'
    assert inv._path_text("primary", "identifier", "HB 4017") == '"HB 4017" Oregon (site:.gov OR filetype:pdf)'
    assert inv._path_text("corroboration", "identifier", "HB 4017") == '"HB 4017" Oregon data broker registry'
    # not a bill: unchanged
    assert inv._clue_text("identifier", "CVE-2099-10001") == '"CVE-2099-10001"'
    assert inv._clue_text("entity", "Data Axle") == '"Data Axle"'
    assert inv._path_text("primary", "entity", "Data Axle") == '"Data Axle" (site:.gov OR filetype:pdf)'


def test_multi_word_state_is_quoted(cfg, store, client):
    inv = Investigation(cfg, store, client, "New York data broker law", now=NOW)
    assert inv._clue_text("identifier", "SB 1234") == '"SB 1234" "New York"'


def test_no_state_in_topic_means_bill_searches_are_unchanged(cfg, store, client):
    inv = Investigation(cfg, store, client, "data broker registry", now=NOW)
    assert inv._clue_text("identifier", "HB 4017") == '"HB 4017"'
    assert inv._path_text("primary", "identifier", "HB 4017") == '"HB 4017" (site:.gov OR filetype:pdf)'


def _tier_reason(cfg, topic, url, title, snippet, extra=("HB 4017",)):
    cfg["scoring"]["weights"] = {"credibility": 100, "density": 0, "novelty": 0, "recency_velocity": 0}
    lead = extract_lead(make_record(url, title=title, snippet=snippet, topic_id=topic["id"]), topic, cfg)
    res = score_lead(lead, ScoringContext(extra_terms=extra), topic, cfg, NOW)
    return res.tier, res.reasons[0]


def test_other_state_bill_is_off_target_even_with_a_topic_word(cfg):
    topic = topic_from_text("Oregon data broker registry", cfg)
    # passes fix 1 (has "data") but it's Florida's HB 4017
    tier, why = _tier_reason(cfg, topic, "https://flsenate.gov/Session/Bill/2026/4017",
                             "House Bill 4017 (2026) - The Florida Senate", "HB 4017 county data")
    assert tier == TIER_3 and why.startswith("off_target")


def test_bill_with_the_state_in_text_url_or_host_is_on_target(cfg):
    topic = topic_from_text("Oregon data broker registry", cfg)
    for url, title, snippet in [
        ("https://example.org/a", "HB 4017 data broker bill", "Oregon lawmakers passed it"),         # text
        ("https://olis.oregonlegislature.gov/x", "HB 4017 2026 Regular Session", "data brokers"),  # URL
        ("https://secure.sos.state.or.us/x", "HB 4017 rules", "data broker registration"),          # host
    ]:
        tier, why = _tier_reason(cfg, topic, url, title, snippet)
        assert not why.startswith("off_target"), (url, why)


def test_topic_without_state_keeps_bill_matches(cfg):
    topic = topic_from_text("data broker registry", cfg)
    tier, why = _tier_reason(cfg, topic, "https://flsenate.gov/x", "House Bill 4017 (2026)", "HB 4017 data")
    assert not why.startswith("off_target")


def test_state_in_hit():
    assert state_in_hit("Oregon", "the oregonian reports", "https://x.org", "x.org")   # word start
    assert not state_in_hit("Oregon", "florida only", "https://flsenate.gov/a", "flsenate.gov")
    assert state_in_hit("New York", "x", "https://newyork.gov/a", "newyork.gov")
    assert state_in_hit("Oregon", "x", "https://portland.or.us/a", "portland.or.us")
    assert not state_in_hit("Oregon", "x", "https://example.com/or.us", "example.com")

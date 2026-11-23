"""Bill corroboration: same state + session + number counts; a different known session never does;
a session unknown on one side counts only if the investigation has seen exactly one session for
that bill (two or more seen = ambiguous)."""

from pipeline.extract import extract_lead
from pipeline.investigate import topic_from_text
from tests.helpers import make_record

TOPIC = "Oregon data broker registry"


def add(cfg, store, url, title, snippet="data broker registry notes"):
    t = topic_from_text(TOPIC, cfg)
    cfg["watchlist"] = [w for w in cfg["watchlist"] if w["id"] != t["id"]] + [t]
    rec = make_record(url, title=title, snippet=snippet, topic_id=t["id"])
    lead = extract_lead(rec, t, cfg)
    store.observe(rec, lead, "run_test")
    return lead


def corroborators(store, lead):
    return {d for doms in store.scoring_context(lead.lead_id).corroboration.values() for d in doms}


def bill(lead):
    return [v for k, v in lead.extracted.identifiers if k == "us_state_bill"]


def test_same_state_session_number_counts(cfg, store):
    a = add(cfg, store, "https://olis.oregonlegislature.gov/liz/2022R1/Downloads/T/1", "HB 4017 testimony")
    b = add(cfg, store, "https://www.oregon.gov/x", "HB 4017 in the 2022 Regular Session")
    assert bill(a) == bill(b) == ["OR HB 4017 (2022)"]
    assert corroborators(store, a) == {"oregon.gov"}


def test_a_different_known_session_never_counts(cfg, store):
    a = add(cfg, store, "https://olis.oregonlegislature.gov/liz/2022R1/Downloads/T/1", "HB 4017 testimony")
    add(cfg, store, "https://www.oregon.gov/x", "HB 4017 in the 2016 Regular Session")
    assert corroborators(store, a) == set()


def test_unknown_session_counts_when_one_session_was_seen(cfg, store):
    a = add(cfg, store, "https://olis.oregonlegislature.gov/liz/2022R1/Downloads/T/1", "HB 4017 testimony")
    u = add(cfg, store, "https://www.oregonlive.com/x", "HB 4017 explained")          # state known, session not
    assert bill(u) == ["OR HB 4017"]
    assert corroborators(store, a) == {"oregonlive.com"}
    assert corroborators(store, u) == {"olis.oregonlegislature.gov"}


def test_hb4017_with_2016_and_2024_both_present_is_ambiguous(cfg, store):
    x = add(cfg, store, "https://olis.oregonlegislature.gov/liz/2016R1/Downloads/M/1", "HB 4017 fiscal impact")
    y = add(cfg, store, "https://olis.leg.state.or.us/liz/2024R1/Measures/Overview/HB4017", "HB4017")
    u = add(cfg, store, "https://www.oregonlive.com/x", "HB 4017 explained")
    assert bill(x) == ["OR HB 4017 (2016)"] and bill(y) == ["OR HB 4017 (2024)"] and bill(u) == ["OR HB 4017"]
    assert corroborators(store, u) == set()           # ambiguous: which HB 4017?
    assert corroborators(store, x) == set() and corroborators(store, y) == set()


def test_state_must_match_and_be_known(cfg, store):
    a = add(cfg, store, "https://olis.oregonlegislature.gov/liz/2026R1/x", "HB 4017")
    add(cfg, store, "https://flsenate.gov/Session/Bill/2026/4017", "House Bill 4017 (2026) - The Florida Senate")
    add(cfg, store, "https://example.org/x", "HB 4017 (2026) notes")                  # state unknown
    assert corroborators(store, a) == set()


def test_non_bill_identifiers_keep_exact_matching(cfg, store):
    a = add(cfg, store, "https://cisa.gov/a", "CVE-2099-10001 data broker registry Oregon")
    add(cfg, store, "https://nvd.nist.gov/b", "CVE-2099-10001 detail Oregon data")
    assert corroborators(store, a) == {"nvd.nist.gov"}


def test_a_new_lead_triggers_rescoring_of_leads_with_the_same_state_and_number(cfg, store):
    a = add(cfg, store, "https://olis.oregonlegislature.gov/liz/2022R1/Downloads/T/1", "HB 4017 testimony")
    u = add(cfg, store, "https://www.oregonlive.com/x", "HB 4017 explained")
    other = add(cfg, store, "https://www.oregon.gov/y", "HB 2052 notes")
    related = store.leads_sharing_identifiers([u.lead_id])
    assert a.lead_id in related and other.lead_id not in related

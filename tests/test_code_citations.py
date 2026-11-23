"""State code citations as identifiers (Oregon only for now): OAR rules/divisions, ORS sections."""

import pytest

from pipeline.code_citations import find_citations
from pipeline.extract import DEFAULT_ID_PATTERNS, candidate_entities, extract_signals


@pytest.mark.parametrize("text,expected", [
    ("Rules are in OAR 441-840.", [("admin_rule", "OAR 441-840")]),
    ("See OAR 441-840-0010 (definitions).", [("admin_rule", "OAR 441-840-0010")]),
    ("Or. Admin. Code § 441-840-0020", [("admin_rule", "OAR 441-840-0020")]),
    ("Or Admin R 441-840-0030", [("admin_rule", "OAR 441-840-0030")]),
    ("OAR 441‑840‑0010 with non-breaking hyphens", [("admin_rule", "OAR 441-840-0010")]),
    ("OAR chapter 441, division 840", [("admin_rule", "OAR 441-840")]),
    ("Chapter 441, Division 840 Data Brokers", [("admin_rule", "OAR 441-840")]),
    ("Division 840 of Chapter 441", [("admin_rule", "OAR 441-840")]),
    ("Chapter 441 Division 1", [("admin_rule", "OAR 441-001")]),
    ("ORS 646A.593 requires registration", [("statute", "ORS 646A.593")]),
    ("ORS § 180.095", [("statute", "ORS 180.095")]),
    ("under ORS 646A.593 and OAR 441-840-0010",
     [("admin_rule", "OAR 441-840-0010"), ("statute", "ORS 646A.593")]),
])
def test_oregon_citations(text, expected):
    assert find_citations(text) == expected


@pytest.mark.parametrize("text", [
    "Division 840 DATA BROKERS - Oregon Secretary of State",   # a division with no chapter next to it
    "Call 503-378-4400",                                       # phone numbers look like rule numbers
    "rule 441-840-0010 without a prefix",
    "ORS without a section", "ors 646a.593 lowercase",
])
def test_not_citations(text):
    assert find_citations(text) == []


def test_jurisdictions_are_opt_in():
    assert find_citations("OAR 441-840 and ORS 646A.593", jurisdictions=()) == []


def test_citations_are_identifiers_and_not_names(cfg):
    e = extract_signals("Oregon rules\nOAR 441-840-0010 implements ORS 646A.593 for data brokers.", {}, cfg,
                        "https://secure.sos.state.or.us/oard/x")
    assert ("admin_rule", "OAR 441-840-0010") in e.identifiers and ("statute", "ORS 646A.593") in e.identifiers
    names = candidate_entities("The Secretary adopted OAR 441-840-0010 Data Rules today.", DEFAULT_ID_PATTERNS, set())
    assert not any("OAR" in n for n in names)


def test_citation_clue_matches_by_identifier_not_spelling(cfg):
    from pipeline.extract import extract_lead
    from pipeline.investigate import topic_from_text
    from pipeline.score import ScoringContext, is_on_target
    from tests.helpers import make_record
    t = topic_from_text("Oregon data broker registry", cfg)
    rec = make_record("https://secure.sos.state.or.us/oard/x", title="Division 840 DATA BROKERS",
                      snippet="OAR 441‑840‑0010 Definitions for data brokers", topic_id=t["id"])
    lead = extract_lead(rec, t, cfg)
    assert is_on_target(lead, t, ("OAR 441-840-0010",))


# --- identifiers (only identifiers) from extra_snippets, outside the evidence hash ---------------

def _brave_record(extra):
    from pipeline.canonical import evidence_hash
    from pipeline.models import RawRecord
    payload = {"url": "https://data.broker/laws/oregon-data-broker-registry", "title": "Oregon Data Broker Registry",
               "snippet": "What the registry requires.", "published_at": None,
               "source_fields": {"extra_snippets": extra}}
    return RawRecord(raw_hash=evidence_hash("search", payload), query_id="q", topic_id="t",
                     source_url=payload["url"], fetched_at="2026-11-23T03:39:56+00:00", adapter="search",
                     payload=payload)


def test_extra_snippets_yield_identifiers_and_leave_raw_hash_alone(cfg):
    from pipeline.extract import extract_lead
    with_ids = _brave_record(["at $10,000 in a calendar year.", "ORS 646A.593, OAR 441-840-0050"])
    without = _brave_record(["at $10,000 in a calendar year."])
    lead = extract_lead(with_ids, {"id": "t"}, cfg)
    assert ("statute", "ORS 646A.593") in lead.extracted.identifiers
    assert ("admin_rule", "OAR 441-840-0050") in lead.extracted.identifiers
    assert with_ids.raw_hash == without.raw_hash             # extra_snippets are not evidence
    assert lead.raw_hash == with_ids.raw_hash
    assert not extract_lead(without, {"id": "t"}, cfg).extracted.identifiers


def test_only_identifiers_come_from_extra_snippets(cfg):
    from pipeline.extract import extract_lead
    lead = extract_lead(_brave_record(["Marlow Systems filed on 2026-01-05 at https://example.org/x"]), {"id": "t"}, cfg)
    e = lead.extracted
    assert "Marlow Systems" not in e.entities_candidate and not e.dates and not e.urls

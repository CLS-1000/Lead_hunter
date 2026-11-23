"""Leads name each bill once; corroboration paths carry the bill's state."""

from pipeline.investigate import Investigation
from report.render_brief import build_brief
from tests.conftest import NOW
from tests.test_brief_content import _data, _ld


def _terms(leads):
    return [ld["term"] for ld in build_brief(_data(leads), now=NOW)["leads"]]


def test_forms_of_one_bill_are_one_lead():
    lds = [_ld("a", "Enrolled bill", score=78, identifiers=["OR HB 2052 (2023)"]),
           _ld("b", "Bill page", score=70, identifiers=["OR HB 2052"]),
           _ld("c", "Coverage", score=60, identifiers=["HB 2052"]),
           _ld("d", "More coverage", score=55, identifiers=["HB 2052"])]
    brief = build_brief(_data(lds), now=NOW)
    bills = [ld for ld in brief["leads"] if "2052" in ld["term"]]
    assert [ld["term"] for ld in bills] == ["OR HB 2052 (2023)"]
    assert "appears in 4 scored lead(s)" in bills[0]["prompt"]   # carriers of every form count once each


def test_two_sessions_keep_their_leads_and_the_bare_form_is_not_guessed():
    lds = [_ld("a", "2021 bill", identifiers=["OR HB 2052 (2021)"]),
           _ld("b", "2023 bill", identifiers=["OR HB 2052 (2023)"]),
           _ld("c", "Bill page", identifiers=["OR HB 2052"])]
    assert sorted(t for t in _terms(lds) if "2052" in t) == ["OR HB 2052", "OR HB 2052 (2021)", "OR HB 2052 (2023)"]


def test_bare_bill_with_two_possible_states_stays_separate():
    lds = [_ld("a", "Oregon", identifiers=["OR HB 2052"]), _ld("b", "Washington", identifiers=["WA HB 2052"]),
           _ld("c", "Somewhere", identifiers=["HB 2052"])]
    assert sorted(t for t in _terms(lds) if "2052" in t) == ["HB 2052 (state unknown)", "OR HB 2052", "WA HB 2052"]


def test_corroboration_path_carries_the_bill_state_when_the_topic_names_none(cfg, store, client):
    inv = Investigation(cfg, store, client, "motorcycle right to repair", now=NOW)
    assert inv._path_text("corroboration", "identifier", "MO HB 1660") == '"HB 1660" Missouri motorcycle right to repair'
    assert inv._path_text("corroboration", "identifier", "MO HB 1660 (2026)") == \
        '"HB 1660" 2026 Missouri motorcycle right to repair'
    assert inv._path_text("corroboration", "identifier", "HB 1660") == '"HB 1660" motorcycle right to repair'


def test_corroboration_path_does_not_repeat_a_state_the_topic_already_names(cfg, store, client):
    inv = Investigation(cfg, store, client, "Oregon data broker registry", now=NOW)
    assert inv._path_text("corroboration", "identifier", "OR HB 2052 (2023)") == \
        '"HB 2052" 2023 Oregon data broker registry'

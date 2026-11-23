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

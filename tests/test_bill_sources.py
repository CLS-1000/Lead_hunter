"""Bills take their state from a state legislature host, and federal bills are identifiers."""

from pipeline.bills import qualify
from pipeline.extract import extract_signals
from pipeline.federal_bills import find_federal_bills
from pipeline.investigate import Investigation, topic_from_text
from tests.conftest import NOW

# Real titles and URLs from the motorcycle right-to-repair run (data_moto)
MO_1660 = ("https://documents.house.mo.gov/billtracking/bills261/sumpdf/HB1660I.pdf",
           "HB 1660 -- RIGHT TO REPAIR MOTORCYCLES SPONSOR: Seitz",
           "HB 1660 -- RIGHT TO REPAIR MOTORCYCLES · SPONSOR: Seitz · This bill requires that an original "
           "equipment manufacturer of · motorcycles and parts for motorcycles make available")
MO_110 = ("https://documents.house.mo.gov/billtracking/bills251/hlrbillspdf/0292H.01I.pdf",
          "FIRST REGULAR SESSION HOUSE BILL NO. 110 103RD GENERAL ASSEMBLY",
          "To amend chapter 407, RSMo, by adding thereto one new section relating to the right to repair")


# 1. state from a state legislature host ---------------------------------------------------------

def test_bill_on_a_state_legislature_host_takes_that_state():
    for url, title, snippet in (MO_1660, MO_110):
        bill = "HB 1660" if "1660" in title else "HB 110"
        assert qualify([bill], f"{title}\n{snippet}", url) == [f"MO {bill}"], url
    assert qualify(["HB 1660"], "HB 1660", "https://house.mo.gov/Bill.aspx?bill=HB1660") == ["MO HB 1660"]
    assert qualify(["HB 2052"], "HB 2052", "https://olis.oregonlegislature.gov/liz/x") == ["OR HB 2052"]
    assert qualify(["HB 12"], "HB 12", "https://lrl.mn.gov/archive/x") == ["MN HB 12"]


def test_a_two_letter_gov_host_that_is_not_a_legislature_gives_no_state():
    assert qualify(["HB 12"], "HB 12 benefits", "https://www.va.gov/x") == ["HB 12"]     # Veterans Affairs
    assert qualify(["HB 12"], "HB 12", "https://dmv.ny.gov/x") == ["HB 12"]               # not a legislature


def test_clue_queries_carry_the_bill_state_even_when_the_topic_names_none(cfg, store, client):
    inv = Investigation(cfg, store, client, "motorcycle right to repair", now=NOW)
    assert inv.topic["state"] is None
    assert inv._clue_text("identifier", "MO HB 1660") == '"HB 1660" Missouri'
    assert inv._clue_text("identifier", "MO HB 1660 (2026)") == '"HB 1660" Missouri 2026'
    assert inv._path_text("primary", "identifier", "MO HB 1660") == '"HB 1660" Missouri (site:.gov OR filetype:pdf)'
    assert inv._clue_text("identifier", "HB 1660") == '"HB 1660"'          # state unknown: never guessed


# 2. federal bills -------------------------------------------------------------------------------

def test_federal_bill_forms_normalize():
    for text, want in [("H.R. 1566", "US HR 1566"), ("HR 1566", "US HR 1566"), ("H.R.1566", "US HR 1566"),
                       ("H. R. 1566", "US HR 1566"), ("S. 1379", "US S 1379"), ("S.1379", "US S 1379")]:
        assert find_federal_bills(f"Congress took up {text} today.") == [want], text


def test_federal_bill_takes_the_congress_when_stated():
    assert find_federal_bills("H.R. 1566 (119th Congress), the REPAIR Act") == ["US HR 1566 (119th)"]
    assert find_federal_bills("In the 119th Congress, S. 1379 was introduced.") == ["US S 1379 (119th)"]
    # two Congresses named: neither is guessed
    assert find_federal_bills("118th Congress and 119th Congress both saw H.R. 906") == ["US HR 906"]


def test_s_dot_in_ordinary_text_is_not_a_bill():
    for text in ["U.S. District Judge William Griesbach", "the U.S. 2024 market", "Jane S. Doe wrote 12 pages",
                 "Washington, D.C. 20001", "pp. 12-15. S. Smith"]:
        assert find_federal_bills(text) == [], text


def test_federal_bills_from_the_motorcycle_snippets(cfg):
    topic = topic_from_text("motorcycle right to repair", cfg)
    twtex = ("BETHESDA, MD – June 22, 2009 – The Motorcycle Riders Foundation strongly supports the Motor Vehicle "
             "Owners’ Right to Repair Act (HR 2057) and urges Congress to swiftly pass the legislation")
    psb = ("The Auto Care Association, on behalf of the AMA and other REPAIR Act stakeholders, urged Congress to pass "
           "the REPAIR… Read More » ... U.S. District Judge William Griesbach in Green Bay, Wisconsin, recently ru")
    ex = extract_signals(twtex, topic, cfg, "https://www.twtex.com/forums/threads/x/")
    assert ("us_federal_bill", "US HR 2057") in ex.identifiers
    ex = extract_signals(psb, topic, cfg, "https://powersportsbusiness.com/tag/right-to-repair/")
    assert not [v for k, v in ex.identifiers if k == "us_federal_bill"]


def test_federal_bill_clue_is_searched_as_written(cfg, store, client):
    inv = Investigation(cfg, store, client, "motorcycle right to repair", now=NOW)
    assert inv._clue_text("identifier", "US HR 1566") == '"H.R. 1566"'
    assert inv._clue_text("identifier", "US HR 1566 (119th)") == '"H.R. 1566" "119th Congress"'
    assert inv._clue_text("identifier", "US S 1379") == '"S. 1379"'

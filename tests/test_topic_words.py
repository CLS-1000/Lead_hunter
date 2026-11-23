"""Round-1 (and every) topic match: max(2, n-1) of n significant words for n >= 3, all for n <= 2,
at word starts, in title + snippet + URL path. Cases are the real misses from the first Brave run
(titles and URL paths as found; snippets cut to short excerpts of these public Oregon records)."""

import pytest

from pipeline.extract import extract_lead
from pipeline.investigate import topic_from_text
from pipeline.models import TIER_3
from pipeline.score import ScoringContext, is_on_target, score_lead
from tests.conftest import NOW
from tests.helpers import make_record

TOPIC = "Oregon data broker registry"


def on(cfg, url, title, snippet, topic=TOPIC):
    t = topic_from_text(topic, cfg)
    lead = extract_lead(make_record(url, title=title, snippet=snippet, topic_id=t["id"]), t, cfg)
    return is_on_target(lead, t)


@pytest.mark.parametrize("url,title,snippet", [
    # Oregon, data, broker (3 of 4: no "registry")
    ("https://oregonlegislature.gov/bills_laws/lawsstatutes/2023orlaw0395.pdf",
     "OREGON LAWS 2023 Chap. 395 CHAPTER 395 AN ACT HB 2052",
     "Relating to registration of business entities that qualify as data brokers"),
    # data, broker, registry (3 of 4: no "Oregon"); "registry" only in the URL path
    ("https://dfr.oregon.gov/help/committees-workgroups/Documents/RAC/data-brokers-registry/"
     "20231010-data-brokers-rac-SNFI-draft.pdf",
     "NOTICE OF PROPOSED RULEMAKING STATEMENT OF NEED AND FISCAL IMPACT",
     "HB 2052 does not require data brokers to obtain a license."),
])
def test_real_round1_misses_are_on_target_now(cfg, url, title, snippet):
    assert on(cfg, url, title, snippet)


def test_an_oregon_page_with_only_oregon_is_not(cfg):
    assert not on(cfg, "https://www.oregon.gov/pages/index.aspx", "Oregon.gov : State of Oregon",
                  "Official website of the State of Oregon")


def test_hb2052_session_page_has_one_topic_word_so_rule_1_alone_keeps_it_off(cfg):
    # Only "Oregon" in title/snippet/path. It needs an exact bill-identity match (later rule) instead.
    assert not on(cfg, "https://olis.oregonlegislature.gov/liz/2023r1/Measures/Overview/HB2052",
                  "HB2052 2023 Regular Session - Oregon Legislative Information System",
                  "After that time, the registration system will close.")


def test_word_starts_not_substrings(cfg):
    assert on(cfg, "https://x.org/a", "Oregon brokers list", "data registry notes")     # brokers -> broker
    assert not on(cfg, "https://x.org/a", "Oregon metadata registry", "notes")          # metadata isn't data


def test_short_topics_need_every_word(cfg):
    assert not on(cfg, "https://x.org/a", "Acme news", "nothing else", topic="Acme Gateway")
    assert on(cfg, "https://x.org/acme-gateway", "News", "notes", topic="Acme Gateway")  # both, in the path
    # n = 3 -> max(2, 2) = 2 of 3
    assert on(cfg, "https://x.org/a", "Zeta Registry", "notes", topic="Zeta Registry Oregon")
    assert not on(cfg, "https://x.org/a", "Zeta", "notes", topic="Zeta Registry Oregon")


def test_host_is_not_the_path(cfg):
    # dfr.oregon.gov's host says "oregon" but only the URL path counts
    assert not on(cfg, "https://dfr.oregon.gov/x", "Data", "notes")


def test_off_target_still_lands_in_tier_3(cfg):
    t = topic_from_text(TOPIC, cfg)
    lead = extract_lead(make_record("https://www.oregon.gov/x", title="Oregon tourism", snippet="visit",
                                    topic_id=t["id"]), t, cfg)
    assert score_lead(lead, ScoringContext(), t, cfg, NOW).tier == TIER_3

from datetime import UTC, datetime

import pytest

from pipeline.config import topic_by_id
from pipeline.extract import extract_lead
from pipeline.models import TIER_1, TIER_2, TIER_3
from pipeline.score import ScoringContext, credibility, recency, score_lead
from tests.helpers import make_record

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)


def lead_for(cfg, url, title="Acme Gateway advisory", snippet="Acme Gateway CVE-2099-10001", **kw):
    rec = make_record(url, title=title, snippet=snippet, **kw)
    return extract_lead(rec, topic_by_id(cfg, rec.topic_id), cfg)


def flat_cfg(cfg, t1=70, t2=40):
    """Make the score equal to 100 * credibility so tier boundaries are easy to hit exactly."""
    cfg["scoring"]["weights"] = {"credibility": 100, "density": 0, "novelty": 0, "recency_velocity": 0}
    cfg["scoring"]["tiers"] = {"tier_1_min_score": t1, "tier_2_min_score": t2}
    return cfg


def test_credibility_parent_domain_and_suffix(cfg):
    assert credibility("cisa.gov", cfg) == 1.0
    assert credibility("alerts.us-cert.cisa.gov", cfg) == 1.0
    assert credibility("someagency.gov", cfg) == 0.95      # primary suffix
    assert credibility("unknown.example", cfg) == 0.30     # default
    assert credibility("local-file", cfg) == 0.5


@pytest.mark.parametrize("cred,expected", [
    (0.70, TIER_2),   # exactly tier_1 threshold, but not primary/corroborated -> stays tier 2
    (0.40, TIER_2),   # exactly tier_2 threshold -> tier 2 (inclusive)
    (0.3999, TIER_3), # just under tier_2 -> discarded
])
def test_tier_boundaries_unverified(cfg, cred, expected):
    cfg = flat_cfg(cfg)
    cfg["credibility"]["domains"]["boundary.example"] = cred
    lead = lead_for(cfg, "https://boundary.example/a")
    res = score_lead(lead, ScoringContext(), topic_by_id(cfg, "acme_vuln"), cfg, NOW)
    assert res.tier == expected
    assert res.verified_by is None


def test_high_score_never_self_verifies(cfg):
    """A perfect score from a non-primary source is NOT tier 1 without corroboration."""
    cfg = flat_cfg(cfg, t1=50)
    cfg["scoring"]["verification"]["primary_min_credibility"] = 0.99
    cfg["credibility"]["domains"]["blog.example"] = 0.98
    lead = lead_for(cfg, "https://blog.example/a")
    res = score_lead(lead, ScoringContext(), topic_by_id(cfg, "acme_vuln"), cfg, NOW)
    assert res.score >= 70 and res.tier == TIER_2
    assert "unverified" in res.reasons[0]


def test_primary_source_at_threshold_is_tier1(cfg):
    cfg = flat_cfg(cfg, t1=90)
    lead = lead_for(cfg, "https://cisa.gov/a")  # cred 1.0 -> score 100
    res = score_lead(lead, ScoringContext(), topic_by_id(cfg, "acme_vuln"), cfg, NOW)
    assert res.tier == TIER_1 and res.verified_by == "primary_source"


def test_corroboration_rule(cfg):
    cfg = flat_cfg(cfg, t1=60)
    cfg["credibility"]["domains"]["news.example"] = 0.65
    lead = lead_for(cfg, "https://news.example/a")
    topic = topic_by_id(cfg, "acme_vuln")

    one = ScoringContext(corroboration={"CVE-2099-10001": ("securityweek.com",)})
    weak = ScoringContext(corroboration={"CVE-2099-10001": ("reddit.com", "pastebin.com", "securityweek.com")})
    two = ScoringContext(corroboration={"CVE-2099-10001": ("cisa.gov", "securityweek.com")})

    assert score_lead(lead, one, topic, cfg, NOW).tier == TIER_2   # only 1 source
    assert score_lead(lead, weak, topic, cfg, NOW).tier == TIER_2  # low-cred sources don't count
    res = score_lead(lead, two, topic, cfg, NOW)
    assert res.tier == TIER_1 and res.verified_by == "corroboration"
    assert "cisa.gov" in res.reasons[0]


def test_off_target_and_mirror_are_discarded_even_if_high_score(cfg):
    cfg = flat_cfg(cfg)
    topic = topic_by_id(cfg, "acme_vuln")
    off = lead_for(cfg, "https://cisa.gov/arch", title="Gateway Arch tours", snippet="St. Louis tickets")
    assert score_lead(off, ScoringContext(), topic, cfg, NOW).tier == TIER_3

    on = lead_for(cfg, "https://cisa.gov/a")
    res = score_lead(on, ScoringContext(mirror_of="ld_original"), topic, cfg, NOW)
    assert res.tier == TIER_3 and "mirror_of:ld_original" in res.reasons[0]


def test_pivot_term_keeps_lead_on_target(cfg):
    cfg = flat_cfg(cfg)
    topic = topic_by_id(cfg, "acme_vuln")
    lead = lead_for(cfg, "https://threatintel.example/x", title="Ember Lynx profile", snippet="actor notes")
    cfg["credibility"]["domains"]["threatintel.example"] = 0.5
    assert score_lead(lead, ScoringContext(), topic, cfg, NOW).reasons[0].startswith("off_target")
    assert score_lead(lead, ScoringContext(extra_terms=("Ember Lynx",)), topic, cfg, NOW).tier == TIER_2


def test_recency_half_life_and_unknown(cfg):
    assert recency("2026-11-21T12:00:00+00:00", NOW, cfg) == 1.0
    assert recency("2026-11-07T12:00:00+00:00", NOW, cfg) == pytest.approx(0.5)  # 14-day half-life
    assert recency("2026-12-01T00:00:00+00:00", NOW, cfg) == 1.0                  # future clamps
    assert recency(None, NOW, cfg) == cfg["scoring"]["unknown_date_recency"]


def test_scoring_is_deterministic(cfg):
    lead = lead_for(cfg, "https://securityweek.com/a")
    topic = topic_by_id(cfg, "acme_vuln")
    ctx = ScoringContext(first_novelty=0.8, distinct_queries=3)
    results = [score_lead(lead, ctx, topic, cfg, NOW) for _ in range(5)]
    assert len({(r.score, r.tier, r.reasons) for r in results}) == 1
    assert 0 <= results[0].score <= 100


# --- investigations: a clue/path term alone doesn't make a hit on-target -------------------

def inv_lead(cfg, topic, url, title, snippet=""):
    from tests.helpers import make_record as mk
    return extract_lead(mk(url, title=title, snippet=snippet, topic_id=topic["id"]), topic, cfg)


def test_clue_term_needs_a_topic_word_in_an_investigation(cfg):
    from pipeline.investigate import topic_from_text
    cfg = flat_cfg(cfg)
    topic = topic_from_text("Oregon data broker registry", cfg)
    ctx = ScoringContext(extra_terms=("Opt Out",))

    def reason(title, snippet=""):
        return score_lead(inv_lead(cfg, topic, "https://data.cms.gov/x", title, snippet), ctx, topic, cfg, NOW).reasons[0]

    assert reason("Medicare Opt Out Affidavits", "provider list").startswith("off_target")   # clue term only
    # the state alone never counts as the topic word (the topic names Oregon, so every Oregon page has it)
    assert reason("Opt Out", "how to leave Oregon mailing lists").startswith("off_target")
    assert not reason("Opt Out", "how to leave Oregon data lists").startswith("off_target")   # + "data"
    assert not reason("Opt Out of brokers").startswith("off_target")      # word start: 'brokers' has 'broker'
    assert reason("Opt Out of metadata sharing").startswith("off_target")  # 'metadata' isn't the word 'data'
    assert reason("Oregon registry news").startswith("off_target")         # topic words without the clue term



@pytest.mark.parametrize("host,primary", [
    ("secure.sos.state.or.us", True), ("www4.cbs.state.or.us", True), ("doj.state.or.us", True),
    ("state.or.us", True), ("agency.state.ny.us", True),
    ("state.oregon.us", False), ("notstate.or.us", False), ("state.or.us.example.com", False), ("or.us", False),
])
def test_state_us_hosts_are_government(cfg, host, primary):
    cred = credibility(host, cfg)
    assert (cred == cfg["credibility"]["verification_primary_default"]) is primary
    assert primary or cred == cfg["credibility"]["default"]


def test_state_us_pattern_is_on_by_default_and_table_still_wins(cfg):
    del cfg["credibility"]["primary_host_patterns"]
    assert credibility("doj.state.or.us", cfg) == 0.95
    cfg["credibility"]["domains"]["doj.state.or.us"] = 0.7   # an explicit table entry beats the pattern
    assert credibility("doj.state.or.us", cfg) == 0.7

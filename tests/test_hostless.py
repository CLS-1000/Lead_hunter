"""Hostless result URLs (http:///go/v1/... from a broken engine) are dropped, counted and never become leads."""

import json

import pytest

from collectors.search_client import SearchClient, normalize_results
from pipeline.config import topic_by_id
from pipeline.extract import extract_lead
from pipeline.investigate import site_key
from pipeline.models import Query
from tests.conftest import ROOT
from tests.helpers import make_record

GOOD = {"url": "https://cisa.gov/a", "title": "Acme Gateway alert", "_raw": {"engine": "bing"}}
HOSTLESS = {"url": "http:///go/v1/AUdhMOfPTNsc", "title": "Acme Gateway mirror", "_raw": {"engine": "brave"}}
RELATIVE = {"url": "/go/v1/AUdh", "title": "Acme Gateway relative", "_raw": {"engine": "brave"}}
NO_URL = {"url": "", "title": "Acme Gateway nothing", "_raw": {"engine": "google"}}


def test_hostless_and_missing_urls_are_dropped_and_counted_per_engine():
    dropped: dict = {}
    out = normalize_results([GOOD, HOSTLESS, RELATIVE, NO_URL], 20, dropped=dropped)
    assert [r.url for r in out] == ["https://cisa.gov/a"]
    assert dropped == {"no_host": {"brave": 2}, "no_url": {"google": 1}}


def test_engine_falls_back_to_unknown():
    dropped: dict = {}
    normalize_results([{"url": "http:///x", "title": "t"}], 20, dropped=dropped)
    assert dropped == {"no_host": {"unknown": 1}}


class Stub:
    name = "stub"

    def search(self, query):
        return [dict(GOOD), dict(HOSTLESS), dict(HOSTLESS)]


def test_client_accumulates_drop_counts_across_queries():
    c = SearchClient(Stub(), rate_limit_per_sec=0, sleep=lambda s: None)
    for i in range(2):
        assert len(c.search(Query(query_id=f"q{i}", topic_id="t", angle="entity", text="x"))) == 1
    assert c.stats["dropped"] == {"no_host": {"brave": 4}}


def test_run_summary_prints_and_ledgers_hostless_counts(tmp_path, capsys):
    import run
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps({"by_term": {"acme gateway": [
        {"url": "https://cisa.gov/a", "title": "Acme Gateway advisory", "snippet": "Acme Gateway CVE-2099-10001"},
        {"url": "http:///go/v1/AUdh", "title": "Acme Gateway advisory copy", "snippet": "x", "engine": "brave"}]}}))
    conf = tmp_path / "config" / "q.yaml"
    conf.parent.mkdir()
    conf.write_text((ROOT / "config" / "queries.yaml").read_text().replace(
        "config/fixtures/sample_results.json", str(fixture)))
    assert run.main(["--config", str(conf), "--mode", "investigate", "--topic", "Acme Gateway", "--no-report"]) == 0
    out = capsys.readouterr().out
    assert "dropped" in out and "no host" in out and "brave" in out

    ledger = [json.loads(line) for line in (tmp_path / "data" / "ledger.jsonl").read_text().splitlines()]
    finished = [e for e in ledger if e["event_type"] == "run_finished"][-1]
    assert finished["payload"]["search"]["dropped"]["no_host"]["brave"] >= 1
    assert all(e["payload"]["lead"]["domain"] for e in ledger if e["event_type"] == "lead_observed")


def test_store_refuses_a_lead_with_an_empty_domain(cfg, store):
    rec = make_record("http:///go/v1/AUdh")
    lead = extract_lead(rec, topic_by_id(cfg, rec.topic_id), cfg)
    assert lead.domain == ""
    before = store.jsonl_path.read_text() if store.jsonl_path.exists() else ""
    with pytest.raises(ValueError, match="empty domain"):
        store.observe(rec, lead, "run_test")
    after = store.jsonl_path.read_text() if store.jsonl_path.exists() else ""
    assert after == before   # nothing appended: the raw hit isn't half-recorded either


def test_site_key_never_groups_empty_domains():
    assert site_key({"domain": "cisa.gov", "lead_id": "ld_1"}) == site_key({"domain": "cisa.gov", "lead_id": "ld_2"})
    assert site_key({"domain": "", "lead_id": "ld_1"}) != site_key({"domain": "", "lead_id": "ld_2"})
    assert site_key({"domain": None, "lead_id": "ld_1"}) != site_key({"domain": "", "lead_id": "ld_2"})

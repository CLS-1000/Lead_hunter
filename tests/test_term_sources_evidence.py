"""Open items from the Phase 2 notes: every evidence line prints, and every term is traceable to its hit."""

from pipeline.models import TIER_1
from report.render_brief import build_brief, render_html, render_markdown
from tests.conftest import NOW
from tests.helpers import ingest, make_record
from tests.test_brief_content import _data, _ld


# 1. the brief prints every evidence line, not the first four -------------------------------------

def test_brief_prints_every_evidence_line():
    ld = _ld("lead_many", "Zeta Registry rules", tier=TIER_1, score=80.0)
    ld["evidence"] = [{"raw_hash": f"{i:02d}" * 32, "query_id": f"inv_zeta_registry:q{i}", "adapter": "brave",
                       "fetched_at": f"2026-11-2{i % 10}T00:00:00+00:00"} for i in range(7)]
    brief = build_brief(_data([ld]), now=NOW)
    prov = brief["signals"][0]["provenance"]
    assert sum(p.startswith("raw ") for p in prov) == 7
    for page in (render_markdown(brief), render_html(brief)):
        for i in range(7):
            assert f"inv_zeta_registry:q{i}" in page


# 2. a term read from a later hit is filed with that hit ----------------------------------------

def test_term_from_a_later_hit_is_traced_to_that_hit(store, cfg):
    url = "https://www.oregonlegislature.gov/bills_laws/Pages/data-brokers.aspx"
    first = make_record(url, title="Data broker registry", snippet="Registry of data brokers in Oregon.",
                        query_id="q_first", fetched_at="2026-11-21T12:00:00+00:00")
    later = make_record(url, title="Data broker registry", snippet="Created by HB 2052 (2023) in Oregon.",
                        query_id="q_later", fetched_at="2026-11-22T12:00:00+00:00")
    lead, _ = ingest(store, cfg, first)
    ingest(store, cfg, later)

    row = store.get_lead(lead.lead_id)
    terms = {r[0] for r in store.db.execute(
        "SELECT term_value FROM lead_terms WHERE lead_id=? AND term_type='identifier'", (lead.lead_id,))}
    bill_terms = {t for t in terms if "2052" in t}
    assert bill_terms, terms                              # the later hit's bill is a term of the lead
    assert "2052" not in row["snippet"]                   # the lead keeps the first hit's snippet

    sources = [s for s in store.term_sources(lead.lead_id) if s["term_value"] in bill_terms]
    assert sources and {s["raw_hash"] for s in sources} == {later.raw_hash}
    assert {s["query_id"] for s in sources} == {"q_later"}
    assert all(s["fetched_at"] == "2026-11-22T12:00:00+00:00" for s in sources)


def test_term_sources_survive_rebuild_index(store, cfg):
    url = "https://www.oregonlegislature.gov/bills_laws/Pages/data-brokers.aspx"
    ingest(store, cfg, make_record(url, snippet="Registry of data brokers.", query_id="q1"))
    ingest(store, cfg, make_record(url, snippet="Created by HB 2052 (2023) in Oregon.", query_id="q2"))
    snap = lambda: sorted(tuple(r) for r in store.db.execute("SELECT * FROM lead_term_sources"))  # noqa: E731
    before = snap()
    assert before
    store.rebuild_index()
    assert snap() == before


# 3. headline fallbacks never start mid-sentence or show a bare file name -------------------------

from pipeline.curate import display_title  # noqa: E402


def test_snippet_cut_off_at_the_front_is_not_a_headline():
    url = "https://www.oregon.gov/dcbs/Pages/data-brokers.aspx"
    assert display_title("1 2 3", url, "… Brokers that collect consumer data must register each year.",
                         "oregon.gov") == "dcbs/Pages/data-brokers.aspx"
    assert display_title("1 2 3", url, "Brokers that collect consumer data must register each year.",
                         "oregon.gov") == "Brokers that collect consumer data must register each year"


def test_file_name_fallback_reads_as_a_document():
    d = "static.nhtsa.gov"
    assert display_title("COPYRIGHT NOTICE", "https://static.nhtsa.gov/odi/tsbs/2025/MC-11014521-0001.pdf", "",
                         d) == "MC-11014521-0001 [PDF]"
    assert display_title("1 2 3", "https://dfr.oregon.gov/docs/data_broker_faq.pdf", "",
                         "dfr.oregon.gov") == "Data broker faq [PDF]"
    assert display_title("1 2 3", "https://example.org/files/right-to-repair-summary.docx", "",
                         "example.org") == "Right to repair summary [DOCX]"

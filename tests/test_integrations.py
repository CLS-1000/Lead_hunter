"""threat-signal-console (both directions), moby-dork compiler, World State Brief output."""

import json
import re
import sqlite3

import pytest

from collectors.source_adapters import ThreatSignalAdapter
from pipeline.models import TIER_3, Query
from pipeline.runner import Runner
from report.export_stix import export_bundle
from report.render_brief import build_brief, collect, render_html, render_markdown
from tests.conftest import NOW

Q = Query(query_id="tsc_signals", topic_id="", angle="source_threat_signal", text="")

# Subset of threat-signal-console's real index schema (store.py) that the adapter reads.
TSC_SCHEMA = """
CREATE TABLE signals (signal_id TEXT PRIMARY KEY, subject_key TEXT, title TEXT, description TEXT, best_tier INT,
  observation_count INT, source_count INT, first_seen TEXT, last_seen TEXT, evaluation_seq INT, state TEXT,
  reason TEXT, evaluation TEXT);
CREATE TABLE observations (observation_id TEXT PRIMARY KEY, signal_id TEXT, source_id TEXT, source_name TEXT,
  source_uri TEXT, source_tier INT, object_key TEXT, subject_key TEXT, title TEXT, description TEXT,
  observed_at TEXT, content_hash TEXT, indicators TEXT, reference_url TEXT, raw TEXT);
CREATE TABLE verdicts (verdict_id TEXT, seq INT, signal_id TEXT, analyst_id TEXT, call TEXT, created_at TEXT);
"""


def make_tsc(tmp_path, *, call=None, extra_obs=()):
    d = tmp_path / "tsc"
    d.mkdir()
    db = sqlite3.connect(d / "index.sqlite")
    db.executescript(TSC_SCHEMA)
    db.execute("INSERT INTO signals VALUES ('sig-1','cve:CVE-2099-10001','CVE-2099-10001','',1,1,1,"
               "'2026-11-18T00:00:00Z','2026-11-18T00:00:00Z',1,'ESCALATED','PASSED_ALL_GATES','{}')")
    db.execute("INSERT INTO signals VALUES ('sig-2','cve:CVE-2099-55555','Unrelated','',2,1,1,"
               "'2026-11-18T00:00:00Z','2026-11-18T00:00:00Z',1,'ESCALATED','PASSED_ALL_GATES','{}')")
    db.execute("INSERT INTO signals VALUES ('sig-3','cve:CVE-2099-10001x','Dropped Acme Gateway','',4,1,1,"
               "'2026-11-18T00:00:00Z','2026-11-18T00:00:00Z',1,'DROPPED','PROVENANCE_BELOW_FLOOR','{}')")
    rows = [
        ("obs-1", "sig-1", "cisa-kev", "CISA KEV", "https://cisa.gov/kev.json", 1, "CVE-2099-10001",
         "cve:CVE-2099-10001", "Acme Gateway auth bypass", "Acme Gateway CVE-2099-10001 exploited",
         "2026-11-18T00:00:00Z", "h1", "[]", "https://nvd.nist.gov/vuln/detail/CVE-2099-10001", "{}"),
        ("obs-2", "sig-2", "osint", "OSINT", "/tmp/x.json", 3, "report--a", "cve:CVE-2099-55555",
         "Unrelated thing", "nothing on the watchlist", "2026-11-18T00:00:00Z", "h2", "[]", None, "{}"),
        ("obs-3", "sig-3", "chatter", "Chatter", "/tmp/c.json", 4, "report--b", "cve:x",
         "Acme Gateway rumor", "Acme Gateway", "2026-11-18T00:00:00Z", "h3", "[]", None, "{}"),
        *extra_obs,
    ]
    db.executemany("INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    if call:
        db.execute("INSERT INTO verdicts VALUES ('v1',9,'sig-1','matt',?, '2026-11-19T00:00:00Z')", (call,))
    db.commit()
    db.close()
    return d


def tsc_cfg(cfg, data_dir, states=None):
    cfg["sources"] = [{"adapter": "threat_signal", "query_id": "tsc_signals", "data_dir": str(data_dir),
                       "states": states or ["ESCALATED", "WATCHED"], "enabled": True}]
    return cfg


# ------------------------------------------------------- threat-signal-console in


def test_tsc_adapter_routes_filters_and_keeps_provenance(cfg, tmp_path):
    d = make_tsc(tmp_path)
    recs = ThreatSignalAdapter(d, watchlist=cfg["watchlist"]).fetch(Q, fetched_at="2026-11-21T00:00:00+00:00")
    assert len(recs) == 1  # unrelated signal unrouted; DROPPED signal filtered by state
    r = recs[0]
    assert r.topic_id == "acme_vuln" and r.adapter == "threat_signal"
    assert r.payload["tsc_observation_id"] == "obs-1"
    meta = r.payload["source_meta"]
    assert meta["credibility"] == 1.0 and meta["tsc_state"] == "ESCALATED" and meta["source_tier"] == 1


def test_tsc_adapter_never_writes(cfg, tmp_path):
    d = make_tsc(tmp_path)
    before = (d / "index.sqlite").read_bytes()
    ThreatSignalAdapter(d, watchlist=cfg["watchlist"]).fetch(Q, fetched_at="2026-11-21T00:00:00+00:00")
    assert (d / "index.sqlite").read_bytes() == before


def test_tsc_unmatched_topic_option(cfg, tmp_path):
    d = make_tsc(tmp_path)
    recs = ThreatSignalAdapter(d, watchlist=cfg["watchlist"], unmatched_topic_id="cti_inbox").fetch(
        Q, fetched_at="2026-11-21T00:00:00+00:00")
    assert sorted(r.topic_id for r in recs) == ["acme_vuln", "cti_inbox"]


def test_tsc_tier1_lead_is_primary_verified(cfg, store, client, tmp_path):
    Runner(tsc_cfg(cfg, make_tsc(tmp_path)), store, client, now=NOW).run("watchlist")
    row = store.db.execute("SELECT * FROM leads WHERE normalized_url LIKE '%nvd.nist.gov%'").fetchone()
    assert row["tier"] == "tier_1_verified" and "CISA KEV" in row["tier_reasons"]


def test_analyst_noise_verdict_discards(cfg, store, client, tmp_path):
    Runner(tsc_cfg(cfg, make_tsc(tmp_path, call="NOISE")), store, client, now=NOW).run("watchlist")
    row = store.db.execute("SELECT * FROM leads WHERE normalized_url LIKE '%nvd.nist.gov%'").fetchone()
    assert row["tier"] == TIER_3 and "analyst_verdict:NOISE" in row["tier_reasons"]


def test_own_export_coming_back_is_skipped(cfg, tmp_path):
    own = ("obs-9", "sig-1", "lead-hunter", "lead_hunter export", "/tmp/lh.json", 3, "report--c",
           "cve:CVE-2099-10001", "Acme Gateway echo", "Acme Gateway", "2026-11-18T00:00:00Z", "h9", "[]",
           "https://securityweek.com/x", json.dumps({"labels": ["lead_hunter", "tier_1_verified"]}))
    d = make_tsc(tmp_path, extra_obs=[own])
    recs = ThreatSignalAdapter(d, watchlist=cfg["watchlist"]).fetch(Q, fetched_at="2026-11-21T00:00:00+00:00")
    assert [r.payload["tsc_observation_id"] for r in recs] == ["obs-1"]


# ------------------------------------------------------ threat-signal-console out


def test_stix_export_shape_ids_and_loop_guard(cfg, store, client, tmp_path):
    cfg = tsc_cfg(cfg, make_tsc(tmp_path))
    Runner(cfg, store, client, now=NOW).run("watchlist")
    out = tmp_path / "x.stix.json"
    stats = export_bundle(store, out)
    bundle = json.loads(out.read_text())
    assert bundle["type"] == "bundle" and stats["exported"] == len(bundle["objects"]) - 1 > 0  # + identity
    assert stats["skipped_loop"] >= 1  # the lead that came from TSC is not sent back
    stix_id = re.compile(r"^report--[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$")
    reports = [o for o in bundle["objects"] if o["type"] == "report"]
    assert len(reports) == stats["exported"]
    for o in reports:
        assert stix_id.match(o["id"]) and o["spec_version"] == "2.1" and o["published"].endswith("Z")
        assert "lead_hunter" in o["labels"]
        assert any(r.get("source_name") == "cve" for r in o["external_references"])
        assert "nvd.nist.gov" not in o["external_references"][0]["url"]  # TSC-sourced lead excluded
    export_bundle(store, tmp_path / "y.stix.json")
    assert json.loads((tmp_path / "y.stix.json").read_text()) == bundle  # deterministic


def test_stix_export_is_valid_stix_21(cfg, store, client, tmp_path):
    """STIX 2.1 requires a report to reference at least one object, and modified >= created."""
    Runner(cfg, store, client, now=NOW).run("watchlist")
    out = tmp_path / "x.stix.json"
    export_bundle(store, out)
    bundle = json.loads(out.read_text())
    ids = {o["id"] for o in bundle["objects"]}
    identities = [o for o in bundle["objects"] if o["type"] == "identity"]
    reports = [o for o in bundle["objects"] if o["type"] == "report"]
    assert len(identities) == 1 and reports
    for o in reports:
        assert o["object_refs"] and set(o["object_refs"]) <= ids
        assert o["created_by_ref"] == identities[0]["id"]
        assert o["modified"] >= o["created"]
    assert not list(tmp_path.glob("*.tmp")) and not list(tmp_path.glob(".*.tmp"))  # temp file renamed away
    stix2 = pytest.importorskip("stix2")  # full check when the reference library is installed
    stix2.parse(bundle, allow_custom=False)


def test_stix_export_never_carries_local_paths(cfg, store, client, tmp_path):
    """A local document's lead is exported by lead_id only: no file:// path leaves the machine."""
    Runner(cfg, store, client, now=NOW).run("watchlist")
    out = tmp_path / "x.stix.json"
    export_bundle(store, out)
    text = out.read_text()
    assert "file:" not in text and str(tmp_path) not in text
    local = [o for o in json.loads(text)["objects"] if o["type"] == "report"
             and o["external_references"][0]["source_name"] == "lead_hunter"]
    assert local  # the fixture's analyst note is still exported, just without its path
    assert "url" not in local[0]["external_references"][0]
    assert local[0]["description"].endswith("local document")


def test_untitled_local_lead_is_named_by_lead_id_not_path(cfg, store, client, tmp_path):
    """A local JSON record with no title must not fall back to its file:// path as the report name."""
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "untitled.json").write_text(json.dumps({"title": "", "text": "Acme Gateway CVE-2099-10001 note"}))
    cfg["sources"] = [{"adapter": "local_documents", "query_id": "local_docs", "topic_id": "acme_vuln",
                       "path": str(docs), "enabled": True}]
    Runner(cfg, store, client, now=NOW).run("watchlist")
    out = tmp_path / "x.stix.json"
    export_bundle(store, out)
    text = out.read_text()
    assert "file:" not in text and str(docs) not in text
    assert not list(tmp_path.glob(".*.tmp"))


def test_empty_export_has_no_identity(store, tmp_path):
    out = tmp_path / "empty.stix.json"
    assert export_bundle(store, out)["exported"] == 0
    assert json.loads(out.read_text())["objects"] == []


# ------------------------------------------------------------ World State Brief


@pytest.fixture
def brief(cfg, store, client):
    Runner(cfg, store, client, now=NOW).run("watchlist")
    Runner(cfg, store, client, now=NOW).run("pivot", top_pivots=3)
    return build_brief(collect(store), now=NOW)


def test_brief_masthead_and_sections(brief):
    md, page = render_markdown(brief), render_html(brief)
    assert md.startswith("# NOTITIA CIVICA NEWSROOM\n## WORLD STATE BRIEF")
    assert f"Brief ID {brief['brief_id']}" in md and brief["brief_id"] in page
    order = [md.index(f"## {h}") for h in ("BOTTOM LINE", "STATUS", "SIGNALS", "DISCARDED", "LEADS", "SOURCES")]
    assert order == sorted(order)
    for section in ("Signals", "Discarded", "Leads", "Sources"):  # running head carries each later section's name
        assert f"Notitia Civica Newsroom · World State Brief · {section}" in page
    assert "#F7F4EC" in page and "column-count: 3" in page and "break-inside: avoid" in page


def _masthead(page):
    return page[page.index('<header class="masthead"'):page.index("</header>") + len("</header>")]


def test_masthead_has_one_static_inline_globe(brief):
    import re
    head = _masthead(render_html(brief))
    assert head.count("<svg") == 1 and head.count("</svg>") == 1
    svg = head[head.index("<svg"):head.index("</svg>")]
    assert head.index("<svg") < head.index("NOTITIA CIVICA NEWSROOM")      # left of the name block
    assert 'height="48"' in svg
    for banned in ("<script", "<animate", "<set ", "animation", "@keyframes", "transition", "on"):
        if banned == "on":
            assert not re.search(r"\son[a-z]+\s*=", svg)                 # no event handlers either
        else:
            assert banned not in svg.casefold()
    # no external references: no URLs, no href/xlink, no <use>, no <image>, no imported CSS or fonts
    assert not re.search(r"https?:|//|href|<use|<image|@import|url\(|<link|<style", svg, re.IGNORECASE)
    # the geometry asked for: globe r=72, meridian ellipses rx 24 and 50, orbit rotated -20
    assert 'r="72"' in svg and 'rx="24"' in svg and 'rx="50"' in svg and "rotate(-20" in svg


def test_globe_is_page_one_only_and_markdown_is_unchanged(brief):
    page, md = render_html(brief), render_markdown(brief)
    assert page.count("<svg") == 1 + (1 if brief.get("web") else 0)   # not repeated in running heads
    for head in page.split('class="runhead"')[1:]:
        assert "<svg" not in head[:head.index("</div>")]
    assert "<svg" not in md and "globe" not in md.casefold()


def test_brief_text_identical_in_markdown_and_html(brief):
    """Layout never cuts or rewords: every signal, lead prompt and source line appears verbatim in both."""
    import html as h
    md, page = render_markdown(brief), h.unescape(render_html(brief))
    pieces = [s["what"] for s in brief["signals"]] + [ld["prompt"] for ld in brief["leads"]] + brief["bottom_line"]
    assert pieces
    for p in pieces:
        assert p in md and p in page


def test_leads_are_paste_ready_prompts(brief):
    assert brief["leads"]
    for ld in brief["leads"]:
        p = ld["prompt"]
        assert "Scope:" in p and "Check:" in p and "Confirmed if" in p and "Ruled out if" in p


def test_brief_is_deterministic(cfg, store, client):
    Runner(cfg, store, client, now=NOW).run("watchlist")
    a = render_html(build_brief(collect(store), now=NOW))
    b = render_html(build_brief(collect(store), now=NOW))
    assert a == b  # same store + same time -> byte-identical brief

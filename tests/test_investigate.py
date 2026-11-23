"""Investigate mode: topic -> leads -> picks -> clues -> picks -> two paths -> web."""

import html as h
import json
from datetime import timedelta

from pipeline.investigate import Investigation, topic_from_text
from pipeline.models import TIER_1, TIER_2
from report.render_brief import build_brief, build_web, collect, render_html, render_markdown
from tests.conftest import NOW


def run_inv(cfg, store, client, topic="Acme Gateway", at=NOW, **kw):
    inv = Investigation(cfg, store, client, topic, now=at, **kw)
    return inv, inv.run()


def test_topic_from_text(cfg):
    t = topic_from_text("  Acme Gateway  CVE-2099-10001 exploitation ", cfg)
    assert t["id"] == "inv_acme_gateway_cve_2099_10001_exploitation"
    assert t["identifiers"] == ["CVE-2099-10001"]
    assert t["entities"] == ["Acme Gateway CVE-2099-10001 exploitation"]
    assert "Acme" in t["all_words"] and "the" not in t["all_words"]


def test_three_rounds_and_picks_are_logged(cfg, store, client):
    inv, st = run_inv(cfg, store, client)
    assert len(st.picked_leads) == 4
    assert all(p["tier"] in (TIER_1, TIER_2) for p in st.picked_leads)
    order = [(p["tier"] != TIER_1, -p["score"]) for p in st.picked_leads]
    assert order == sorted(order)  # verified first, then by score
    assert st.clues and all(c["parent_lead_id"] in {p["lead_id"] for p in st.picked_leads} for c in st.clues)
    assert 0 < len(st.picked_clues) <= 3
    # exactly two paths per picked clue: official record + independent coverage
    for c in st.picked_clues:
        kinds = sorted(p["path"] for p in st.paths if p["term"] == c["term"])
        assert kinds == ["corroboration", "primary"]
    picks = {r["round"] for r in store.db.execute("SELECT round FROM picks WHERE inv_id=?", (inv.inv_id,))}
    assert picks == {"leads", "clues"}
    reasons = [r[0] for r in store.db.execute("SELECT reason FROM picks")]
    assert all(r.startswith("#") for r in reasons)  # every pick states its rule


def test_topic_terms_are_not_clues(cfg, store, client):
    _, st = run_inv(cfg, store, client)
    assert not {c["term"].casefold() for c in st.clues} & {"acme gateway", "acme", "gateway"}


def test_clue_without_new_evidence_is_not_followed(cfg, store, client):
    _, st = run_inv(cfg, store, client, pick_clues=10)
    followed = {c["query_id"] for c in st.picked_clues}
    for c in st.clues:
        if c["query_id"] in followed:
            continue
        rows = store.db.execute(
            """SELECT 1 FROM leads WHERE tier IN (?,?) AND lead_id != ? AND EXISTS
               (SELECT 1 FROM json_each(leads.query_ids) WHERE value = ?)""",
            (TIER_1, TIER_2, c["parent_lead_id"], c["query_id"])).fetchall()
        assert not rows  # only clues with nothing usable behind them are left unfollowed


def test_path_results_link_back_to_their_clue(cfg, store, client):
    _, st = run_inv(cfg, store, client)
    assert st.paths
    hop2 = list(store.db.execute("SELECT * FROM leads WHERE hop = 2"))
    assert hop2 and all(r["parent_lead_id"] for r in hop2)


def test_going_again_digs_outward(cfg, store, client):
    _, first = run_inv(cfg, store, client)
    _, second = run_inv(cfg, store, client, at=NOW + timedelta(hours=2))
    a = {p["lead_id"] for p in first.picked_leads}
    b = {p["lead_id"] for p in second.picked_leads}
    assert b and not a & b                      # never re-follows a lead
    assert any(p["hop"] >= 1 for p in second.picked_leads)  # follows earlier findings
    issued = [r[0] for r in store.db.execute("SELECT query_id FROM pivots")]
    assert len(issued) == len(set(issued))      # no clue or path searched twice


def test_investigation_is_deterministic(cfg, client, tmp_path):
    from pipeline.store import Store
    outs = []
    for i in range(2):
        s = Store(tmp_path / f"l{i}.jsonl", tmp_path / f"i{i}.sqlite")
        _, st = run_inv(cfg, s, client)
        outs.append(json.dumps([st.picked_leads, st.clues, st.picked_clues, st.paths], sort_keys=True))
        s.close()
    assert outs[0] == outs[1]


def test_web_and_brief(cfg, store, client):
    inv, st = run_inv(cfg, store, client)
    run_inv(cfg, store, client, at=NOW + timedelta(hours=2))
    web = build_web(store, inv.inv_id)
    kinds = {n["kind"] for n in web["nodes"].values()}
    assert kinds >= {"topic", "lead", "clue", "path", "finding"}
    ids = set(web["nodes"])
    assert all(e["src"] in ids and e["dst"] in ids for e in web["edges"])
    brief = build_brief(collect(store, topic_id=inv.inv_id), now=NOW, title="Investigation: Acme Gateway", web=web)
    md, page = render_markdown(brief), h.unescape(render_html(brief))
    assert "## WEB OF POSSIBILITIES" in md and "<svg" in page
    assert "World State Brief · Web of Possibilities" in page
    for _, text in brief["web"]["trail"]:
        assert text in md and text in page     # full trail text in both, nothing cut
    assert f'Topic: {web["topic"]}' in md


def test_investigation_survives_index_rebuild(cfg, store, client):
    inv, _ = run_inv(cfg, store, client)
    before = json.dumps(build_web(store, inv.inv_id), sort_keys=True, default=str)
    store.rebuild_index()
    assert json.dumps(build_web(store, inv.inv_id), sort_keys=True, default=str) == before


# --- fix 4: round-1 official-site search uses the topic's words unquoted -----------------

def round1_queries(cfg, topic_text):
    from pipeline.config import build_watchlist_queries
    t = topic_from_text(topic_text, cfg)
    return {q.angle: q.text for q in build_watchlist_queries({**cfg, "watchlist": [t]}, NOW)}


def test_official_search_uses_unquoted_topic_words(cfg):
    qs = round1_queries(cfg, "Oregon data broker registry")
    assert qs["official_words"] == "Oregon data broker registry site:.gov"
    assert "official" not in qs                          # the exact-phrase .gov search is replaced
    assert qs["entity"] == '"Oregon data broker registry"'  # the other angles keep the exact phrase


def test_official_search_keeps_quoted_phrases_and_multi_word_states(cfg):
    assert round1_queries(cfg, 'Oregon "data broker" registry')["official_words"] == \
        'Oregon "data broker" registry site:.gov'
    assert round1_queries(cfg, "the New York data broker law")["official_words"] == \
        '"New York" data broker law site:.gov'          # stopword dropped, state kept whole


def test_quotes_in_topic_only_group_words(cfg):
    a, b = topic_from_text("Oregon data broker registry", cfg), topic_from_text('Oregon "data broker" registry', cfg)
    assert a["id"] == b["id"] and a["entities"] == b["entities"] and a["all_words"] == b["all_words"]


# --- fix 5: clue filter -----------------------------------------------------------------

class TinyBackend:
    """Two on-target .gov pages for round 1; nothing for anything else."""
    name = "tiny"
    PAGES = [
        {"url": "https://cisa.gov/a", "title": "Zeta Registry notice", "published_at": None,
         "snippet": "Zeta Registry update. Opt Out of mailings. Marlow Systems filed HB 12. Quill Partners also."},
        {"url": "https://cisa.gov/b", "title": "Zeta Registry filing", "published_at": None,
         "snippet": "Zeta Registry again. Opt Out here. Marlow Systems filed a second time."},
    ]

    def search(self, query):
        return [dict(p) for p in self.PAGES] if "zeta registry" in query.text.casefold() else []


def test_clue_filter_drops_stop_phrases_and_single_carrier_names(cfg, store):
    from collectors.search_client import SearchClient
    client = SearchClient(TinyBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    _, st = run_inv(cfg, store, client, topic="Zeta Registry", clues_per_lead=10)
    terms = {c["term"] for c in st.clues}
    assert "Marlow Systems" in terms     # named in 2 usable leads
    assert "Quill Partners" not in terms  # named in only 1
    assert "Opt Out" not in terms         # in 2 leads, but a stop phrase
    assert "HB 12" in terms               # identifiers aren't subject to the name filter


def test_clue_filter_is_configurable(cfg, store):
    from collectors.search_client import SearchClient
    cfg["investigate"]["min_clue_carriers"] = 1
    cfg["investigate"]["clue_stop_phrases"] = []
    client = SearchClient(TinyBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    _, st = run_inv(cfg, store, client, topic="Zeta Registry", clues_per_lead=10)
    assert {"Quill Partners", "Opt Out"} <= {c["term"] for c in st.clues}


# --- fix 6: at most one lead per site in each pick round -------------------------------

class OneSiteBackend:
    """Round 1: three pages on cisa.gov and one on nvd.nist.gov. Clue searches: HB 12 and HB 14
    find only cisa.gov pages, HB 13 finds one on cisa.gov and one on nvd.nist.gov."""
    name = "one-site"

    @staticmethod
    def page(url, extra=""):
        # text differs per URL, or a second site's copy would be discarded as a mirror
        return {"url": url, "title": f"Zeta Registry {extra}".strip(), "published_at": None,
                "snippet": f"Zeta Registry record {extra} from {url}".strip()}

    def search(self, query):
        t = query.text.casefold()
        if '"hb 12"' in t:
            return [self.page("https://cisa.gov/hb12", "HB 12")]
        if '"hb 13"' in t:
            return [self.page("https://cisa.gov/hb13", "HB 13"), self.page("https://nvd.nist.gov/hb13", "HB 13")]
        if '"hb 14"' in t:
            return [self.page("https://cisa.gov/hb14", "HB 14")]
        if "zeta registry" in t:
            return [self.page("https://cisa.gov/a", "HB 12 HB 13 HB 14"), self.page("https://cisa.gov/b", "b"),
                    self.page("https://cisa.gov/c", "c"), self.page("https://nvd.nist.gov/x", "x")]
        return []


def test_one_lead_per_site_in_each_pick_round(cfg, store):
    from collectors.search_client import SearchClient
    client = SearchClient(OneSiteBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    _, st = run_inv(cfg, store, client, topic="Zeta Registry", pick_leads=3, clues_per_lead=5, pick_clues=10)

    lead_sites = [store.get_lead(p["lead_id"])["domain"] for p in st.picked_leads]
    assert sorted(lead_sites) == ["cisa.gov", "nvd.nist.gov"]   # 3 cisa.gov leads, only one picked

    assert {c["term"] for c in st.clues} >= {"HB 12", "HB 13", "HB 14"}
    best = [store.get_lead(c["best_lead_id"]) for c in st.picked_clues]
    assert best
    for host in {b["domain"] for b in best}:
        on_host = [b for b in best if b["domain"] == host]
        assert len(on_host) <= 3                                             # tier 1: up to 3 per site
        assert all(b["tier"] == TIER_1 for b in on_host) or len(on_host) == 1  # tier 2: one per site
    assert all(c["reason"].endswith("(tier 1 first, round-robin by site, up to 3 per site; then tier 2, one per site)")
               for c in st.picked_clues)


def test_finished_at_is_the_real_finish_time_not_the_pinned_now(cfg, store, client):
    from datetime import UTC, datetime
    before = datetime.now(UTC).replace(microsecond=0)
    inv, _ = run_inv(cfg, store, client)            # "now" pinned to NOW, in the past
    row = store.db.execute("SELECT started_at, finished_at FROM runs WHERE run_id=?", (inv.runner.run_id,)).fetchone()
    assert row["started_at"] == NOW.isoformat()      # scoring time stays pinned
    assert datetime.fromisoformat(row["finished_at"]) >= before > NOW


# --- name clues made only of topic words are skipped -------------------------------------------

def test_only_topic_words_detection(cfg, store, client):
    inv = Investigation(cfg, store, client, "Oregon data broker registry", now=NOW)
    for name in ("Data Broker", "Data Brokers", "Oregon Data Broker", "The Data Registry"):
        assert inv._only_topic_words(name), name
    for name in ("Data Axle", "Marlow Systems", "Broker Tracker"):
        assert not inv._only_topic_words(name), name


class TopicWordsBackend:
    """Round 1: two pages that both name "Registry Zeta" (only topic words) and "Marlow Systems"."""
    name = "topic-words"

    def search(self, query):
        if "zeta registry" not in query.text.casefold():
            return []
        return [{"url": f"https://cisa.gov/{i}", "title": f"Zeta Registry {i}", "published_at": None,
                 "snippet": f"Zeta Registry page {i}. Registry Zeta again. Marlow Systems filed it."} for i in "ab"]


def test_name_clue_made_only_of_topic_words_is_never_searched(cfg, store):
    from collectors.search_client import SearchClient
    client = SearchClient(TopicWordsBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    _, st = run_inv(cfg, store, client, topic="Zeta Registry", clues_per_lead=10)
    terms = {c["term"] for c in st.clues}
    assert "Marlow Systems" in terms and "Registry Zeta" not in terms


# --- one per site, except tier 1: up to 3 verified leads per host -------------------------------

class VerifiedRepoBackend:
    """Four tier-1 documents on one host (like OLIS under /liz/), a tier-2 page there, one elsewhere."""
    name = "verified-repo"

    def search(self, query):
        if "zeta registry" not in query.text.casefold():
            return []
        pages = [{"url": f"https://cisa.gov/p{i}", "title": f"Zeta Registry HB {10*i+1} HB {10*i+2} HB {10*i+3}",
                  "snippet": f"Zeta Registry record {i} from cisa", "published_at": "2026-11-20T00:00:00Z"}
                 for i in range(1, 5)]
        return pages + [
            {"url": "https://cisa.gov/plain", "title": "Zeta Registry plain", "snippet": "Zeta Registry plain page"},
            {"url": "https://nvd.nist.gov/x", "title": "Zeta Registry nvd", "snippet": "Zeta Registry nvd page"}]


def test_tier1_leads_share_a_host_up_to_three_tier2_keeps_one_per_site(cfg, store):
    from collectors.search_client import SearchClient
    client = SearchClient(VerifiedRepoBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    _, st = run_inv(cfg, store, client, topic="Zeta Registry", pick_leads=6)
    picked = {store.get_lead(p["lead_id"])["normalized_url"]: p["tier"] for p in st.picked_leads}
    cisa = {u for u in picked if u.startswith("https://cisa.gov/p")}
    assert len(cisa) == 3 and "https://cisa.gov/p1" in cisa             # cap of 3 tier-1 per host (p2-p4 tie)
    assert all(picked[u] == TIER_1 for u in cisa)
    assert picked.get("https://nvd.nist.gov/x") == TIER_2                # tier 2 on a fresh host
    assert "https://cisa.gov/plain" not in picked and len(picked) == 4   # tier 2 on a host already picked
    assert all("round-robin by site, up to 3 per site" in p["reason"] for p in st.picked_leads)



# --- legal boilerplate never becomes a clue ----------------------------------------------------

def test_legal_boilerplate_is_never_a_clue_name(cfg, store, client):
    inv = Investigation(cfg, store, client, "Oregon data broker registry", now=NOW)
    for v in ("AN ACT", "An Act", "BE IT ENACTED", "Be It Enacted By", "ENROLLED", "Enrolled Senate",
              "SECTION", "Section Two", "EFFECTIVE DATE", "Effective Date Of", "Relating To", "Declaring An Emergency",
              "Legislative Assembly", "Sponsored By"):
        assert inv._is_boilerplate(v), v
    for v in ("Marlow Systems", "Data Axle", "Sectional Sofa Co"):
        assert not inv._is_boilerplate(v), v


class BoilerplateBackend:
    """Two session-law pages full of boilerplate, both also naming Marlow Systems."""
    name = "boilerplate"

    def search(self, query):
        if "zeta registry" not in query.text.casefold():
            return []
        return [{"url": f"https://cisa.gov/law{i}", "title": f"Zeta Registry law {i}", "published_at": None,
                 "snippet": f"Zeta Registry {i}. AN ACT. BE IT ENACTED BY THE People. EFFECTIVE DATE July. "
                            f"Enrolled Senate copy. Section Two applies. Marlow Systems filed."} for i in "ab"]


def test_boilerplate_names_are_never_searched_as_clues(cfg, store):
    from collectors.search_client import SearchClient
    client = SearchClient(BoilerplateBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    inv, st = run_inv(cfg, store, client, topic="Zeta Registry", clues_per_lead=20)
    terms = {c["term"] for c in st.clues}
    assert "Marlow Systems" in terms
    assert not [t for t in terms if inv._is_boilerplate(t)], terms


# --- round-robin by host: each tier-1 host gets a pick before any host gets a second -------------

class TwoVerifiedHostsBackend:
    """Like OLIS x3 + DFR x1: three tier-1 docs on one host, one lower-scoring tier-1 doc on another."""
    name = "two-hosts"

    def search(self, query):
        if "zeta registry" not in query.text.casefold():
            return []
        repo = [{"url": f"https://cisa.gov/p{i}", "title": f"Zeta Registry HB {10*i+1} HB {10*i+2} HB {10*i+3}",
                 "snippet": f"Zeta Registry record {i} from the repository", "published_at": "2026-11-20T00:00:00Z"}
                for i in range(1, 4)]
        return repo + [{"url": "https://nvd.nist.gov/one", "title": "Zeta Registry HB 99",
                        "snippet": "Zeta Registry agency page", "published_at": "2026-11-20T00:00:00Z"}]


def test_round_robin_by_host_gives_the_second_tier1_host_a_pick(cfg, store):
    from collectors.search_client import SearchClient
    client = SearchClient(TwoVerifiedHostsBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    _, st = run_inv(cfg, store, client, topic="Zeta Registry", pick_leads=3)
    leads = {r["normalized_url"]: r for r in store.db.execute("SELECT * FROM leads WHERE hop=0")}
    other = leads["https://nvd.nist.gov/one"]
    repo = [r for u, r in leads.items() if u.startswith("https://cisa.gov/")]
    assert other["tier"] == TIER_1 and all(r["tier"] == TIER_1 for r in repo)
    assert all(other["score"] < r["score"] for r in repo)       # by score alone it would be left out
    picked = [store.get_lead(p["lead_id"])["normalized_url"] for p in st.picked_leads]
    assert "https://nvd.nist.gov/one" in picked and len(picked) == 3
    assert picked[1] == "https://nvd.nist.gov/one"              # second pick: the other host's first


def test_tier2_is_never_picked_while_an_available_tier1_lead_is_unpicked(cfg, store):
    from collections import Counter
    from collectors.search_client import SearchClient
    from pipeline.investigate import TIER1_PER_SITE
    # cisa.gov: four tier-1 docs + a tier-2 page; nvd.nist.gov: a tier-2 page
    client = SearchClient(VerifiedRepoBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    _, st = run_inv(cfg, store, client, topic="Zeta Registry", pick_leads=6)
    order = [store.get_lead(p["lead_id"]) for p in st.picked_leads]
    tiers = [r["tier"] for r in order]
    assert tiers == sorted(tiers, key=lambda t: t != TIER_1)             # every tier-1 pick before any tier 2
    picked_ids = {r["lead_id"] for r in order}
    per_host = Counter(r["domain"] for r in order if r["tier"] == TIER_1)
    if TIER_2 in tiers:
        unpicked_t1 = [r for r in store.db.execute("SELECT * FROM leads WHERE hop=0 AND tier=?", (TIER_1,))
                       if r["lead_id"] not in picked_ids]
        assert all(per_host[r["domain"]] >= TIER1_PER_SITE for r in unpicked_t1)   # only cap-blocked ones left
    assert [r["normalized_url"] for r in order][-1] == "https://nvd.nist.gov/x"   # tier 2 on a fresh site, last


def test_clue_picks_take_tier1_findings_before_tier2(cfg, store):
    from collectors.search_client import SearchClient
    client = SearchClient(OneSiteBackend(), rate_limit_per_sec=0, sleep=lambda s: None)
    _, st = run_inv(cfg, store, client, topic="Zeta Registry", pick_leads=3, clues_per_lead=5, pick_clues=10)
    tiers = [store.get_lead(c["best_lead_id"])["tier"] for c in st.picked_clues]
    assert tiers and tiers == sorted(tiers, key=lambda t: t != TIER_1)


def test_pick_leads_defaults_to_four(cfg, store, client):
    from tests.conftest import ROOT
    import yaml
    assert yaml.safe_load((ROOT / "config" / "queries.yaml").read_text())["investigate"]["pick_leads"] == 4
    cfg["investigate"].pop("pick_leads")
    assert Investigation(cfg, store, client, "Acme Gateway", now=NOW).pick_leads_n == 4   # code default too


# --- clue dedupe by bill identity -------------------------------------------------------------

class BillFormsBackend:
    """Round 1: Oregon pages naming HB 2052 with and without its session (and optionally another
    session). Every page is on-target, so each bill form becomes a clue candidate."""
    name = "bill-forms"

    def __init__(self, sessions=("2023",)):
        self.sessions = sessions

    def search(self, query):
        t = query.text.casefold()
        if "zeta registry" not in t or "2052" in t:
            return []
        pages = [{"url": "https://cisa.gov/bare", "title": "Oregon Zeta Registry HB 2052",
                  "snippet": "Oregon Zeta Registry: HB 2052 would create it.", "published_at": None}]
        for s in self.sessions:
            pages.append({"url": f"https://nvd.nist.gov/{s}", "title": f"Oregon Zeta Registry HB 2052 ({s})",
                          "snippet": f"Oregon Zeta Registry under HB 2052 ({s}).", "published_at": None})
        return pages


def _bill_clues(cfg, store, sessions):
    from collectors.search_client import SearchClient
    client = SearchClient(BillFormsBackend(sessions), rate_limit_per_sec=0, sleep=lambda s: None)
    _, st = run_inv(cfg, store, client, topic="Oregon Zeta Registry", clues_per_lead=10)
    return sorted(c["term"] for c in st.clues if "2052" in c["term"])


def test_bill_clue_without_session_is_dropped_when_one_session_form_exists(cfg, store):
    assert _bill_clues(cfg, store, ("2023",)) == ["OR HB 2052 (2023)"]


def test_bill_clue_forms_with_two_sessions_are_all_kept(cfg, store):
    assert _bill_clues(cfg, store, ("2021", "2023")) == ["OR HB 2052", "OR HB 2052 (2021)", "OR HB 2052 (2023)"]

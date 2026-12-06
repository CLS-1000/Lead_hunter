"""Investigate a topic: leads -> picks -> clues -> picks -> two search paths per clue.

    Round 1  LEADS   search the topic from several angles; score everything.
    pick     the strongest leads (verified before unverified, then score).
    Round 2  CLUES   from each picked lead, take the identifiers / names / sites it
                     mentions that the topic didn't, and search each one.
    pick     the clues whose searches came back with scored (tier 1/2) evidence.
    Round 3  PATHS   two searches per picked clue:
                       primary       -> the official record (gov sites, PDFs)
                       corroboration -> independent coverage tying clue to topic

Every pick is a stated rule, logged to the ledger with its reason, so the brief
can show why the trail went where it did. Re-running the same topic goes again:
clues and paths already searched are skipped, so the next run digs to the next
ones. Nothing here guesses; a clue with no evidence behind it is not followed.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from collectors.search_client import SearchClient
from pipeline.bills import compatible, parse_bill, qualify_identifiers, session_year
from pipeline.canonical import normalize_identifier, short_id
from pipeline.code_citations import find_citations
from pipeline.config import build_watchlist_queries
from pipeline.curate import curate_store
from pipeline.extract import DEFAULT_ID_PATTERNS, find_identifiers
from pipeline.federal_bills import parse_federal
from pipeline.federal_bills import search_text as federal_search_text
from pipeline.models import TIER_1, TIER_2, Query
from pipeline.runner import Runner, RunStats, record_failure
from pipeline.store import Store
from pipeline.us_states import STATES, find_state, state_query_term

STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "into", "about", "what", "who", "how", "why", "are",
    "was", "were", "has", "have", "had", "its", "their", "his", "her", "of", "in", "on", "at", "to", "by", "or",
    "an", "a", "is", "be", "as", "vs", "versus",
}
TIER_ORDER = {TIER_1: 0, TIER_2: 1}
# Generic web-page verbs the capitalized-phrase pass picks up as "names". Never clues.
DEFAULT_CLUE_STOP_PHRASES = (
    "Opt Out", "Opt In", "Look Up", "Sign Up", "Sign In", "Log In", "Log Out", "Learn More", "Read More",
    "See More", "Show More", "Find Out", "Find Out More", "Click Here", "Contact Us", "About Us", "Get Started",
    "Subscribe Now", "Download Now", "Apply Now", "Join Now", "Shop Now", "Check Out", "Go Back", "Skip To",
    "Read Full", "Learn How", "Get Help", "Search Results",
)
# Legal boilerplate from bills, session laws and rules. Matched anywhere in a name at word
# boundaries ("BE IT ENACTED BY THE", "Enrolled Senate"), not only as the whole name.
DEFAULT_CLUE_BOILERPLATE = (
    "an act", "be it enacted", "enrolled", "engrossed", "section", "effective date", "relating to",
    "declaring an emergency", "emergency clause", "legislative assembly", "regular session", "special session",
    "sponsored by", "introduced by", "be it resolved", "whereas", "now therefore", "printed pursuant",
    "fiscal impact", "revenue impact", "measure summary",
)
DEFAULT_PATHS = {
    "primary": '"{term}" (site:.gov OR filetype:pdf)',
    "primary_bill": '"{term}" {state} (site:.gov OR filetype:pdf)',  # bill clue when the topic names a state
    "corroboration": '"{term}" {topic}',
    "primary_domain": "site:{term} filetype:pdf",
}


def site_key(row: Any) -> str:
    """The site a lead counts against for one-per-site picks. A lead with no domain is
    its own site, so empty domains can never be grouped (the store refuses them anyway)."""
    return row["domain"] or f"(no domain:{row['lead_id']})"


TIER1_PER_SITE = 3
SITE_RULE = f"tier 1 first, round-robin by site, up to {TIER1_PER_SITE} per site; then tier 2, one per site"


def tier_first_round_robin(items: list[Any], limit: int, candidates) -> list[tuple[Any, Any]]:
    """Pick up to `limit` items, each standing on one candidate lead (`candidates(item)`, best first).
    1. Tier 1 first, round-robin by site: every site's first tier-1 pick before any site's second,
       up to TIER1_PER_SITE per site; within a pass, in the items' own (score) order.
    2. Only if picks remain: tier 2, one per site, on sites with no pick yet, in order.
    So a tier-2 lead is never picked while an unpicked tier-1 lead is still allowed."""
    sites: dict[str, int] = {}
    out: list[tuple[Any, Any]] = []
    used: set[int] = set()
    for n in range(TIER1_PER_SITE):
        for i, item in enumerate(items):
            if len(out) >= limit:
                return out
            if i in used:
                continue
            lead = next((c for c in candidates(item) if c["tier"] == TIER_1 and sites.get(site_key(c), 0) == n), None)
            if lead is not None:
                used.add(i)
                sites[site_key(lead)] = n + 1
                out.append((item, lead))
    for i, item in enumerate(items):
        if len(out) >= limit:
            break
        if i in used:
            continue
        lead = next((c for c in candidates(item) if c["tier"] != TIER_1 and site_key(c) not in sites), None)
        if lead is not None:
            used.add(i)
            sites[site_key(lead)] = 1
            out.append((item, lead))
    return out


def _fold(phrase: str) -> str:
    return " ".join(phrase.casefold().split())


WORD_RE = re.compile(r"[A-Za-z0-9][\w.&'-]*")


def _significant(w: str) -> bool:
    return w.casefold() not in STOPWORDS and len(w) > 2


def official_terms(raw: str, state: str | None) -> str:
    """The topic as unquoted significant words for the round-1 official-site search.
    Phrases quoted in the topic stay quoted ('Oregon "data broker" registry'), and so does
    a multi-word state name ("New York"); everything else goes in as plain words."""
    units = [r'"[^"]+"'] + ([re.escape(state)] if state and " " in state else [])
    out: list[str] = []
    for part in re.split("(" + "|".join(units) + ")", raw, flags=re.IGNORECASE):
        if not part:
            continue
        if part.startswith('"') and part.endswith('"') and len(part) > 2:
            unit = '"' + " ".join(part[1:-1].split()) + '"'
        elif state and part.casefold() == state.casefold() and " " in state:
            unit = f'"{state}"'
        else:
            for w in WORD_RE.findall(part):
                if _significant(w) and w not in out:
                    out.append(w)
            continue
        if unit not in out:
            out.append(unit)
    return " ".join(out)


def topic_from_text(text: str, cfg: dict[str, Any]) -> dict[str, Any]:
    raw = " ".join(text.split())          # as typed, quotes kept (they group words for the official search)
    text = " ".join(raw.replace('"', " ").split())
    if not text:
        raise ValueError("topic is empty")
    patterns = cfg.get("extract", {}).get("identifier_patterns") or DEFAULT_ID_PATTERNS
    idents = [v for _, v in qualify_identifiers(find_identifiers(text, patterns), text)]
    idents += [v for _, v in find_citations(text, cfg.get("extract", {}).get("code_citations", ["or"]))]
    words = []
    for w in WORD_RE.findall(text):
        if _significant(w) and w not in words:
            words.append(w)
    state = find_state(text)
    slug = re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")[:40] or short_id(text)
    return {
        "id": f"inv_{slug}",
        "topic": text,
        "entities": [text],
        "keywords": words,
        "all_words": words,          # on-target if every significant word appears
        "identifiers": idents,
        "state": state,              # US state the topic names, or None; bill numbers are tied to it
        "official_terms": official_terms(raw, state),   # round-1 official-site search, words unquoted
        "formats": ["pdf"],
        "target_domains": [],
        "angles": ["entity", "identifier", "filetype", "official_words", "delta"],
        "investigation": True,
    }


@dataclass
class InvestigationStats:
    inv_id: str
    run_id: str
    rounds: dict[str, RunStats] = field(default_factory=dict)
    picked_leads: list[dict[str, Any]] = field(default_factory=list)
    clues: list[dict[str, Any]] = field(default_factory=list)
    picked_clues: list[dict[str, Any]] = field(default_factory=list)
    paths: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "inv_id": self.inv_id,
            "rounds": {k: v.as_dict() for k, v in self.rounds.items()},
            "picked_leads": len(self.picked_leads),
            "clues": len(self.clues),
            "picked_clues": len(self.picked_clues),
            "paths": len(self.paths),
        }


def _has_one_session_form(value: str, pool: set[str]) -> bool:
    """A bill clue with no session is the same bill as a session form when exactly one session
    of it is in play. Two or more sessions: it could be either, so it stays (no guessing)."""
    p = parse_bill(value)
    if not p or p[2] is not None:
        return False
    sessions = {parse_bill(v)[2] for v in pool if parse_bill(v)[2] and compatible(value, v)}
    return len(sessions) == 1


class Investigation:
    def __init__(self, cfg: dict[str, Any], store: Store, client: SearchClient, topic: str, *,
                 now: datetime | None = None, pick_leads: int | None = None, clues_per_lead: int | None = None,
                 pick_clues: int | None = None, compiler=None):
        icfg = cfg.get("investigate", {})
        self.topic = topic_from_text(topic, cfg)
        self.inv_id = self.topic["id"]
        self.pick_leads_n = pick_leads or int(icfg.get("pick_leads", 4))
        self.clues_per_lead = clues_per_lead or int(icfg.get("clues_per_lead", 3))
        self.pick_clues_n = pick_clues or int(icfg.get("pick_clues", 3))
        self.clue_stop = {_fold(x) for x in icfg.get("clue_stop_phrases", DEFAULT_CLUE_STOP_PHRASES)}
        self.clue_boilerplate = [re.compile(r"(?<![0-9a-z])" + re.escape(_fold(x)) + r"(?![0-9a-z])")
                                 for x in icfg.get("clue_boilerplate", DEFAULT_CLUE_BOILERPLATE)]
        self.min_clue_carriers = int(icfg.get("min_clue_carriers", 2))
        self.paths = {**DEFAULT_PATHS, **(icfg.get("paths") or {})}
        id_patterns = cfg.get("extract", {}).get("identifier_patterns") or DEFAULT_ID_PATTERNS
        self.bill_pattern = id_patterns.get("us_state_bill", DEFAULT_ID_PATTERNS["us_state_bill"])
        self.cfg = copy.deepcopy(cfg)
        self.cfg["watchlist"] = [t for t in self.cfg.get("watchlist", []) if t["id"] != self.inv_id] + [self.topic]
        self.cfg.setdefault("query_angles", {}).setdefault("official_words", "{terms} site:.gov")
        self.store = store
        self.runner = Runner(self.cfg, store, client, now=now, compiler=compiler)

    # ----------------------------------------------------------------- run

    def run(self) -> InvestigationStats:
        r, rid = self.runner, self.runner.run_id
        st = InvestigationStats(self.inv_id, rid)
        with record_failure(self.store, rid):
            self.store.append("run_started", {"mode": "investigate", "started_at": r.now_iso,
                                               "config_hash": self.cfg.get("_config_hash")}, rid)
            self.store.append("investigation_started", {"inv_id": self.inv_id, "topic": self.topic["topic"],
                                                        "topic_def": self.topic}, rid)
            return self._run(st)

    def _run(self, st: InvestigationStats) -> InvestigationStats:
        r, rid = self.runner, self.runner.run_id

        # Round 1: leads
        st.rounds["leads"] = RunStats()
        r._collect(self.round1_queries(), st.rounds["leads"])
        st.picked_leads = self._pick_leads()

        # Round 2: clues
        st.rounds["clues"] = RunStats()
        clue_qs = self._plan_clues(st.picked_leads)
        self._issue(clue_qs)
        r._collect(clue_qs, st.rounds["clues"])
        st.clues = [{"query_id": q.query_id, "term": q.term, "kind": q.angle.removeprefix("clue_"),
                     "parent_lead_id": q.parent_lead_id} for q in clue_qs]
        st.picked_clues = self._pick_clues(clue_qs)

        # Round 3: two search paths per picked clue
        st.rounds["paths"] = RunStats()
        path_qs = self._plan_paths(st.picked_clues)
        self._issue(path_qs)
        r._collect(path_qs, st.rounds["paths"])
        st.paths = [{"query_id": q.query_id, "term": q.term, "path": q.angle.removeprefix("path_"),
                     "text": q.text} for q in path_qs]

        # the content decisions behind the brief are made here and stored, never by the report
        curate_store(self.store, self.inv_id, self.topic["topic"], rid)
        # finished_at is the wall clock: "now" may be pinned (--now, replays) for scoring only
        finished = datetime.now(UTC).replace(microsecond=0).isoformat()
        self.store.append("run_finished", {"finished_at": finished, "stats": st.as_dict(),
                                           "search": {"dropped": r.client.stats.get("dropped", {}),
                                                      "rate_limit": r.client.stats.get("rate_limit", {})}}, rid)
        return st

    def round1_queries(self) -> list[Query]:
        return build_watchlist_queries({**self.cfg, "watchlist": [self.topic]}, self.runner.now)

    def request_plan(self) -> dict[str, Any]:
        """What this run can cost before it starts. Round 1 is known exactly (and which of its
        requests the search cache already holds); rounds 2-3 depend on round 1, so only a
        ceiling is known: pick_leads x clues_per_lead clues, pick_clues x 2 paths."""
        client, compiler = self.runner.client, self.runner.compiler
        compiled = [c for q in self.round1_queries() for c in compiler.compile(q)]
        cache, b = getattr(client, "cache", None), client.backend
        cached = 0
        if cache is not None and hasattr(b, "request_for"):
            cached = sum(cache.path(cache.key(b.name, q.text, b.request_for(q)["params"])).exists() for q in compiled)
        per_query = len(getattr(compiler, "engines", None) or [1])  # moby-dork: one request per dialect
        clues_max = self.pick_leads_n * self.clues_per_lead * per_query
        paths_max = self.pick_clues_n * 2 * per_query
        replay = cache is not None and cache.mode == "replay-only"
        live1 = 0 if replay else len(compiled) - cached
        return {"backend": b.name, "round1": len(compiled), "round1_cached": cached, "round1_live": live1,
                "clues_max": clues_max, "paths_max": paths_max, "replay_only": replay,
                "live_max": 0 if replay else live1 + clues_max + paths_max,
                "max_retries": getattr(client, "max_retries", 0)}

    def _issue(self, queries: list[Query]) -> None:
        for q in queries:
            self.store.append("pivot_issued", {
                "query_id": q.query_id, "term_type": q.angle, "term_value": q.term,
                "parent_lead_id": q.parent_lead_id, "topic_id": q.topic_id, "hop": q.hop, "query_text": q.text}, self.runner.run_id)

    def _pick(self, round_name: str, node: str, rank: int, reason: str) -> None:
        self.store.append("investigation_pick", {"inv_id": self.inv_id, "round": round_name, "node": node,
                                                 "rank": rank, "reason": reason}, self.runner.run_id)

    # --------------------------------------------------------------- picks

    def _pick_leads(self) -> list[dict[str, Any]]:
        """Strongest usable leads in this investigation not followed in an earlier run.
        First run: round-1 leads. Later runs: whatever is strongest now, including
        findings from earlier rounds, so each run reaches one ring further out."""
        followed = {r[0] for r in self.store.db.execute(
            "SELECT node FROM picks WHERE inv_id=? AND round='leads'", (self.inv_id,))}
        rows = [row for row in self.store.iter_leads(topic_id=self.inv_id)
                if row["tier"] in TIER_ORDER and row["lead_id"] not in followed]
        rows.sort(key=lambda x: (TIER_ORDER[x["tier"]], -x["score"], x["hop"], x["lead_id"]))
        picked: list[dict[str, Any]] = []
        order = tier_first_round_robin(rows, self.pick_leads_n, lambda row: [row])
        for row, _ in order:
            rank = len(picked) + 1
            reason = (f"#{rank} of {len(rows)} usable leads not yet followed ({SITE_RULE}): {row['tier']}, "
                      f"score {row['score']:.1f}" + (f", found at hop {row['hop']}" if row["hop"] else ""))
            self._pick("leads", row["lead_id"], rank, reason)
            picked.append({"lead_id": row["lead_id"], "title": row["title"], "score": row["score"],
                           "tier": row["tier"], "hop": row["hop"], "reason": reason})
        return picked

    def _topic_terms(self) -> set[str]:
        t = self.topic
        return {x.casefold() for x in (*t["entities"], *t["identifiers"], *t["all_words"])}

    def _plan_clues(self, picked: list[dict[str, Any]]) -> list[Query]:
        issued = self.store.issued_pivot_terms()
        issued_terms = {v for k, v in issued if k.startswith("clue_")}
        skip = self._topic_terms() | {"local-file"}
        out: list[Query] = []
        taken: set[str] = set()
        rows_terms = []
        for lead in picked:
            rows_terms.append((lead, self.store.get_lead(lead["lead_id"]), list(self.store.db.execute(
                """SELECT t.term_type, t.term_value,
                          (SELECT COUNT(*) FROM lead_terms x WHERE x.term_type=t.term_type
                             AND x.term_value=t.term_value) AS carriers
                   FROM lead_terms t WHERE t.lead_id=?""", (lead["lead_id"],)))))
        bill_pool = {t["term_value"] for *_, terms in rows_terms for t in terms
                     if t["term_type"] == "identifier" and parse_bill(t["term_value"])}
        bill_pool |= {r[0] for r in self.store.db.execute(  # as written: issued terms are casefolded
            "SELECT term_value FROM pivots WHERE term_type LIKE 'clue_%'") if parse_bill(r[0])}
        # every lead of this investigation, any tier: a session seen only on a discarded page still counts
        bill_pool |= {r[0] for r in self.store.db.execute(
            """SELECT DISTINCT t.term_value FROM lead_terms t JOIN leads l USING(lead_id)
               WHERE t.term_type='identifier' AND l.topic_id=?""", (self.inv_id,)) if parse_bill(r[0])}
        for lead, row, terms in rows_terms:
            order = {"identifier": 0, "entity": 1, "domain": 2}
            terms.sort(key=lambda x: (order.get(x["term_type"], 9), -x["carriers"], x["term_value"]))
            n = 0
            for t in terms:
                kind, value = t["term_type"], t["term_value"]
                key = value.casefold()
                if key in skip or key in taken or key in issued_terms or (
                        parse_bill(value) and any(compatible(value, t) for t in self.topic["identifiers"])):
                    continue
                if kind == "identifier" and _has_one_session_form(value, bill_pool):
                    continue  # 'OR HB 2052' when 'OR HB 2052 (2023)' is the only session seen: same bill
                if kind == "domain" and value == row["domain"]:
                    continue  # the lead's own site isn't a clue; sites it *mentions* are
                if kind == "entity" and (_fold(value) in self.clue_stop or self._is_boilerplate(value) or
                                         self._only_topic_words(value) or
                                         self._usable_carriers(value) < self.min_clue_carriers):
                    continue  # generic verb phrase, just the topic's own words, or named by one usable lead
                taken.add(key)
                text = self._clue_text(kind, value)
                out.append(Query(query_id=f"{self.inv_id}:clue_{kind}:{short_id(kind, value, n=8)}",
                                 topic_id=self.inv_id, angle=f"clue_{kind}", text=text, term=value,
                                 parent_lead_id=lead["lead_id"], hop=int(lead["hop"]) + 1))
                n += 1
                if n >= self.clues_per_lead:
                    break
        return out

    def _is_boilerplate(self, name: str) -> bool:
        folded = _fold(name)
        return any(p.search(folded) for p in self.clue_boilerplate)

    def _only_topic_words(self, name: str) -> bool:
        """'Data Brokers' for the topic 'Oregon data broker registry': every significant word of the
        name starts with a topic word, so searching it only repeats the topic."""
        topic = [w.casefold() for w in self.topic["all_words"]]
        words = [w.casefold() for w in WORD_RE.findall(name) if _significant(w)]
        return all(any(w.startswith(t) for t in topic) for w in words)

    def _usable_carriers(self, entity: str) -> int:
        """Usable (tier 1/2) leads in this investigation that mention this name."""
        return self.store.db.execute(
            """SELECT COUNT(DISTINCT t.lead_id) FROM lead_terms t JOIN leads l ON l.lead_id = t.lead_id
               WHERE t.term_type='entity' AND t.term_value=? AND l.topic_id=? AND l.tier IN (?,?)""",
            (entity, self.inv_id, TIER_1, TIER_2)).fetchone()[0]

    def _bill_state(self, value: str) -> str | None:
        """The state a bill clue is searched with: its own (MO HB 1660), else the topic's."""
        p = parse_bill(value)
        if not p:
            return None
        own = next((name for name, code in STATES.items() if code.upper() == p[0]), None) if p[0] else None
        return own or self.topic.get("state")

    def _is_state_bill(self, kind: str, value: str) -> bool:
        return bool(kind == "identifier" and parse_bill(value) and self._bill_state(value))

    def _bill_search(self, value: str) -> tuple[str, str]:
        """'OR HB 4017 (2022)' -> ('HB 4017', '2022'): what to quote, and the session year to add."""
        _, bill, session = parse_bill(value) or (None, value, None)
        return bill, session_year(session)

    def _clue_text(self, kind: str, value: str) -> str:
        if kind == "domain":
            return f'site:{value} "{self.topic["topic"]}"'
        if self._is_state_bill(kind, value):  # every state, and every session, has an HB 4017
            bill, year = self._bill_search(value)
            return " ".join(filter(None, [f'"{bill}"', state_query_term(self._bill_state(value)), year]))
        if kind == "identifier" and parse_federal(value):  # searched as written: "H.R. 1566"
            return federal_search_text(value)
        return f'"{value}"'

    def _path_text(self, path: str, kind: str, term: str) -> str:
        if path == "primary" and kind == "domain":
            tmpl = self.paths["primary_domain"]
        elif path == "primary" and self._is_state_bill(kind, term):
            tmpl = self.paths["primary_bill"]
        else:
            tmpl = self.paths[path]  # corroboration already carries the topic, state included
        state = self._bill_state(term) if parse_bill(term) else self.topic.get("state")
        state_q = state_query_term(state) if state else ""
        topic = self.topic["topic"]
        if path == "corroboration" and state and state.casefold() not in topic.casefold():
            topic = f"{state_q} {topic}"  # the bill's own state ('MO HB 1660') when the topic names none
        if parse_bill(term):  # search the bill as written in documents, with its session year
            term, year = self._bill_search(term)
            if year:
                state_q, topic = f"{state_q} {year}".strip(), f"{year} {topic}"
        return tmpl.format(term=term, topic=topic, state=state_q)

    def _pick_clues(self, clue_qs: list[Query]) -> list[dict[str, Any]]:
        """Rank clues by what their search brought back, not counting the lead the clue came from.
        Clues that surfaced new findings (leads not already in round 1) come first."""
        scored = []
        for order, q in enumerate(clue_qs):
            rows = list(self.store.db.execute(
                """SELECT lead_id, score, tier, hop, domain FROM leads WHERE tier IN (?,?) AND lead_id != ?
                   AND EXISTS (SELECT 1 FROM json_each(leads.query_ids) WHERE value = ?)
                   ORDER BY score DESC, lead_id""", (TIER_1, TIER_2, q.parent_lead_id or "", q.query_id)))
            if not rows:
                continue  # nothing usable came back beyond its own source; this clue isn't followed
            new = [r for r in rows if r["hop"] >= 1]
            ranked = new + [r for r in rows if r["hop"] < 1]  # new findings first, each by score
            best = ranked[0]
            scored.append((0 if new else 1, TIER_ORDER[best["tier"]], -best["score"], order, q, ranked, len(new)))
        scored.sort(key=lambda x: x[:4])
        picked: list[dict[str, Any]] = []
        # A clue stands on one finding: its best tier-1 finding while tier-1 picks are being made,
        # else its best tier-2 one (new findings first within each, as ranked).
        items = [(q, ranked, n_new) for *_, q, ranked, n_new in scored]
        order = tier_first_round_robin(items, self.pick_clues_n, lambda it: it[1])
        for (q, _, n_new), best in order:
            rank = len(picked) + 1
            reason = (f"#{rank} of {len(scored)} clues with usable evidence (of {len(clue_qs)} searched): "
                      f"{n_new} new finding(s), best {best['tier']} at score {best['score']:.1f} "
                      f"on {best['domain']} ({SITE_RULE})")
            self._pick("clues", q.query_id, rank, reason)
            picked.append({"query_id": q.query_id, "term": q.term, "kind": q.angle.removeprefix("clue_"),
                           "best_lead_id": best["lead_id"], "hop": q.hop, "reason": reason})
        return picked

    def _plan_paths(self, picked_clues: list[dict[str, Any]]) -> list[Query]:
        issued = self.store.issued_pivot_terms()
        out = []
        for clue in picked_clues:
            term, kind = clue["term"], clue["kind"]
            for path in ("primary", "corroboration"):
                if (f"path_{path}", term.casefold()) in issued:
                    continue
                out.append(Query(
                    query_id=f"{self.inv_id}:path_{path}:{short_id(path, normalize_identifier(term), n=8)}",
                    topic_id=self.inv_id, angle=f"path_{path}", text=self._path_text(path, kind, term),
                    term=term, parent_lead_id=clue["best_lead_id"], hop=clue["hop"] + 1))
        return out

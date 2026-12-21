# lead_hunter

> **[Early Development]** This project is still being built and tested. Features,
> results and documentation may change. Check anything important against the
> original source before relying on it.

A deterministic lead-hunting CLI. It collects results, dedupes them, scores them by rules and assigns tiers, then pivots on the strongest leads. Collection, deduplication and scoring are plain code, so the same inputs always give the same scores and tiers. An LLM can be plugged in only after records are scored and stored, through the optional `Summarizer` hook in `report/render_brief.py`. It can annotate the brief but can never change a score or tier.

## Quick start

```bash
uv sync
uv run pytest
uv run run.py --mode investigate --topic "Acme Gateway"   # investigate one topic; run again to dig further
uv run run.py --mode watchlist              # expand watchlist -> collect -> score -> brief
uv run run.py --mode pivot --top-pivots 5   # second hop from tier 1/2 leads
uv run run.py --mode report-only --json     # re-render the World State Brief (+ JSON) from the index
uv run run.py --mode report-only --export-stix reports/lead_hunter.stix.json   # hand leads to threat-signal-console
uv run run.py --mode watchlist --dry-run    # query plan + preview, writes nothing
uv run run.py --rebuild-index               # rebuild SQLite from the JSONL ledger
uv run run.py --verify-ledger               # read-only: chain, event IDs, index vs ledger (exit 0 OK, 2 WARN, 1 FAIL)
uv run run.py --mode report-only --rescore  # rescore every lead at --now (or now), then write the brief
uv run run.py --mode watchlist --now 2026-11-21T12:00:00Z   # pin "now" for reproducible scores
```

**Live search:** run your own SearXNG instance (`deploy/searxng/README.md` has the setup commands), then:

```bash
uv run run.py --backend searxng --check-search
uv run run.py --backend searxng --mode investigate --topic "your topic"
```

**Brave Search API:** `--backend brave` calls Brave's Web Search API directly, with no SearXNG in between. Put your key in the environment as `BRAVE_SEARCH_KEY`; it's sent in the `X-Subscription-Token` header and never stored. Results map `description` to the snippet and `page_age` to the publish date (a missing date stays missing), and `<strong>` highlight tags are stripped from titles and snippets. `extra_snippets` stays in the raw payload, outside the evidence hash. Identifiers in it (bills, OAR/ORS citations) are extracted; names, dates and URLs in it are not.

**Key safety:** the key goes only into the request header. It's scrubbed out of every error message, even when the server echoes it back, and it never reaches the ledger, the index, cache files or keys, the reports or terminal output; a test checks each of these against a stand-in server that echoes the key. That stand-in mirrors a real Brave response's key names, filled with synthetic values, so no third-party text is stored in the repo.

Brave runs at 1 request per second (`search.brave.rate_limit_per_sec`), and the "last week" angle uses `freshness=pw`. A 429 is retried after at least the wait the server asks for (`Retry-After`, or the `x-ratelimit-reset` of the window that's used up). If that window resets later than `max_rate_limit_wait_s` (60s), as a monthly quota does, the query fails with a plain message instead of sleeping. The run summary and the ledger's `run_finished` event record the last response's `x-ratelimit-*` headers.

**Search health:** `--check-search [PHRASE]` sends two live queries, bypassing the cache: `"PHRASE"` and `"PHRASE" site:.gov`. It prints a table of the engines you asked SearXNG for, then a verdict:

- **Per engine:** answered, failed (with SearXNG's reason: CAPTCHA, access denied, too many requests) or silent (asked for but never reported, such as an engine that's `inactive` in SearXNG's settings). Plus usable and hostless result counts, and whether it honours quotes (at least half of its results contain the phrase) and `site:` (at least 80% are on `.gov`).
- **OK** (exit 0): an engine that honours both quotes and `site:` answered.
- **DEGRADED** (exit 2): only engines that ignore them answered, so quoted and `site:` queries return look-alike noise.
- **FAIL** (exit 1): the request failed, or nothing usable came back.
- **With `--backend brave`:** the check makes no retries, so it costs at most 2 requests. Brave says for each result whether it applied the query's operators (`search_operators_fallback`). Quotes count as honoured when at least 80% of the plain query's results say they were applied. `site:` counts as honoured when at least 80% of the operator query's results say so and sit on `.gov`. If a daily or monthly rate-limit window shows 0 remaining, a `QUOTA:` line says so.

**Dropped results:** a result with no URL, or with a URL that has no host (a broken engine's redirect like `http:///go/v1/...`), can't carry provenance, so it's dropped. The run summary, `--check-search` and the ledger's `run_finished` event count the drops per engine, so an engine that breaks shows up instead of failing silently. A lead with an empty domain is refused by the store.

**Search cache (replayable runs):** live search results change from minute to minute, so record them once and replay them:

```bash
uv run run.py --backend searxng --mode investigate --topic "your topic" --search-cache cache/mytopic          # record
uv run run.py --backend searxng --mode investigate --topic "your topic" --search-cache cache/mytopic \
    --search-cache-mode replay-only                                                                            # never go live
```

- **One file per request:** `DIR/<key>.json`, where the key is sha256 of the backend name, the exact query text and all request params. The file holds the request, when it was fetched live (`fetched_at`) and the response body as received. Request headers, which can carry API keys, are never stored.
- **record** (default): a request already in the cache is served from it, and anything else goes live and is saved.
- **replay-only:** never goes live. A missing entry stops the run with `search cache miss: ...` and exit code 3. It's never treated as "no results".
- **Dates in replays:** query text carries the resolved date (`after:2026-11-15`), and the date stays in the key. Each new entry records `run_now`, the recording run's "now". In replay-only mode without `--now`, the replay uses that time when every entry agrees on it, so it sends byte-identical requests. Otherwise it stops with exit 2 and lists the recorded times to pass as `--now`. Entries recorded before `run_now` existed always need `--now`.
- **Provenance:** every `raw_hit` in the ledger carries `retrieval`, with `{"source": "cache"}` or `{"source": "live"}`, plus `fetched_at`, when the response really arrived (wall clock), and the cache key when a cache is in use. The record's own `fetched_at` is the run's "now", which `--now` can pin. A query that only one run sent is a live, `record`-mode entry in that run's ledger.

Out of the box it runs offline against `config/fixtures/sample_results.json`. That file is **synthetic** data: the `CVE-2099-*` and `HB 9999` identifiers and stories are made up.

## Layout

| Path | Role |
|---|---|
| `config/queries.yaml` | Watchlist, query angles, credibility weights, scoring weights, tier thresholds, verification rules, pivot settings |
| `collectors/search_client.py` | Backend protocol, rate limiter, retries with exponential backoff and jitter, result normalization |
| `collectors/source_adapters.py` | `search`, `rss`, `local_documents` adapters → `RawRecord` with `fetched_at`, `query_id`, `source_url`, `raw_hash` |
| `pipeline/canonical.py` | URL/identifier normalization, `canonical_hash`, `content_hash`, `raw_hash` |
| `pipeline/extract.py` | Pulls out entities, identifiers, domains, dates and URLs (pure functions; the evidence is never changed) |
| `pipeline/score.py` | 0–100 score built from credibility, density, novelty and recency/velocity, plus tier assignment |
| `pipeline/store.py` | Append-only JSONL ledger, then a SQLite index (WAL mode); replay and rebuild |
| `pipeline/runner.py` | Runs the watchlist, pivot and report-only modes |
| `report/render_brief.py` | World State Brief in two forms with identical text: print HTML and Markdown, plus optional JSON |
| `report/export_stix.py` | Tier 1/2 leads → STIX 2.1 bundle for threat-signal-console |
| `collectors/query_compiler.py` | Optional moby-dork step: one query → engine dialects |
| `collectors/search_cache.py` | `--search-cache`: one JSON file per search request; record / replay-only |
| `run.py` | CLI |

## How the guarantees work

- **Run IDs:** a run's ID comes from its "now" and the config hash. A second run at the same "now" (two `--now` runs, or a replay-only run, which defaults to the recorded time) gets `-r2`, then `-r3`, so run IDs and event IDs never repeat in the ledger.
- **Append-only:** each change is first written to `data/ledger.jsonl` (with `fsync`) and only then applied to SQLite. If the SQLite step fails, the event is already on disk, and `--rebuild-index` replays the ledger into a fresh index. A torn final line makes the rebuild stop with an error instead of being skipped, and a ledger that ends mid-line is refused for writing (exit 4).
- **Hash chain:** every event carries `prev_hash`, the sha256 of the previous line's exact bytes. An empty ledger starts from 64 zeros. In a ledger with older lines written before the chain existed, the first chained event anchors to the sha256 of the whole file before it, so editing, deleting or inserting any line, old or new, breaks the chain. Older lines are never rewritten.
- **One writer at a time:** a run takes an exclusive lock on `data/ledger.jsonl.lock` before it reserves its run ID, and holds it until it ends. The ID is checked against the ledger itself, not only the index. If another process swapped in a rebuilt index since the Store opened, the Store reconnects before it writes. A second run on the same ledger stops at once with exit 4. Reading the ledger (another index, `--verify-ledger`) needs no lock.
- **Atomic rebuild:** `--rebuild-index` builds the new index in a temporary file and swaps it in only when every event has applied. A failure leaves the old index as it was.
- **Failed runs:** a run that crashes or is interrupted writes `run_failed` with the error before stopping, so no run starts and silently never ends.
- **Schema version:** the index records its schema version. An index from a different version stops a run with the command to rebuild it.
- **`--verify-ledger`:** read-only. It checks that every line is complete JSON, the hash chain, and that event IDs are unique, then replays those same ledger bytes into a temporary index and compares it with the one on disk, row by row (leads, raw records and runs, each by its key). It never takes the lock: while a run is writing, an index difference is only a WARN, since the index may be one event behind. An index that can't be read is a FAIL. Repeated event IDs among older, unchained events are a WARN: ledgers written before run IDs were made unique can hold them. A broken chain, a blank line inside the chain, a torn or corrupt line, a line that isn't an event, a chained event ID that repeats any earlier ID, or an index that differs from the ledger is a FAIL.
- **`--rescore`:** with report-only, rescores every lead at `--now` (or now) before writing the brief. Otherwise a lead is rescored only when a run touches it, so recency can go stale. Investigation leads are judged against their own topic from the index. Only changed scores are written.
- **Evidence fingerprint:** `raw_hash` covers only the evidence fields (`pipeline/canonical.evidence_key`), never how a result was found, how it ranked, or its triage state. Search hits hash the normalized URL, title and date; feeds add the item text; local files hash the whole file; console records hash the console's own observation ID and content hash. The full payload is still stored. If evidence already on file turns up under a new path (a moved file), it stays with its original lead. Records carry `hash_version` (now 2).
- **Dedup:** each lead is identified by `canonical_hash`, the hash of the normalized URL. Normalization treats http and https as the same and drops `www.`, tracking params, fragments and default ports. Re-running a watchlist bumps `hit_count` and `last_seen_at` and keeps the earliest `first_seen_at`. It never adds a second row for the same lead. `raw_hash` covers only the payload, so the same result found by five queries counts as one distinct payload with five hits.
- **Tiers:** a high score alone never verifies a lead. `tier_1_verified` needs score ≥ `tier_1_min_score` **and** one of these:
  - (A) the source itself is primary or high-credibility (primary: `.gov`-style suffixes, plus US state hosts such as `*.state.or.us` via `credibility.primary_host_patterns`), or
  - (B) one of the lead's identifiers appears on ≥ 2 other domains that each meet the credibility floor. Mirrors don't count.
    - **Bills under (B):** a bill identifier corroborates only with the same state and number.
      - Same session on both sides: counts.
      - Different known sessions: never counts.
      - Session unknown on either side: counts only if this investigation has seen at most one session for that bill. Seeing two or more makes it ambiguous: with 2016 and 2024 both present, a bare `OR HB 4017` corroborates neither.
      - A bill without a known state never corroborates.

  A high score with neither stays `tier_2_unverified`, and the brief says why. `tier_3_discarded` covers mirrors (copies of an earlier lead's text), off-target hits (no watchlist entity, identifier or pivot term) and scores under `tier_2_min_score`.
- **Novelty is frozen at first sight**, so re-runs don't wear down a lead's score. Recency uses a 14-day half-life. An unknown publish date gets a fixed 0.3; the tool doesn't guess one.
- **Pivots:** terms come from tier 1/2 leads with score ≥ `min_parent_score`. They are ranked identifier > entity > domain, then by total parent score. Terms already on the watchlist or already pivoted are skipped. Child leads carry `parent_lead_id` and `hop`, and `max_hops` caps the depth.

## Investigate a topic

```bash
uv run run.py --mode investigate --topic "your topic in plain words"
uv run run.py --mode investigate --topic "your topic in plain words" --pick-leads 4 --pick-clues 2
uv run run.py --mode report-only --topic "your topic in plain words"     # re-print the brief
```

There's no config to edit: the topic itself becomes the watchlist entry. A result counts as on-target when it contains the whole phrase, or enough of the topic's significant words in its title, snippet or URL path (not the host), matched at word starts so `broker` matches `brokers`. Topics of one or two words need every word; longer topics need all but one, and never fewer than 2. One run has three rounds:

1. **Leads:** search the topic as an exact phrase, as a PDF, over the last week, and on .gov sites with its significant words unquoted (`Oregon data broker registry site:.gov`), then score everything. Quote a phrase in the topic to keep it together there: `--topic 'Oregon "data broker" registry'`.
2. **Clues:** take the strongest leads, 4 by default (`investigate.pick_leads`, or `--pick-leads`), verified first and then by score. From each one, collect the IDs, names and other sites it mentions that your topic didn't, and search each of them.
3. **Paths:** take the clues whose searches brought back new scored evidence, not just the lead they came from. Give each one two searches: the **official record** (`.gov` or PDF) and **independent coverage** (the clue plus your topic).

**Clue and path hits:** a hit found through a clue counts as on-target only if it has the clue term **and** at least one significant word of the topic other than the state name, since every page about Oregon says "Oregon". The exception is a bill whose identity matches the clue's exactly (state, session and number all known and equal): that hit is the same bill and needs no topic word.

**Bill identity:** a bill is identified by state, session and number when the hit shows them, written like `OR HB 4017 (2016)`. Any part that isn't shown is left out (`HB 4017`, `OR HB 4017`), never guessed.
- **Spelled-out forms:** `House Bill 2052`, `H.B. 2052` and `HB2052` all become `HB 2052`. An upper-case postal code right before the bill gives its state: `OR HB2052` on LegiScan or BillTrack50 is `OR HB 2052`.
- **Session:** taken from OLIS paths (`/2023R1/`, `/2020S1/`), from "2023 Regular Session" or "Oregon Laws 2023", or from a year right after the bill, as in `HB 4017 (2026)`.
- **State:** taken from the host (`oregonlegislature.gov`, `*.or.us`, or a legislature's own `.gov` site such as `house.mo.gov`, `documents.house.mo.gov` or `lrl.mn.gov`), or from the text when it names exactly one state. A bare two-letter `.gov` that isn't a legislature (`va.gov`, `dmv.ny.gov`) gives no state.
- **Clue queries carry the bill's state:** its own (`"HB 1660" Missouri` for `MO HB 1660`), else the topic's. So does the independent-coverage path (`"HB 1660" Missouri motorcycle right to repair`), unless the topic already names that state. A bill with no known state is searched bare, never with a guessed state.
- **Federal bills:** `H.R. 1566`, `HR 1566`, `H.R.1566`, `S. 1379` and `S.1379` become `US HR 1566` / `US S 1379`, with the Congress when the text names exactly one (`US HR 1566 (119th)`). `S.` counts only right before a number and never after a letter or period, so `U.S. 2024` and `Jane S. Doe` aren't bills. Federal clues are searched as written: `"H.R. 1566" "119th Congress"`. Turn off with `extract.federal_bills: false`.
- **Matching:** the same number with two different known sessions is two different bills. A clue `OR HB 4017 (2022)` doesn't match a 2016 page about another HB 4017. A bill clue is searched with its session year: `"HB 4017" Oregon 2022`.
- **Clue dedupe:** clues are deduped by bill identity, not by spelling. When a bill shows up both without a session (`OR HB 2052`) and with exactly one session (`OR HB 2052 (2023)`) across every lead of the investigation (any tier, discarded included), only the session form is searched. With two different sessions in play, every form is kept, since the bare one could be either.

**Code citations:** Oregon Administrative Rules and Oregon Revised Statutes are identifiers too, normalized like bills:
- **Rules:** `OAR 441-840` (a division) and `OAR 441-840-0010` (a rule). Also read from `Or. Admin. R./Code`, and from "Chapter 441, Division 840".
- **Statutes:** `ORS 646A.593`.
- **What's ignored:** a bare rule number without its prefix (it looks like an Oregon phone number) and a "Division 840" with no chapter next to it.

The jurisdictions are listed in `extract.code_citations`, default `[or]`. Patterns live per jurisdiction in `pipeline/code_citations.py`, so another state's code is one more entry. A citation clue matches a hit by its normalized form, however the hit hyphenates it.

**Bill numbers:** every state has an HB 4017. When the topic names a US state, bill clues are searched with the state (`"HB 4017" Oregon`), and a hit that's on-target only through a bill number must show the state: in its text, its URL (`oregonlegislature.gov`) or as a state host (`*.or.us`).

**Clue filter:** a name clue is skipped when it's made only of the topic's own words (`Data Brokers` for an Oregon data broker topic, since every significant word starts with a topic word), when it's a generic page verb (`Opt Out`, `Look Up`, `Sign Up`, `Learn More`, `Read More` and similar; `investigate.clue_stop_phrases`), or when fewer than `investigate.min_clue_carriers` (2) usable leads mention it. Names containing legal boilerplate (`AN ACT`, `BE IT ENACTED`, `Enrolled`, `Section`, `Effective Date`, `Relating To` and similar, set in `investigate.clue_boilerplate`) are skipped too, wherever the phrase appears in the name.

**Picks:** every pick is a fixed rule written to the ledger with its reason. A clue with nothing behind it is not followed. Each pick round fills its picks in this order:
1. **Tier 1 first,** round-robin by site: every site's first tier-1 pick comes before any site's second, up to 3 per host, by score within each pass. A document repository like OLIS keeps every bill's papers under one host, so verified documents may share it, but a second tier-1 site still gets its turn.
2. **Then tier 2,** only if picks remain: one per site, by score, and only from sites with no pick yet.

A tier-2 lead is never picked while a tier-1 lead the per-host cap still allows is unpicked. A clue stands on its best finding under the same order.

**Cost warning:** before a live run (any backend except the fixture), investigate prints a request plan. It gives the exact round-1 query count and how many of those the search cache already holds, plus a ceiling for rounds 2–3 (`pick_leads × clues_per_lead` clues and `pick_clues × 2` paths). Which round 2–3 requests the cache will answer depends on round 1, so it can't be known in advance. Retries can add up to `max_retries` per request.

**Going again:** running the same topic again follows the strongest leads not yet followed, including the previous run's findings. Clues and paths are never searched twice, so each run reaches one ring further out.

**Output:** the brief adds a **Web of Possibilities** section. It's a ring diagram running topic → leads → clues → paths → findings, with a dashed line wherever a search came back to something already on the web. Under it, **The Trail** spells out the same web as an indented list with the full text of every node.

## Comparing code versions

To measure what a code change does to the same topic, run the old code and the new code against **one fresh search cache**. Every query both versions send is then served from identical recorded responses, and only the queries the new code alone sends go live. Run this only once search is healthy.

```bash
# 0. Search must be healthy: verdict OK, and "hostless" 0 for every engine. The old code below
#    predates the hostless-URL filter, so hostless results would turn into bad leads there.
uv run run.py --backend searxng --check-search

# 1. A worktree at the last develop commit before the relevance fixes were merged (9e018a0)
MAIN=$PWD
BASE=$(git rev-parse "$(git log --first-parent develop --format=%H \
        --grep="Merge branch 'fix/relevance-after-first-live-run'" | head -1)^1")
git worktree add ../lead_hunter_base "$BASE"
(cd ../lead_hunter_base && uv sync)

# 2. Two configs, both copied from CURRENT develop's config/queries.yaml, so both versions send
#    identical search params (same engines). Only backend and storage differ. The old code
#    ignores the newer keys.
for run in base new; do
  sed -e "s#data/ledger.jsonl#data_cmp_$run/ledger.jsonl#" -e "s#data/index.sqlite#data_cmp_$run/index.sqlite#" \
      -e "s#reports_dir: reports#reports_dir: reports_cmp_$run#" -e "s#backend: fixture#backend: searxng#" \
      config/queries.yaml > config/queries.cmp-$run.yaml
done

# 3. One "now" for both (dates in query text, such as after:, are part of the cache key),
#    and a cache directory that doesn't exist yet. Relative paths resolve against this repo,
#    because the config lives here, even when the old code runs from the worktree.
NOW=2026-12-01T12:00:00+00:00
TOPIC="Oregon data broker registry"
(cd ../lead_hunter_base && uv run run.py --config "$MAIN/config/queries.cmp-base.yaml" \
    --mode investigate --topic "$TOPIC" --search-cache cache/cmp --now "$NOW")
uv run run.py --config config/queries.cmp-new.yaml --mode investigate --topic "$TOPIC" \
    --search-cache cache/cmp --now "$NOW"

# 4. Clean up the worktree when done
git worktree remove ../lead_hunter_base
```

Compare the runs by **cache key** (backend, exact query text and params), not by `query_id`: a query ID can stay the same while its text changes. Label every difference as one of:
- **Same query, same cached results, different judgment:** caused by the code change.
- **New query only the new code sent:** it went live, so this is new evidence.
- **Query only the old code sent:** the new code no longer sends it.

Each raw hit's `retrieval.source` in the ledger (`cache` or `live`) shows which queries went live. Run both versions close together. Queries only the new code sends are fetched later, from engines whose answers change by the minute.

The old code doesn't record `run_now` in cache entries, so any later replay of `cache/cmp` needs `--now "$NOW"` explicitly.

## The brief

Every run writes `reports/<Brief ID>.html` and `.md` in the Notitia Civica World State Brief format:
- **Layout:** full masthead on page 1, with a static ink globe mark (inline SVG, no script or external files) left of the name in the HTML only. Then a running head with the section name on every later page. Pearl paper, three ruled columns, and no paragraph, row, signal or lead split across columns or pages.
- **Sections:** Bottom Line, Status, Signals, Discarded, Leads and Sources. Status follows the Bottom Line on page 1 and names each topic once above its table. Every signal prints in full (what happened, provenance, verification, counter-evidence); tier 2 uses smaller type and tighter spacing, never shorter text, so a long brief simply adds pages. Body text is justified with hyphenation (`lang="en"`); URLs, the Sources list, lead prompt boxes and tables stay left-aligned. Narrow screens get two columns, never one.
- **Web of Possibilities:** every node is drawn, but at most 8 are labelled (the topic plus the picked leads and clues first), at a size that prints at 8pt or more, with no label overlapping another label or node or running off the edge. The Trail lists every node in full.
- **Signal entries:** each one gives what happened, the evidence and its provenance, the verification level, and any counter-evidence.
- **Leads:** written as paste-ready research prompts with a scope, what to check, and what would confirm or rule each one out.
- **Topics:** shown by their text (the watchlist's `topic`, or the investigation topic), never the internal ID. The Bottom Line counts followed leads against usable (tier 1 + 2) leads per run, the same numbers the pick reasons state.
- **Headlines:** a title that's only page numbers, only the site's name or site boilerplate (`1 2 3 … 29`, `Oregonlegislature`, `COPYRIGHT NOTICE`, `Privacy Policy`, `Page Not Found`) gives way to the snippet's first sentence (a real sentence: capitalized, four words or more), then the URL path. A path longer than 60 characters is cut to its last meaningful segment.
- **Status:** rows with the same title on the same site (case, punctuation and phone numbers aside) merge into one, marked `(N pages)`. Broken PDF ligatures (`informaΘon`, `hΣps`, `Respondent¶s`) are repaired for display only; stored evidence and its hashes keep the text as received.
- **One lead per bill:** `OR HB 2052` and `HB 2052` fold into `OR HB 2052 (2023)` when that's the only session of the bill seen on any lead of the topic, discarded ones included, carrying every source of each form. If another session shows up anywhere (even only on a discarded page, like a 2025 OLIS introduction), every form stays its own lead. The clue dedupe uses the same rule.
- **Cut-off names:** a state name plus one generic or office word (`Oregon Secretary`, `Oregon Department`) is a name cut mid-phrase, never a lead.
- **Lead prompts:** no date scope unless the topic names a time window, and no lead whose name is only generic words (`Business Services`, `Regular Session`) or only the topic's own words (`Data Broker` for an Oregon data broker topic). A bill with no known state is labelled `(state unknown)`, and its prompt says to settle the state first.
- **Nothing left out:** every scored lead is in the brief, however long that makes it, and the counts match the index.
- **Text:** every line is a stored fact or a rule outcome, and the HTML and Markdown versions carry identical text (a test checks this). Print the HTML from the browser to get a PDF.

## threat-signal-console and moby-dork

**threat-signal-console → lead_hunter.** Enable the `threat_signal` source in `config/queries.yaml` and point `data_dir` at the console's data folder.
- **Read-only:** it opens the console's index read-only and never writes to it.
- **What comes in:** escalated and watched signals arrive with the console's source tier, used as credibility (tier 1 → 1.0), plus its gate state and reason.
- **Analyst calls:** a NOISE verdict sends the lead to Tier 3.
- **Not auto-verified:** a signal the console escalated is not automatically Tier 1 here. It still needs a primary record or corroboration.

**lead_hunter → threat-signal-console.** `--export-stix PATH` writes Tier 1/2 leads that name a CVE as STIX `report` objects. The bundle is valid STIX 2.1: it carries one fixed `identity` for lead_hunter, which every report names as its author (`created_by_ref`) and lists in `object_refs`; the console skips identity objects. A lead from a local file is exported by its lead ID only, so no `file://` path leaves your machine. The file is written to a temp name and renamed, so the console never reads half a bundle. Add the file to the console's `sources.toml`:

```toml
[[source]]
id = "lead-hunter"
name = "lead_hunter export"
kind = "stix"
tier = 3
path = "/path/to/lead_hunter/reports/lead_hunter.stix.json"
```

**Loop guard.** Leads that came from the console are never exported. The console's observations of lead_hunter's own exports (labelled `lead_hunter`) are never read back. This stops one source from counting as its own corroboration.

**moby-dork.** Set `query_compiler.kind: moby_dork`, and each watchlist, clue and path query runs through `moby-dork matrix "<query>" --json --no-save` first. This was checked against moby-dork's real code and output on 2026-11-22.
- **Engines:** the dialects listed in `engines` run through the search backend. Each raw hit records its dialect (`engine`) and moby-dork's query fingerprint (`compiled_id`), which is the same ID moby-dork's vault uses.
- **Dates:** moby-dork has no date operators, so `after:`/`before:` are removed before compiling. The backend still applies its own "last week" filter.
- **Bad queries:** a query moby-dork can't parse is reported and not searched.
- **Vault:** lead_hunter's queries stay out of moby-dork's vault unless you set `save_to_vault: true`.
- **Not installed:** if moby-dork isn't on PATH, set `command` to its venv path, or queries run as written.

## Assumptions in the stubs (where to wire live sources)

1. **Search backend.** `backend: http` turns on `HttpJsonBackend`, a generic JSON GET client. It sends `?{query_param}=<query>`, follows `results_path` to the result list, and maps fields with `field_map`. The API key is read from the environment variable named in `api_key_env` and never stored in config. HTTP 429, 5xx and timeouts are retried; any other 4xx fails at once. If your API doesn't fit this shape, write a class with `name` and `search(query) -> list[dict]` and register it with `@register_backend("name")`.
2. **Query syntax.** The angle templates use web-search operators (`site:`, `filetype:`, `after:`). Edit `query_angles` if your backend speaks a different syntax.
3. **Rate limiting** applies per client process. The fixture backend skips pacing.
4. **Dates.** `published_at` comes only from what the source provides, as ISO-8601 or RFC-2822. Dates found inside the text go into `extracted.dates` and are never used as the publish date.
5. **Candidate entities** come from a simple capitalized-phrase pass over the snippet, not the title, because Title Case titles are mostly noise. It's deterministic but rough. A real NER model would slot into `pipeline/extract.candidate_entities`.
6. **RSS and local docs.** `RssAdapter` accepts an injectable `fetch_bytes`, so you can swap in caching or auth. A feed larger than `max_bytes` (default 10 MB) is refused, without reading past the limit, and the same cap applies to bytes from an injected `fetch_bytes`. `local_documents` reads `.txt`, `.md`, `.html` and `.json` files from a folder and gives them `file://` provenance at 0.5 credibility.

## Data

`data/` (ledger + index) and `reports/` are created on first run. Delete both to start fresh; delete only `data/index.sqlite*` and run `--rebuild-index` to prove the ledger is complete.

## License

© Matthew J. Lakamp. All rights reserved. This is not open source; see
[`LICENSE`](LICENSE). Issues and data corrections are welcome; outside pull
requests are not accepted.

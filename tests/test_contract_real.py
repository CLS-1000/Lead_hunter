"""Phase 3 contract tests: lead_hunter against the real threat-signal-console and moby-dork.

The other tests use a hand-copied subset of TSC's schema and a captured moby-dork fixture.
These run the real tools from their own checkouts, so a change on either side that breaks
lead_hunter fails here instead of in a live run. Each tool runs in its own process; nothing
here writes to a real TSC data directory or a moby-dork vault.

Where the checkouts are (skipped when a checkout is missing):
    LEAD_HUNTER_TSC_REPO   default ~/projects/threat-signal-console
    LEAD_HUNTER_MOBY_REPO  default ~/tools/recon/moby-dork
Run only these:  uv run pytest -m contract
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from collectors.query_compiler import MobyDorkCompiler, parse_moby_output
from collectors.source_adapters import ThreatSignalAdapter
from pipeline.models import Query
from pipeline.runner import Runner
from report.export_stix import export_bundle
from tests.conftest import NOW

pytestmark = pytest.mark.contract


def _repo(env: str, default: str, marker: str) -> Path | None:
    p = Path(os.environ.get(env) or default).expanduser()
    return p if (p / marker).exists() else None


TSC = _repo("LEAD_HUNTER_TSC_REPO", "~/projects/threat-signal-console", "src/threat_signal_console/cli.py")
MOBY = _repo("LEAD_HUNTER_MOBY_REPO", "~/tools/recon/moby-dork", "moby_dork/cli.py")
needs_tsc = pytest.mark.skipif(TSC is None, reason="threat-signal-console checkout not found (LEAD_HUNTER_TSC_REPO)")
needs_moby = pytest.mark.skipif(MOBY is None, reason="moby-dork checkout not found (LEAD_HUNTER_MOBY_REPO)")

FETCHED = "2026-12-17T00:00:00+00:00"
Q = Query(query_id="tsc_signals", topic_id="", angle="source_threat_signal", text="")
# Terms from TSC's own synthetic example feeds (examples/*.stix.json).
WATCH = [{"id": "tsc_contract", "entities": ["CVE-2099-0001", "CVE-2099-0002", "CVE-2099-0003", "ExampleLoader"]}]


# ------------------------------------------------------------------ threat-signal-console

def _tsc(data_dir: Path, *args: str, code: str | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(TSC / "src")}
    argv = [sys.executable, "-c", code] if code else [sys.executable, "-m", "threat_signal_console",
                                                      "--data-dir", str(data_dir), *args]
    proc = subprocess.run(argv, capture_output=True, text=True, env=env, cwd=data_dir.parent, timeout=120)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return proc


@pytest.fixture
def tsc_data(tmp_path):
    """A TSC data directory built by TSC itself from its example feeds."""
    d = tmp_path / "tsc-data"
    _tsc(d, "ingest", "--sources", str(TSC / "examples" / "sources.toml"))
    return d


def _columns(db: Path) -> dict[str, set[str]]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {t: {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
                for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


def _adapter_reads() -> dict[str, set[str]]:
    """Every TSC column ThreatSignalAdapter reads, taken from its source (sig[...], obs[...], verdict SELECT)."""
    src = Path(sys.modules[ThreatSignalAdapter.__module__].__file__).read_text(encoding="utf-8")
    body = src[src.index("class ThreatSignalAdapter"):src.index("# -----", src.index("class ThreatSignalAdapter"))]
    sig = set(re.findall(r"""sig\[["'](\w+)["']\]""", body))
    obs = set(re.findall(r"""obs\[["'](\w+)["']\]""", body))
    ver = set(re.search(r'"SELECT ([\w, ]+) FROM verdicts', body)[1].replace(" ", "").split(","))
    ver |= set(re.findall(r'WHERE (\w+)=\? ORDER BY (\w+) DESC', body)[0])
    return {"signals": sig | {"state", "first_seen"}, "observations": obs | {"signal_id", "observed_at"},
            "verdicts": ver}


@needs_tsc
def test_every_column_lead_hunter_reads_exists_in_real_tsc(tsc_data):
    real = _columns(tsc_data / "index.sqlite")
    for table, cols in _adapter_reads().items():
        assert table in real, f"TSC has no {table} table"
        missing = cols - real[table]
        assert not missing, f"TSC {table} lacks {sorted(missing)}"


@needs_tsc
def test_adapter_reads_real_tsc_index_with_its_provenance(tsc_data):
    db = tsc_data / "index.sqlite"
    before = db.read_bytes()
    recs = ThreatSignalAdapter(tsc_data, watchlist=WATCH).fetch(Q, fetched_at=FETCHED)
    assert db.read_bytes() == before                      # read-only

    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    states = {r["signal_id"]: r["state"] for r in con.execute("SELECT signal_id, state FROM signals")}
    obs = {r["observation_id"]: dict(r) for r in con.execute("SELECT * FROM observations")}
    con.close()
    assert set(states.values()) >= {"ESCALATED", "WATCHED", "DROPPED"}  # the examples exercise every state

    assert recs
    for r in recs:
        meta, o = r.payload["source_meta"], obs[r.payload["tsc_observation_id"]]
        assert meta["tsc_state"] in ("ESCALATED", "WATCHED")       # DROPPED never comes in
        assert states[meta["tsc_signal_id"]] == meta["tsc_state"] == states[o["signal_id"]]
        assert r.payload["tsc_content_hash"] == o["content_hash"]
        assert meta["source_tier"] == o["source_tier"] and meta["credibility"] is not None
        assert r.topic_id == "tsc_contract" and r.payload["title"] == o["title"]
        assert r.source_url.startswith(("http://", "https://", "file://"))
    _tsc(tsc_data, "verify")                                       # TSC still verifies after we read


@needs_tsc
def test_real_tsc_verdict_reaches_lead_hunter(tsc_data):
    sid = next(r.payload["source_meta"]["tsc_signal_id"]
               for r in ThreatSignalAdapter(tsc_data, watchlist=WATCH).fetch(Q, fetched_at=FETCHED))
    _tsc(tsc_data, code=(
        "import sys; from threat_signal_console.store import Store; "
        "from threat_signal_console.pipeline import record_verdict; "
        f"s = Store({str(tsc_data)!r}); record_verdict(s, {sid!r}, 'contract-test', 'NOISE')"))
    calls = {r.payload["source_meta"]["tsc_signal_id"]: r.payload["source_meta"]["analyst_call"]
             for r in ThreatSignalAdapter(tsc_data, watchlist=WATCH).fetch(Q, fetched_at=FETCHED)}
    assert calls[sid] == "NOISE"


@needs_tsc
def test_lead_hunter_export_is_accepted_by_tsc_and_never_comes_back(cfg, store, client, tmp_path, tsc_data):
    Runner(cfg, store, client, now=NOW).run("watchlist")
    bundle = tmp_path / "lead_hunter.stix.json"
    stats = export_bundle(store, bundle)
    assert stats["exported"] > 0
    out = _tsc(tsc_data, "ingest", "--file", str(bundle), "--kind", "stix", "--tier", "3",
               "--name", "lead_hunter export").stdout
    assert re.search(rf"{stats['exported']} new", out) and " 0 rejected" in out, out

    con = sqlite3.connect(f"file:{tsc_data / 'index.sqlite'}?mode=ro", uri=True)
    ours = [json.loads(raw or "{}") for (raw,) in con.execute(
        "SELECT raw FROM observations WHERE source_name='lead_hunter export'")]
    con.close()
    assert len(ours) == stats["exported"]
    assert all("lead_hunter" in (o.get("labels") or []) for o in ours)  # the label the loop guard keys on

    watch = [*cfg["watchlist"], *WATCH]
    back = ThreatSignalAdapter(tsc_data, watchlist=watch, unmatched_topic_id="inbox").fetch(Q, fetched_at=FETCHED)
    assert back and not any(r.payload["source_meta"]["source_name"] == "lead_hunter export" for r in back)
    _tsc(tsc_data, "verify")


# ------------------------------------------------------------------------------ moby-dork

FIXTURE = Path(__file__).parent / "fixtures" / "moby_matrix_real.json"


def _moby_runner(argv, **kw):
    env = {**os.environ, "PYTHONPATH": str(MOBY)}
    return subprocess.run([sys.executable, "-m", "moby_dork", *argv[1:]], env=env, **kw)


@needs_moby
@pytest.mark.parametrize("query", list(json.loads(FIXTURE.read_text())["matrix"]))
def test_captured_fixture_still_matches_real_moby_dork(query):
    real = _moby_runner(["moby-dork", "matrix", query, "--json", "--no-save"],
                        capture_output=True, text=True, timeout=60, check=False)
    assert real.returncode == 0, real.stderr
    captured = json.loads(FIXTURE.read_text())["matrix"][query]
    assert parse_moby_output(real.stdout) == parse_moby_output(json.dumps(captured)), \
        f"moby-dork output for {query!r} changed; recapture tests/fixtures/moby_matrix_real.json"


@needs_moby
def test_compiler_against_real_moby_dork_saves_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))  # any vault write would land here
    c = MobyDorkCompiler(["moby-dork", "matrix", "{query}", "--json"], ["google", "github"],
                         runner=_moby_runner)
    out = c.compile(Query("t:filetype:1", "t", "filetype", '"Acme Gateway" filetype:pdf'))
    assert {q.text for q in out} >= {'"Acme Gateway" filetype:pdf', '"Acme Gateway" extension:pdf'}
    assert all(q.topic_id == "t" for q in out)
    assert not any(tmp_path.rglob("*")), "moby-dork wrote with --no-save"

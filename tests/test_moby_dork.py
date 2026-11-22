"""moby-dork compiler, tested against output captured from the real moby-dork."""

import json
import subprocess
from pathlib import Path

from collectors.query_compiler import MobyDorkCompiler, Passthrough, build_compiler, parse_moby_output
from pipeline.models import Query
from pipeline.runner import Runner
from tests.conftest import NOW

REAL = json.loads((Path(__file__).parent / "fixtures" / "moby_matrix_real.json").read_text())["matrix"]
CMD = ["moby-dork", "matrix", "{query}", "--json"]


def real_runner(argv, **kw):
    """Answer like the real `moby-dork matrix <query> --json --no-save` did."""
    real_runner.argv = argv
    q = argv[2]
    if q not in REAL:
        raise AssertionError(f"no captured output for {q!r}")
    return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(REAL[q]), stderr="")


def comp(engines=("google",), **kw):
    return MobyDorkCompiler(CMD, list(engines), runner=real_runner, **kw)


def test_parse_real_matrix():
    d = parse_moby_output(json.dumps(REAL['"Acme Gateway" filetype:pdf']))
    assert d["google"] == {"query": '"Acme Gateway" filetype:pdf', "ok": True, "reason": "", "hash_id": "b180b4d6723b267e"}
    assert d["github"]["query"] == '"Acme Gateway" extension:pdf'
    assert not d["shodan"]["ok"] and "UNSUPPORTED" in d["shodan"]["reason"]
    assert not d["elasticsearch"]["ok"] and "structured query" in d["elasticsearch"]["reason"]


def test_parse_single_compile_object():
    one = REAL['"Acme Gateway"'][0]
    assert parse_moby_output(json.dumps(one))["google"]["ok"]


def test_command_adds_no_save_by_default():
    c = comp()
    c.compile(Query("q", "t", "entity", '"Acme Gateway"'))
    assert real_runner.argv == ["moby-dork", "matrix", '"Acme Gateway"', "--json", "--no-save"]
    assert "--no-save" not in comp(save_to_vault=True).command


def test_keeps_query_id_records_engine_and_compiled_id():
    base = Query("t:filetype:1", "t", "filetype", '"Acme Gateway" filetype:pdf')
    qs = comp(engines=("google", "github", "shodan")).compile(base)
    assert [(q.query_id, q.engine, q.text, q.compiled_id) for q in qs] == [
        ("t:filetype:1", "google", '"Acme Gateway" filetype:pdf', "b180b4d6723b267e"),
        ("t:filetype:1", "github", '"Acme Gateway" extension:pdf', "b180b4d6723b267e"),
    ]  # shodan has no filetype: -> skipped with its reason, not guessed


def test_date_operator_removed_before_compiling():
    c = comp()
    qs = c.compile(Query("t:delta:1", "t", "delta", '"Acme Gateway" after:2026-11-14'))
    assert real_runner.argv[2] == '"Acme Gateway"'  # moby-dork rejects after: in every dialect
    assert qs[0].angle == "delta"                    # backend still applies its own time filter


def test_parse_error_is_not_searched():
    c = comp()
    assert c.compile(Query("q", "t", "entity", '"Portland Privacy Coalition')) == []
    assert c.stats["rejected"] == 1 and "Unterminated" in c.problems[0]["reason"]


def test_failure_falls_back_to_raw_query():
    def broken(argv, **kw):
        return subprocess.CompletedProcess(argv, 2, stdout="", stderr="usage: moby-dork ...")
    base = Query("q", "t", "entity", "x")
    assert MobyDorkCompiler(CMD, ["google"], runner=broken).compile(base) == [base]
    assert MobyDorkCompiler(CMD, ["google"], fallback_to_raw=False, runner=broken).compile(base) == []


def test_missing_binary_falls_back(cfg):
    cfg["query_compiler"] = {"kind": "moby_dork", "moby_dork": {"command": ["definitely-not-installed-xyz"]}}
    assert isinstance(build_compiler(cfg), Passthrough)


def test_engine_and_compiled_id_reach_the_ledger(cfg, store, client):
    def any_query(argv, **kw):
        q = argv[2]
        rows = [{"raw": q, "hash_id": "abcd1234abcd1234", "canonical": "", "dialect": "google",
                 "emitted": q, "tokens": 1, "diagnostics": []}]
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(rows), stderr="")
    c = MobyDorkCompiler(CMD, ["google"], runner=any_query)
    Runner(cfg, store, client, now=NOW, compiler=c).run("watchlist")
    recs = [json.loads(line)["payload"]["record"] for line in open(cfg["storage"]["jsonl_path"])
            if '"raw_hit"' in line]
    search = [r for r in recs if r["adapter"] == "search"]
    assert search and {r["engine"] for r in search} == {"google"}
    assert {r["compiled_id"] for r in search} == {"abcd1234abcd1234"}

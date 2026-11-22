"""Optional query compilation step between the watchlist and the search backend.

`passthrough` (default) sends each query as written.

`moby_dork` runs each query through your moby-dork tool (CLS-1000/moby-dork):

    moby-dork matrix "<query>" --json --no-save

One call compiles the query for all six dialects. lead_hunter then runs the
dialects listed in `engines` through its search backend, keeping:
  * the base query_id (provenance stays linked to the watchlist / clue / path),
  * the dialect on every raw record (`engine`),
  * moby-dork's `hash_id`, a fingerprint of the query's logic that's the same for
    any term order (`compiled_id`), which also matches moby-dork's vault ids.

Verified against moby-dork's real code and output on 2026-11-22 (see
tests/fixtures/moby_matrix_real.json):
  * moby-dork supports no date operators: `after:` is UNSUPPORTED in every dialect.
    Date operators are removed before compiling; the backend still applies its
    own time filter for the `delta` angle (SearXNG: time_range=week).
  * elasticsearch emits a Query-DSL object, not text, so it can't feed a web
    search backend and is skipped.
  * A query moby-dork can't parse (e.g. an unclosed quote) is reported and NOT
    searched, so a malformed query never costs a search.
  * `--no-save` keeps lead_hunter's queries out of your moby-dork vault; they're
    already in lead_hunter's own ledger. Set `save_to_vault: true` to also save them.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from dataclasses import replace
from typing import Any, Protocol

from pipeline.models import Query

log = logging.getLogger("lead_hunter")

DATE_OPS = re.compile(r"\s*\b(?:after|before):\S+", re.I)
TEXT_DIALECTS = {"google", "bing", "github", "shodan", "censys"}


class QueryCompiler(Protocol):
    def compile(self, query: Query) -> list[Query]: ...


class Passthrough:
    def compile(self, query: Query) -> list[Query]:
        return [query]


def parse_moby_output(text: str) -> dict[str, dict[str, Any]]:
    """moby-dork `matrix --json` (a list) or `compile --json` (one object) ->
    {dialect: {"query": str, "ok": bool, "reason": str, "hash_id": str}}"""
    data = json.loads(text)
    rows = data if isinstance(data, list) else [data]
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        if not isinstance(r, dict) or not r.get("dialect"):
            continue
        dialect = str(r["dialect"]).lower()
        emitted, diags = r.get("emitted"), list(r.get("diagnostics") or [])
        if not isinstance(emitted, str) and emitted:
            diags.append(f"{dialect} emits a structured query, not text; can't send it to a web search")
        ok = isinstance(emitted, str) and bool(emitted) and not diags
        out[dialect] = {"query": emitted if isinstance(emitted, str) else "", "ok": ok,
                        "reason": "; ".join(diags), "hash_id": r.get("hash_id") or ""}
    return out


class MobyDorkCompiler:
    def __init__(self, command: list[str], engines: list[str], timeout_s: float = 15.0,
                 fallback_to_raw: bool = True, save_to_vault: bool = False, runner=subprocess.run):
        self.command = list(command)
        if not save_to_vault and "--no-save" not in self.command:
            self.command.append("--no-save")
        if save_to_vault:
            self.command = [c for c in self.command if c != "--no-save"]
        self.engines = [e.lower() for e in engines]
        self.timeout_s = timeout_s
        self.fallback = fallback_to_raw
        self.runner = runner
        self.stats = {"compiled": 0, "unsupported": 0, "rejected": 0, "errors": 0}
        self.problems: list[dict[str, str]] = []

    def compile(self, query: Query) -> list[Query]:
        text = DATE_OPS.sub("", query.text).strip()  # moby-dork has no date operators
        argv = [part.replace("{query}", text) for part in self.command]
        try:
            proc = self.runner(argv, capture_output=True, text=True, timeout=self.timeout_s, check=False)
            if proc.returncode not in (0, 1):  # 1 = compiled with diagnostics; 2 = usage error
                raise RuntimeError(proc.stderr.strip()[:200] or f"exit {proc.returncode}")
            dialects = parse_moby_output(proc.stdout)
        except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
            self.stats["errors"] += 1
            log.warning("moby-dork failed on %s (%s)%s", query.query_id, exc,
                        "; running the raw query" if self.fallback else "")
            return [query] if self.fallback else []

        parse_errors = [d["reason"] for d in dialects.values() if "PARSER ERROR" in d["reason"]]
        if parse_errors:
            self.stats["rejected"] += 1
            self.problems.append({"query_id": query.query_id, "text": query.text, "reason": parse_errors[0]})
            log.warning("moby-dork rejected %s: %s (not searched)", query.query_id, parse_errors[0])
            return []

        out = []
        for engine in self.engines:
            d = dialects.get(engine)
            if not d or not d["ok"]:
                self.stats["unsupported"] += 1
                reason = (d or {}).get("reason") or "dialect missing from moby-dork output"
                self.problems.append({"query_id": query.query_id, "text": query.text, "reason": f"{engine}: {reason}"})
                log.info("moby-dork: %s can't run %s: %s", engine, query.query_id, reason)
                continue
            self.stats["compiled"] += 1
            out.append(replace(query, text=d["query"], engine=engine, compiled_id=d["hash_id"]))
        return out


def build_compiler(cfg: dict[str, Any]) -> QueryCompiler:
    c = cfg.get("query_compiler") or {}
    kind = c.get("kind", "passthrough")
    if kind == "passthrough":
        return Passthrough()
    if kind == "moby_dork":
        m = c.get("moby_dork", {})
        cmd = list(m.get("command") or ["moby-dork", "matrix", "{query}", "--json"])
        if not shutil.which(cmd[0]):
            if m.get("fallback_to_raw", True):
                log.warning("moby-dork not found (%s); queries run as written", cmd[0])
                return Passthrough()
            raise FileNotFoundError(f"moby-dork command not found: {cmd[0]}")
        engines = [e for e in m.get("engines", ["google"]) if e.lower() in TEXT_DIALECTS]
        return MobyDorkCompiler(cmd, engines, float(m.get("timeout_s", 15)), bool(m.get("fallback_to_raw", True)),
                                bool(m.get("save_to_vault", False)))
    raise ValueError(f"unknown query_compiler.kind {kind!r}")

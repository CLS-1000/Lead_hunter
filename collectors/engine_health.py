"""Per-engine health for `--check-search`, read from a metasearch (SearXNG) response.

Two live test queries: the phrase in quotes, and the phrase in quotes + `site:<suffix>`.
For every engine that was asked for (or showed up), from the responses alone:

  status    answered | failed (SearXNG's own reason: CAPTCHA, access denied, too many requests...) |
            silent (asked for, neither answered nor reported: e.g. `inactive` in SearXNG's settings)
  usable    results with a real host; `hostless` ones (http:///go/v1/...) can't carry provenance
  quotes    honoured if >= QUOTE_MIN of its plain-query results contain the phrase in title/snippet
  site      honoured if >= SITE_MIN of its operator-query results are on a host ending in the suffix

Verdict: FAIL when the plain query brings back nothing usable; DEGRADED when no engine that
honours both quotes and site: answered (only operator-blind engines, which return look-alike
noise for lead_hunter's quoted/site: queries); OK otherwise.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

QUOTE_MIN = 0.5
SITE_MIN = 0.8
OPS_MIN = 0.8   # brave: share of results reporting search_operators_fallback == false


def _engines(r: dict[str, Any]) -> list[str]:
    es = r.get("engines") or ([r["engine"]] if r.get("engine") else [])
    return [str(e) for e in es] or ["unknown"]


def engine_health(requested: list[str], phrase: str, site_suffix: str,
                  plain: dict[str, Any], op: dict[str, Any]) -> dict[str, dict[str, Any]]:
    h: dict[str, dict[str, Any]] = {}

    def row(e: str) -> dict[str, Any]:
        return h.setdefault(e, {"status": "silent", "reason": "", "usable": 0, "hostless": 0,
                                "plain_usable": 0, "phrase_hits": 0, "op_usable": 0, "on_site": 0,
                                "quotes": None, "site": None})

    for e in requested:
        row(e)
    needle = phrase.casefold()
    for which, body in (("plain", plain), ("op", op)):
        for r in (body or {}).get("results") or []:
            host = urlsplit(str(r.get("url") or "")).hostname or ""
            text = f"{r.get('title') or ''} {r.get('content') or r.get('snippet') or ''}".casefold()
            for e in _engines(r):
                x = row(e)
                if not host:
                    x["hostless"] += 1
                    continue
                x["usable"] += 1
                if which == "plain":
                    x["plain_usable"] += 1
                    x["phrase_hits"] += needle in text
                else:
                    x["op_usable"] += 1
                    x["on_site"] += host.endswith(site_suffix.lstrip(".")) if site_suffix else 1
        for item in (body or {}).get("unresponsive_engines") or []:
            e, why = (list(item) + ["", ""])[:2]
            x = row(str(e))
            if why and why not in x["reason"].split("; "):
                x["reason"] = "; ".join(filter(None, [x["reason"], str(why)]))
    for x in h.values():
        if x["usable"] or x["hostless"]:
            x["status"] = "answered"
        elif x["reason"]:
            x["status"] = "failed"
        if x["plain_usable"]:
            x["quotes"] = x["phrase_hits"] / x["plain_usable"] >= QUOTE_MIN
        if x["op_usable"]:
            x["site"] = x["on_site"] / x["op_usable"] >= SITE_MIN
    return h


def brave_health(site_suffix: str, plain: dict[str, Any], op: dict[str, Any]) -> dict[str, Any]:
    """Brave Web Search answers for itself, and says per result whether it applied the query's
    operators (`search_operators_fallback: false`) or fell back to plain words (true).
    quotes: >= OPS_MIN of the plain query's results applied the operators.
    site:   >= OPS_MIN of the operator query's results applied them AND sit on the suffix."""
    suffix = site_suffix.lstrip(".")
    x: dict[str, Any] = {"status": "answered", "reason": "", "usable": 0, "hostless": 0, "plain_usable": 0,
                         "phrase_hits": 0, "op_usable": 0, "on_site": 0, "quotes": None, "site": None}
    signal = {"plain": False, "op": False}
    for which, body in (("plain", plain), ("op", op)):
        for r in ((body or {}).get("web") or {}).get("results") or []:
            host = urlsplit(str(r.get("url") or "")).hostname or ""
            if not host:
                x["hostless"] += 1
                continue
            x["usable"] += 1
            fallback = r.get("search_operators_fallback")
            signal[which] |= fallback is not None
            if which == "plain":
                x["plain_usable"] += 1
                x["phrase_hits"] += fallback is False
            else:
                x["op_usable"] += 1
                x["on_site"] += (fallback is False) and host.endswith(suffix)
    if x["plain_usable"] and signal["plain"]:
        x["quotes"] = x["phrase_hits"] / x["plain_usable"] >= OPS_MIN
    if x["op_usable"] and signal["op"]:
        x["site"] = x["on_site"] / x["op_usable"] >= OPS_MIN
    if not (signal["plain"] or signal["op"]) and x["usable"]:
        x["reason"] = "no search_operators_fallback signal in the response"
    return x


def quota_notes(name: str, rate_limit: dict[str, str]) -> list[str]:
    """Plain-language lines for any day-or-longer rate-limit window showing 0 remaining."""
    def csv(k: str) -> list[str]:
        return [v.strip() for v in (rate_limit.get(k) or "").split(",") if v.strip()]
    limit, remaining, reset = csv("x-ratelimit-limit"), csv("x-ratelimit-remaining"), csv("x-ratelimit-reset")
    windows = []
    for p in csv("x-ratelimit-policy"):
        w = p.split("w=", 1)[1] if "w=" in p else ""
        windows.append(int(w) if w.isdigit() else 0)
    notes = []
    for i, w in enumerate(windows):
        if w < 86400 or i >= len(remaining) or remaining[i] != "0":
            continue
        label = {86400: "daily", 2592000: "monthly"}.get(w, f"{w}s")
        when = ""
        if i < len(reset) and reset[i].isdigit():
            when = f", resets in {reset[i]}s ({int(reset[i]) / 86400:.1f} days)"
        lim = f" (limit {limit[i]})" if i < len(limit) else ""
        notes.append(f"{name} {label} window ({w}s): 0 requests remaining{lim}{when}. "
                     f"Live runs may be refused until it resets.")
    return notes


def verdict(h: dict[str, dict[str, Any]]) -> tuple[str, str]:
    if not any(x["plain_usable"] for x in h.values()):
        broken = [e for e, x in h.items() if x["hostless"]]
        return "FAIL", "no usable results for the plain query" + (
            f" (only hostless links from {', '.join(broken)})" if broken else "")
    good = sorted(e for e, x in h.items() if x["quotes"] and x["site"])
    if good:
        return "OK", f"{', '.join(good)} {'honours' if len(good) == 1 else 'honour'} quotes and site:"
    blind = sorted(e for e, x in h.items() if x["usable"])
    return "DEGRADED", (f"only engines that ignore quotes/site: answered ({', '.join(blind)}); "
                        "lead_hunter's quoted and site: queries would get look-alike noise")


def _yn(v: bool | None) -> str:
    return "-" if v is None else ("yes" if v else "NO")


def format_health(h: dict[str, dict[str, Any]]) -> str:
    lines = [f"  {'engine':<12} {'status':<9} {'usable':>6} {'hostless':>8} {'quotes':>9} {'site:':>9}  reason"]
    order = sorted(h.items(), key=lambda kv: ({"answered": 0, "failed": 1, "silent": 2}[kv[1]["status"]], kv[0]))
    for e, x in order:
        quotes = f"{_yn(x['quotes'])}" + (f" {x['phrase_hits']}/{x['plain_usable']}" if x["plain_usable"] else "")
        site = f"{_yn(x['site'])}" + (f" {x['on_site']}/{x['op_usable']}" if x["op_usable"] else "")
        reason = x["reason"] or ("asked for, but neither answered nor reported (inactive?)"
                                 if x["status"] == "silent" else "")
        lines.append(f"  {e:<12} {x['status']:<9} {x['usable']:>6} {x['hostless']:>8} {quotes:>9} {site:>9}  {reason}")
    return "\n".join(lines)

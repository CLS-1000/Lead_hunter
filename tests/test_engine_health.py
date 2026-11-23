"""--check-search per-engine health: who answered, who failed and why, who ignores quotes/site:."""

import pytest

from collectors.engine_health import engine_health, format_health, verdict
from tests.test_searxng import SEEN, FakeSearx, searx  # noqa: F401

PHRASE = "Oregon Legislature"


def r(url, title, engines, content=""):
    return {"url": url, "title": title, "content": content, "engines": engines, "engine": engines[0]}


def bodies(plain_results, op_results, unresponsive=()):
    u = [list(x) for x in unresponsive]
    return ({"results": plain_results, "unresponsive_engines": u}, {"results": op_results, "unresponsive_engines": u})


REQUESTED = ["google", "bing", "brave", "mojeek", "duckduckgo"]

GOOD_PLAIN = [r("https://oregonlegislature.gov/", "Oregon Legislature home", ["google", "bing"]),
              r("https://ballotpedia.org/x", "Oregon Legislature - Ballotpedia", ["google"])]
GOOD_OP = [r("https://oregonlegislature.gov/", "Oregon Legislature home", ["google"]),
           r("https://sos.oregon.gov/x", "Oregon Legislature blue book", ["google"])]
# bing: ignores quotes (phrase absent) and site: (off-.gov hosts)
BING_PLAIN = [r("https://hbomax.com/", "HBO Max", ["bing"]), r("https://example.com/", "Oregon tourism", ["bing"])]
BING_OP = [r("https://traveloregon.com/", "Travel Oregon", ["bing"]), r("https://oregon.com/", "Experience", ["bing"])]
HOSTLESS = [r("http:///go/v1/AUdh", "Oregon Legislature", ["brave"])]


def test_per_engine_status_reasons_and_operator_checks():
    plain, op = bodies(GOOD_PLAIN + BING_PLAIN + HOSTLESS, GOOD_OP + BING_OP,
                       unresponsive=[("duckduckgo", "CAPTCHA")])
    h = engine_health(REQUESTED, PHRASE, ".gov", plain, op)
    assert h["google"]["status"] == "answered" and h["google"]["quotes"] is True and h["google"]["site"] is True
    assert h["bing"]["quotes"] is False and h["bing"]["site"] is False
    assert h["brave"]["status"] == "answered" and h["brave"]["hostless"] == 1 and h["brave"]["usable"] == 0
    assert h["duckduckgo"]["status"] == "failed" and h["duckduckgo"]["reason"] == "CAPTCHA"
    assert h["mojeek"]["status"] == "silent"
    assert verdict(h)[0] == "OK"


def test_degraded_when_only_operator_blind_engines_answer():
    plain, op = bodies(BING_PLAIN + HOSTLESS, BING_OP,
                       unresponsive=[("google", "access denied"), ("brave", "too many requests"),
                                     ("duckduckgo", "CAPTCHA")])
    h = engine_health(REQUESTED, PHRASE, ".gov", plain, op)
    status, why = verdict(h)
    assert status == "DEGRADED" and "bing" in why
    assert h["google"]["reason"] == "access denied" and h["brave"]["reason"] == "too many requests"


def test_fail_when_nothing_usable_comes_back():
    plain, op = bodies(HOSTLESS, [], unresponsive=[("google", "access denied")])
    status, _ = verdict(engine_health(REQUESTED, PHRASE, ".gov", plain, op))
    assert status == "FAIL"


def test_table_names_every_requested_engine():
    plain, op = bodies(GOOD_PLAIN, GOOD_OP, unresponsive=[("duckduckgo", "CAPTCHA")])
    text = format_health(engine_health(REQUESTED, PHRASE, ".gov", plain, op))
    for e in REQUESTED:
        assert e in text
    assert "CAPTCHA" in text


@pytest.mark.parametrize("status,code", [("OK", 0), ("DEGRADED", 2), ("FAIL", 1)])
def test_check_search_cli_prints_verdict_and_exit_code(searx, capsys, status, code, monkeypatch):  # noqa: F811
    import run
    import collectors.engine_health as eh
    monkeypatch.setattr(eh, "verdict", lambda h: (status, "because"))
    cfg = {"search": {"backend": "searxng", "searxng": {"endpoint": searx}, "timeout_s": 5, "rate_limit_per_sec": 0}}
    assert run.check_search(cfg, "Acme Gateway") == code
    out = capsys.readouterr().out
    assert f"{status}: because" in out
    assert [q["q"] for q in SEEN] == ['"Acme Gateway"', '"Acme Gateway" site:.gov']  # plain + operator test


def test_verdict_wording_agrees_with_the_number_of_engines():
    one = {"brave": {"plain_usable": 2, "usable": 2, "quotes": True, "site": True}}
    two = {e: dict(one["brave"]) for e in ("google", "brave")}
    assert verdict(one) == ("OK", "brave honours quotes and site:")
    assert verdict(two) == ("OK", "brave, google honour quotes and site:")

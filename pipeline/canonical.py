"""Deterministic normalization and hashing. Same input -> same hash, every run."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

TRACKING_PARAMS = {
    "gclid", "fbclid", "msclkid", "dclid", "yclid", "mc_cid", "mc_eid",
    "ref", "ref_src", "igshid", "_hsenc", "_hsmi", "spm", "cmpid",
}
TRACKING_PREFIXES = ("utm_", "pk_", "mtm_")
DEFAULT_PORTS = {"http": "80", "https": "443"}
_WS = re.compile(r"\s+")


def sha256_hex(data: str | bytes) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def canonical_json(obj: Any) -> str:
    """Stable JSON: sorted keys, no whitespace variance, UTF-8 preserved."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def raw_hash(payload: dict[str, Any]) -> str:
    """Hash of an entire dict. Kept for generic use; evidence uses `evidence_hash`."""
    return sha256_hex(canonical_json(payload))


HASH_VERSION = 2  # bump whenever evidence_key changes, so old and new hashes are never compared


def _norm_date(value: Any) -> str | None:
    from pipeline.extract import parse_date  # local import: extract imports this module
    return parse_date(value)


def _ws(value: Any) -> str:
    return " ".join(str(value or "").split())


def evidence_key(adapter: str, payload: dict[str, Any]) -> dict[str, Any]:
    """The part of a payload that IS the evidence: what the source says, not how it was
    found, how it ranked, or what triage state it's in. Everything else stays in the
    stored payload but out of the fingerprint.

    search / http / default: normalized URL + title + publish date. The snippet is left
        out: engines pick it per query, so the same page gets different snippets.
    rss: link + guid + title + content + publish date (publisher-authored text).
        The feed URL is left out: one item in two feeds is one piece of evidence.
    local_documents: the full file text's sha256 (not the 4,000-char excerpt) for
        plain files; JSON items hash their own fields. Path/file name left out.
    threat_signal: the console's observation id + its own content_hash. Gate state,
        reason, analyst call and tier are triage status, recorded on the lead instead.
    """
    p = payload
    if adapter == "threat_signal":
        return {"v": HASH_VERSION, "tsc_observation_id": p.get("tsc_observation_id"),
                "tsc_content_hash": p.get("tsc_content_hash")}
    if adapter == "local_documents" and p.get("content_sha256"):
        return {"v": HASH_VERSION, "content_sha256": p["content_sha256"]}
    url = str(p.get("url") or "")
    key = {"v": HASH_VERSION, "url": "" if url.startswith("file:") else normalize_url(url),
           "title": _ws(p.get("title")), "published_at": _norm_date(p.get("published_at"))}
    if adapter == "rss":
        key |= {"guid": _ws(p.get("guid")), "content": _ws(p.get("snippet"))}
    elif adapter == "local_documents":
        key |= {"content": _ws(p.get("snippet"))}
    return key


def evidence_hash(adapter: str, payload: dict[str, Any]) -> str:
    return sha256_hex(canonical_json(evidence_key(adapter, payload)))


def normalize_url(url: str) -> str:
    """Canonical URL form used for dedup.

    Assumptions (current defaults):
    - http and https are the same resource (scheme forced to https; file:// kept).
    - leading `www.` is dropped; host lowercased; default ports removed.
    - fragments and known tracking params removed; remaining params sorted.
    - trailing slash removed except on the root path.
    """
    url = (url or "").strip()
    if not url:
        return ""
    parts = urlsplit(url)
    scheme = parts.scheme.lower() or "https"
    if scheme == "file":
        return "file://" + quote(unquote(parts.path), safe="/:@-._~")
    if scheme == "http":
        scheme = "https"

    host = (parts.hostname or "").lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    port = parts.port
    netloc = host
    if port and str(port) != DEFAULT_PORTS.get(parts.scheme.lower(), ""):
        netloc = f"{host}:{port}"

    path = quote(unquote(parts.path or "/"), safe="/:@-._~!$&'()*+,;=")
    path = re.sub(r"/{2,}", "/", path)
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in TRACKING_PARAMS and not k.lower().startswith(TRACKING_PREFIXES)
    ]
    query = urlencode(sorted(params))
    return f"{scheme}://{netloc}{path}" + (f"?{query}" if query else "")


def domain_of(url: str) -> str:
    parts = urlsplit(url or "")
    if parts.scheme == "file":
        return "local-file"
    host = (parts.hostname or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def normalize_text(text: str) -> str:
    return _WS.sub(" ", (text or "").casefold()).strip()


def normalize_identifier(value: str) -> str:
    """`hb9999`, `HB 9999`, `HB-9999` -> `HB 9999`; CVEs uppercased."""
    v = _WS.sub(" ", value.strip().upper())
    m = re.fullmatch(r"(HB|SB|HJR|SJR|HCR|SCR)[\s-]?(\d+)", v)
    if m:
        return f"{m.group(1)} {int(m.group(2))}"
    if v.startswith("GHSA-"):
        return "GHSA-" + v[5:].lower()  # GitHub advisory IDs are lowercase by convention
    return v


def canonical_hash(url: str, title: str = "", identifiers: tuple[str, ...] = ()) -> str:
    """Lead identity. URL wins; URL-less records fall back to title+identifiers."""
    nurl = normalize_url(url)
    if nurl:
        return sha256_hex("url|" + nurl)
    key = "|".join(sorted(normalize_identifier(i) for i in identifiers))
    return sha256_hex("noid|" + normalize_text(title) + "|" + key)


def content_hash(title: str, snippet: str) -> str:
    """Detects mirrors/syndicated copies of the same text across URLs."""
    return sha256_hex(normalize_text(title) + "\n" + normalize_text(snippet))


def lead_id_for(canonical: str) -> str:
    return "ld_" + canonical[:16]


def short_id(*parts: str, n: int = 10) -> str:
    return sha256_hex("|".join(parts))[:n]

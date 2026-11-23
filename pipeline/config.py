"""Config loading + watchlist -> concrete Query expansion."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from pipeline.canonical import canonical_json, sha256_hex, short_id
from pipeline.models import Query


def load_config(path: str | Path) -> dict[str, Any]:
    path = Path(path)
    with path.open("r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    cfg["_config_path"] = str(path.resolve())
    cfg["_base_dir"] = str(path.resolve().parent.parent)  # project root
    cfg["_config_hash"] = sha256_hex(canonical_json({k: v for k, v in cfg.items() if not k.startswith("_")}))[:12]
    _validate(cfg)
    return cfg


def resolve_path(cfg: dict[str, Any], p: str) -> Path:
    pp = Path(p)
    return pp if pp.is_absolute() else Path(cfg.get("_base_dir", ".")) / pp


def _validate(cfg: dict[str, Any]) -> None:
    tiers = cfg.get("scoring", {}).get("tiers", {})
    t1, t2 = tiers.get("tier_1_min_score", 70), tiers.get("tier_2_min_score", 40)
    if not (0 <= t2 <= t1 <= 100):
        raise ValueError(f"tier thresholds must satisfy 0 <= tier_2 ({t2}) <= tier_1 ({t1}) <= 100")
    ids = [t.get("id") for t in cfg.get("watchlist", [])]
    if len(ids) != len(set(ids)) or not all(ids):
        raise ValueError("every watchlist topic needs a unique, non-empty id")


def topic_by_id(cfg: dict[str, Any], topic_id: str) -> dict[str, Any]:
    for t in cfg.get("watchlist", []):
        if t["id"] == topic_id:
            return t
    return {"id": topic_id, "entities": [], "keywords": [], "identifiers": []}


def build_watchlist_queries(cfg: dict[str, Any], now: datetime) -> list[Query]:
    """Expand each topic along its angles. query_id hashes (topic, angle, term) only,
    so the time-boxed `delta` query keeps the same id from day to day."""
    templates: dict[str, str] = cfg.get("query_angles", {})
    since = (now - timedelta(days=int(cfg.get("delta_window_days", 7)))).date().isoformat()
    out: list[Query] = []
    for topic in cfg.get("watchlist", []):
        tid = topic["id"]
        entities = topic.get("entities", [])
        angles = topic.get("angles", list(templates))
        expansions: list[tuple[str, str, dict[str, str]]] = []
        for angle in angles:
            if angle in ("entity", "official"):
                expansions += [(angle, e, {"entity": e}) for e in entities]
            elif angle == "identifier":
                expansions += [(angle, i, {"identifier": i}) for i in topic.get("identifiers", [])]
            elif angle == "filetype":
                expansions += [
                    (angle, f"{e}|{f}", {"entity": e, "format": f})
                    for e in entities for f in topic.get("formats", [])
                ]
            elif angle == "site":
                expansions += [
                    (angle, f"{d}|{e}", {"domain": d, "entity": e})
                    for d in topic.get("target_domains", []) for e in entities
                ]
            elif angle == "official_words" and topic.get("official_terms"):
                expansions.append((angle, topic["official_terms"], {"terms": topic["official_terms"]}))
            elif angle == "delta":
                expansions += [(angle, e, {"entity": e, "since": since}) for e in entities]
        for angle, term, values in expansions:
            tmpl = templates.get(angle)
            if not tmpl:
                continue
            out.append(
                Query(
                    query_id=f"{tid}:{angle}:{short_id(tid, angle, term, n=8)}",
                    topic_id=tid,
                    angle=angle,
                    text=tmpl.format(**values),
                    term=term,
                )
            )
    # stable order, no duplicates
    seen: set[str] = set()
    uniq = []
    for q in out:
        if q.query_id not in seen:
            seen.add(q.query_id)
            uniq.append(q)
    return uniq

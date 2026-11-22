from __future__ import annotations

import copy
from datetime import UTC, datetime
from pathlib import Path

import pytest

from collectors.search_client import FixtureBackend, SearchClient
from pipeline.config import load_config
from pipeline.store import Store

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)


@pytest.fixture
def cfg(tmp_path):
    c = copy.deepcopy(load_config(ROOT / "config" / "queries.yaml"))
    c["storage"] = {
        "jsonl_path": str(tmp_path / "ledger.jsonl"),
        "sqlite_path": str(tmp_path / "index.sqlite"),
        "reports_dir": str(tmp_path / "reports"),
    }
    for src in c.get("sources", []):
        src["path"] = str(ROOT / src["path"]) if "path" in src else src.get("path")
    return c


@pytest.fixture
def store(cfg):
    s = Store(cfg["storage"]["jsonl_path"], cfg["storage"]["sqlite_path"])
    yield s
    s.close()


@pytest.fixture
def client():
    return SearchClient(FixtureBackend(ROOT / "config" / "fixtures" / "sample_results.json"),
                        rate_limit_per_sec=0, sleep=lambda s: None)

"""scripts/rescore_ledger.py: replaying a run's raw hits with unchanged code changes nothing."""

import hashlib
import importlib.util

from pipeline.investigate import Investigation
from tests.conftest import NOW, ROOT

spec = importlib.util.spec_from_file_location("rescore_ledger", ROOT / "scripts" / "rescore_ledger.py")
rescore_ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rescore_ledger)


def test_rescore_with_same_code_reproduces_every_tier_and_leaves_source_alone(cfg, store, client, tmp_path):
    Investigation(cfg, store, client, "Acme Gateway", now=NOW).run()
    store.close()
    ledger = tmp_path / "ledger.jsonl"
    before = hashlib.sha256(ledger.read_bytes()).hexdigest()
    s = rescore_ledger.rescore(ledger, tmp_path / "out", ROOT / "config" / "queries.yaml")
    assert s["leads_rescored"] == s["leads_source"] > 0
    assert s["tier_changes"] == [] and s["missing_in_rescore"] == []
    assert hashlib.sha256(ledger.read_bytes()).hexdigest() == before

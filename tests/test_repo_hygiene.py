"""Run configs (config/queries.<name>.yaml) stay out of git; config/queries.yaml stays in."""

import shutil
import subprocess

import pytest

from tests.conftest import ROOT

pytestmark = pytest.mark.skipif(not (ROOT / ".git").exists() or not shutil.which("git"), reason="not a git checkout")


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)


def test_run_configs_are_ignored_and_main_config_is_not():
    assert git("check-ignore", "-q", "config/queries.base.yaml").returncode == 0
    assert git("check-ignore", "-q", "config/queries.v2.yaml").returncode == 0
    assert git("check-ignore", "-q", "config/queries.yaml").returncode == 1   # 1 = not ignored


def test_no_run_config_is_tracked():
    tracked = git("ls-files", "config").stdout.split()
    assert "config/queries.yaml" in tracked
    assert [f for f in tracked if f.startswith("config/queries.") and f != "config/queries.yaml"] == []

"""REPOLACE_TEST_SHARD: the shards of a selection are disjoint and together are all of it.

A shard option that dropped a test would look like a green build, so the partition is checked by
running real pytest over a small suite rather than by reading the slice.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def suite(tmp_path):
    shutil.copy(ROOT / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers =\n    db: x\n    docker: x\n")
    (tmp_path / "test_many.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('n', range(11))\ndef test_n(n): pass\n"
        "@pytest.mark.db\ndef test_marked(): pass\n"
    )
    return tmp_path


def run(suite: Path, shard: str | None) -> tuple[int, set[str], str]:
    env = {k: v for k, v in os.environ.items() if k != "REPOLACE_TEST_SHARD"}
    if shard is not None:
        env["REPOLACE_TEST_SHARD"] = shard
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-v", "-m", "not db", "-p", "no:cacheprovider"],
        cwd=suite, env=env, capture_output=True, text=True, timeout=60, check=False,
    )
    return done.returncode, set(re.findall(r"^(\S+::\S+) PASSED", done.stdout, re.MULTILINE)), done.stdout + done.stderr


def test_the_shards_partition_the_selection(suite):
    _, everything, _ = run(suite, None)
    shards = [run(suite, f"{i}/3")[1] for i in range(3)]

    assert len(everything) == 11
    assert set().union(*shards) == everything
    assert sum(map(len, shards)) == len(everything)
    assert max(map(len, shards)) - min(map(len, shards)) <= 1


@pytest.mark.parametrize("raw", ["", "3/3", "1", "a/b", "-1/2", "0/0"])
def test_a_malformed_shard_stops_the_run(suite, raw):
    code, passed, output = run(suite, raw)

    assert code == pytest.ExitCode.USAGE_ERROR
    assert not passed
    assert "REPOLACE_TEST_SHARD" in output

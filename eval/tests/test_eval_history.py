"""`repolace-eval history`: one line per recorded run, never pooled, a rate only where there is one."""

import csv
import json

import pytest
from harness.history import DEFAULT_DATA_DIR, HistoryError, load_run, load_runs, main, render


def export(root, run_id, outcomes, *, created="2026-01-01T00:00:00+00:00", instances=("a", "b"), runs=2, **manifest):
    """`outcomes` is {(instance, run index): (status, outcome)}; a pair left out has no row at all."""
    directory = root / run_id
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps({
        "eval_run_id": run_id, "created_at": created, "git_sha": "c" * 40, "model": "m",
        "instance_ids": list(instances), "runs_per_instance": runs, **manifest,
    }))
    with (directory / "tasks.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["instance_id", "run_index", "status", "outcome", "latency_s"])
        writer.writerows([i, k, status, outcome, "10"] for (i, k), (status, outcome) in outcomes.items())
    (directory / "llm_stage.csv").write_text("cost_usd\n0.25\n0.50\n")
    return directory


OK, NO = ("completed", "passed"), ("completed", "failed")
FULL = {("a", 0): OK, ("a", 1): OK, ("b", 0): NO, ("b", 1): ("failed", "")}


def test_a_complete_run_has_a_rate_over_everything_it_planned(tmp_path):
    run = load_run(export(tmp_path, "r", FULL))
    assert (run.passed, run.planned, run.harness_errors, run.spent, run.median_seconds) == (2, 4, 1, 0.75, 10)
    assert run.interval == (0.0, 1.0)
    assert "2/4 (50.0%)" in render([run])


@pytest.mark.parametrize("row", [("completed", "passed_with_test_edit"), ("completed", ""), ("failed", "passed"), ("conflicting", "passed")])
def test_only_a_clean_pass_counts(tmp_path, row):
    assert load_run(export(tmp_path, "r", {**FULL, ("a", 0): row})).passed == 1


def test_a_pull_request_run_counts_its_passes(tmp_path):
    assert load_run(export(tmp_path, "r", {**FULL, ("b", 0): ("pr_opened", "passed")})).passed == 3


@pytest.mark.parametrize("change", [{("b", 1): ("queued", "")}, {("b", 1): ("running", "")}, None], ids=["queued", "running", "no row"])
def test_an_unfinished_run_gets_no_rate(tmp_path, change):
    rows = {**FULL, **change} if change else {k: v for k, v in FULL.items() if k != ("b", 1)}
    run = load_run(export(tmp_path, "r", rows))
    text = render([run])
    assert run.partial and run.interval is None
    assert "2 so far" in text and "3 of 4 rows finished" in text and "%)" not in text


def test_a_re_run_of_chosen_rows_gets_no_rate_and_sits_with_its_set(tmp_path):
    export(tmp_path, "grid", FULL)
    export(tmp_path, "again", {("b", 1): OK}, created="2026-01-02T00:00:00+00:00", instances=("b",), rows=["b#1"])
    text = render(load_runs(tmp_path))
    assert text.count("## ") == 1 and "1 of 1 re-run rows" in text and "chosen rows" in text


def test_different_sets_are_in_different_tables_and_runs_are_in_time_order(tmp_path):
    export(tmp_path, "z-first", FULL)
    export(tmp_path, "a-second", FULL, created="2026-01-02T00:00:00+00:00", roles=True)
    export(tmp_path, "v2", {("a", 0): OK, ("c", 0): OK}, instances=("a", "c"), runs=1)
    text = render(load_runs(tmp_path))
    assert text.count("## 2 instances") == 2
    assert text.index("z-first") < text.index("a-second") and "role split" in text


def test_a_broken_export_is_named(tmp_path, capsys):
    export(tmp_path, "r", FULL)
    (tmp_path / "r" / "tasks.csv").unlink()
    with pytest.raises(HistoryError, match="FileNotFoundError"):
        load_run(tmp_path / "r")
    assert main(["--data-dir", str(tmp_path)]) == 1
    assert "/r:" in capsys.readouterr().err


def test_the_committed_file_is_current():
    committed = DEFAULT_DATA_DIR.parent / "HISTORY.md"
    assert committed.read_text() == render(load_runs(DEFAULT_DATA_DIR)), (
        "run `repolace-eval history --out BENCHMARK/HISTORY.md`"
    )

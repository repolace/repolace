"""`repolace-eval history`: every recorded run, oldest first, from the exported files in `BENCHMARK/data/`.

Each run is one line with its own figures. Nothing here pools runs, subtracts one rate from another or marks a
winner: comparing two runs is `BENCHMARK/analysis/stats.py`'s job, paired by instance. Runs over different
instance sets are in different tables, because their rates answer different questions.

It needs no database, so it reads the exported manifests itself: the variants' manifests carry a `roles` key that
`run_manifest.load_manifest` refuses.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from harness.metrics import cluster_bootstrap_interval, percentile

DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "BENCHMARK" / "data"
#: What tells apart runs that share a model. The manifests do not say what a branch changed.
NOTES = {"sweep-e1": "early-edit nudge"}


class HistoryError(ValueError):
    """An exported run is missing a file or has a shape this cannot read."""


@dataclass(frozen=True)
class Run:
    id: str
    created_at: str
    git_sha: str
    model: str
    note: str
    instances: frozenset[str]
    #: Set when the run planned chosen rows and not a whole grid.
    is_rerun: bool
    planned: int
    finished: int
    passed: int
    harness_errors: int
    interval: tuple[float, float] | None
    spent: float
    median_seconds: float | None

    @property
    def partial(self) -> bool:
        return self.finished < self.planned


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="") as handle:
        return list(csv.DictReader(handle))


def load_run(directory: Path) -> Run:
    try:
        manifest = json.loads((directory / "manifest.json").read_text())
        tasks, stages = _rows(directory / "tasks.csv"), _rows(directory / "llm_stage.csv")
        chosen = manifest.get("rows")
        pairs = (
            {(i, int(k)) for i, _, k in (row.rpartition("#") for row in chosen)}
            if chosen
            else {(i, k) for i in manifest["instance_ids"] for k in range(manifest["runs_per_instance"])}
        )
        by_pair = {(t["instance_id"], int(t["run_index"])): t for t in tasks}
        # The manifest decides the denominator: a planned row that is not there is unfinished.
        rows = {pair: by_pair.get(pair) for pair in pairs}
        done = [t for t in rows.values() if t is not None and t["status"] not in ("queued", "running")]
        passes = {pair for pair, t in rows.items() if t is not None and (t["status"], t["outcome"]) in PASSING}
        instances = sorted({i for i, _ in pairs})
        whole = not chosen and len(done) == len(pairs)
        return Run(
            id=manifest["eval_run_id"], created_at=manifest["created_at"], git_sha=manifest["git_sha"],
            model=manifest["model"], note="role split" if manifest.get("roles") else NOTES.get(manifest["eval_run_id"], ""),
            instances=frozenset(instances), is_rerun=bool(chosen), planned=len(pairs), finished=len(done),
            passed=len(passes), harness_errors=sum(t["status"] == "failed" for t in done),
            interval=cluster_bootstrap_interval(
                [sum(i == j for j, _ in passes) for i in instances], [sum(i == j for j, _ in pairs) for i in instances]
            ) if whole else None,
            spent=sum(float(s["cost_usd"] or 0) for s in stages),
            median_seconds=percentile([float(t["latency_s"]) for t in done if t["latency_s"]], 50),
        )
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise HistoryError(f"{directory}: {type(exc).__name__}: {exc}") from exc


#: The headline's definition of a pass (a PR-mode run ends `pr_opened`). `passed_with_test_edit` is not one.
PASSING = {("completed", "passed"), ("pr_opened", "passed")}


def load_runs(data_dir: Path) -> list[Run]:
    runs = [load_run(path.parent) for path in sorted(Path(data_dir).glob("*/manifest.json"))]
    if not runs:
        raise HistoryError(f"{data_dir}: no exported run (<run>/manifest.json)")
    return sorted(runs, key=lambda r: (r.created_at, r.id))


def _set_of(run: Run, sets: Sequence[frozenset[str]]) -> frozenset[str]:
    """The run's own instances, or for a re-run of chosen rows the smallest set that contains them."""
    if not run.is_rerun:
        return run.instances
    return min((s for s in sets if run.instances <= s), key=lambda s: (len(s), sorted(s)), default=run.instances)


def _line(run: Run) -> str:
    what = run.model + (f", {run.note}" if run.note else "")
    if run.is_rerun:
        rate, interval = f"{run.passed} of {run.planned} re-run rows", "not a rate: chosen rows"
    elif run.partial:
        rate, interval = f"{run.passed} so far", f"not a rate: {run.finished} of {run.planned} rows finished"
    else:
        assert run.interval is not None or len(run.instances) < 2
        rate = f"{run.passed}/{run.planned} ({run.passed / run.planned:.1%})"
        interval = f"{run.interval[0]:.0%} to {run.interval[1]:.0%}" if run.interval else "one instance"
    median = "" if run.median_seconds is None else f"{run.median_seconds:,.0f} s"
    cells = (
        run.id, run.created_at[:10], f"`{run.git_sha[:7]}`", what, rate, interval, str(run.harness_errors),
        f"${run.spent:.2f}", median,
    )
    return "| " + " | ".join(cells) + " |"


def render(runs: Sequence[Run]) -> str:
    sets = sorted({r.instances for r in runs if not r.is_rerun}, key=lambda s: (len(s), sorted(s)))
    groups: dict[frozenset[str], list[Run]] = {}
    for run in runs:
        groups.setdefault(_set_of(run, sets), []).append(run)
    out = [
        "# Benchmark history",
        "",
        "Written by `repolace-eval history` from `BENCHMARK/data/`. Do not edit it by hand.",
        "",
        "Every line is one run on its own. Do not add lines together, and do not read a difference between two rates as",
        "a result: the intervals are wide and overlap. A paired comparison is in `BENCHMARK/REPORT.md` or",
        "`BENCHMARK/site/data/report.json`. A pass is a task scored `passed`; every other planned row is a non-pass,",
        "rows lost to the harness included. The interval is a 95% bootstrap over instances; its ends move by about two",
        "points with the random seed, so another document can show a slightly different one for the same run.",
    ]
    for members, rows in groups.items():
        digest = hashlib.sha256("\n".join(sorted(members)).encode()).hexdigest()[:8]
        out += [
            "", f"## {len(members)} instances (set `{digest}`)", "",
            "| Run | Enqueued | Commit | Model | Passed | Interval | Harness errors | Model spend | Median time |",
            "|---|---|---|---|---|---|---|---|---|",
            *(_line(run) for run in rows),
        ]
    return "\n".join(out) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="repolace-eval history", description="List every recorded benchmark run over time.", allow_abbrev=False
    )
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--out", type=Path, help="write here instead of printing")
    args = parser.parse_args(argv)
    try:
        text = render(load_runs(args.data_dir))
    except HistoryError as exc:
        print(f"repolace-eval history: {exc}", file=sys.stderr)
        return 1
    if args.out:
        args.out.write_text(text)
    else:
        print(text, end="")
    return 0

# Benchmark

After reading this page you will know what the repolace benchmark measures, what number it produced and how far to trust it, and how to reproduce the run.

The headline: **29 of 54 (53.7%)**, with a 95% interval over instances of 35 to 72%. Read the caveats in [How far to trust it](#how-far-to-trust-it) before quoting it.

## What it measures

The benchmark runs the same pipeline a product task runs, on 18 real issues, and records for each task whether it passed, what it cost and how long it took. It exists so the claim "an agent takes a GitHub issue and fixes it" comes with a success rate, a cost per task and a latency, not a demo.

The 18 instances are a filtered subset of SWE-bench Verified: pure-Python pytest repositories (pytest, sphinx, pylint, seaborn, flask), gold-validated, with a simple-fix filter. Each instance is a private `bench-<instance_id>` repository in the project's GitHub organization, with GitHub Actions disabled before the first push.

A task **passes** when every curated fail-to-pass test is green at the end, with no regression in the tests that passed at the base commit, and the agent did not edit tests. A `passed_with_test_edit` is never counted as a pass. The hidden fail-to-pass tests are laid over the sandbox export only, so the agent cannot read them or run them (see [security.md](security.md)).

## The result

Single agent, Gemini 3.1 Pro on Vertex AI (`vertex-gemini-3-1-pro-preview`), 18 instances, 3 runs each (54 planned rows), run with `--no-pr`. Per-task caps: $2, 150 model calls, 40 steps per attempt, 3 scored attempts, one hour of agent time.

| Definition | Passed | Rate | 95% interval |
|---|---|---|---|
| **sweep-4, official**: passed / planned, with the 12 rows lost to provider rate limits counted as non-passes | 29 / 54 | **53.7%** | 35.2 to 72.2 (bootstrap over instances) |
| sweep-4, secondary: passed / rows that finished (not the headline) | 29 / 42 | 69.0% | 54.0 to 80.9 (row-level Wilson) |
| sweep-4b alone: the re-run of the 12 lost rows | 6 / 12 | 50.0% | 25.4 to 74.6 (Wilson) |
| Hand-stated substitution: each lost row replaced by its re-run | 35 / 54 | 64.8% | 44.4 to 83.3 (bootstrap over instances) |

**The first row is the headline.** The last row is a calculation done by hand: `repolace-eval report` never pools runs, so 35/54 is not a tool output. It is defensible, because a row lost to HTTP 429 says nothing about the agent and the re-run used the same instances, model, limits and code. It is still not the official figure and appears only labelled as a substitution.

### Cost, latency and stop reasons

These figures are computed over the **54 final rows**, meaning the sweep-4 rows with each lost row replaced by its sweep-4b re-run. They are not figures for the 29/54 row above.

| Measure | Value |
|---|---|
| Mean cost per task | $0.751 (median $0.645, largest $1.82, below the $2 cap) |
| Cost per pass | $1.16 ($40.54 over the 35 passes of the final rows); $1.26 counting $3.64 wasted on the lost rows |
| Median task time | 1,106 s (claim to terminal write, with 1 to 3 tasks sharing the machine, image build and index waits included) |
| Tasks that ended on the step cap | 28 of 54 (52%); 11 of those passed |
| Tasks that ended by submitting | 26 of 54; 24 of those passed |

By repository, over the final rows: pytest 18/18, flask 3/3, sphinx 11/18, pylint 2/9, seaborn 1/6. Removing the six pytest instances leaves 17/36 (47.2%), against 64.8% for the same final rows (35/54, the hand-stated substitution), so repository mix moves the rate by about 17 points.

Runs of one instance are strongly correlated (ICC 0.69), so the 54 rows carry about as much evidence as 23 independent ones. That is why the interval is taken over instances, not rows.

Full tables, tests and figures: [BENCHMARK/REPORT.md](../BENCHMARK/REPORT.md). Every number in the report is in [BENCHMARK/analysis/results.json](../BENCHMARK/analysis/results.json).

## How far to trust it

- **A first measurement, not a score.** One instance moves the rate by 5.6 points. The interval is 35 to 40 points wide. Comparing two configurations on these 18 instances needs a gap of roughly 40 points to call them different.
- **Contamination.** The instances are public SWE-bench Verified issues that models have probably seen, so a pass cannot be told apart from recall. This is not the published Verified score and does not predict performance on unseen issues.
- **Subset.** The 18 are not the official set. Six are pytest and all pass.
- **Provider loss.** Twelve rows ended as harness errors when Vertex AI answered `429 RESOURCE_EXHAUSTED` after the gateway's bounded retries. The headline counts them as non-passes.
- **Pull-request opening is not part of the headline.** The sweeps above used `--no-pr`. A separate sweep without it (`sweep-pr-1`, one run per instance) passed 11 of 18 and opened 11 pull requests on private benchmark repositories, one per pass and none for a non-pass, for $11.49 in total. It is not pooled with the headline.
- **A repeat run shows no detectable difference, and does not narrow the interval.** `sweep-6` (2026-11-14 to 15) ran the same grid again with the same model and limits and `--no-pr`, except that a rate-limited call was retried up to 21 times instead of sweep-4's 9, and the waits count against the agent's hour. It passed 28 of 54 (51.9%, interval 31.5 to 72.2%) as `repolace-eval report` computes it; with its 3 rows lost to rate limits replaced by their re-runs, 31 of 54 (57.4%), a hand-stated substitution. Comparing the two substituted runs, 15 of the 18 instances scored the same number of passes, and the other 3 each did better in sweep-4. With so few differing instances no test can reach a small p (the exact sign-flip p is 0.25, its floor here), so this is no evidence either way; comparing the official runs, 8 instances differ, 4 each way. Pooling both substituted runs by hand gives 66 of 108 (61.1%) with an interval over instances of 40.7 to 80.6%, no narrower than sweep-4's: the uncertainty is in which 18 issues were sampled, so more runs of the same issues barely tighten it. On the same definitions as sweep-4's figures above, sweep-6 cost $0.96 per task and $1.67 per pass, with a median of 986 s; $52.38 was spent in total. Neither figure replaces the headline. Details in [BENCHMARK/REPORT.md](../BENCHMARK/REPORT.md) section 11.
- **The feedback filter is not an absolute barrier.** Hidden tests are kept from the agent's feedback by a filter, and a deliberately adversarial agent could still try to signal through it.
- **No variant has been shown to beat the single agent.** The role split (`sweep-r2`, 30/54) and the mixed-model roles variant (`sweep-m1`, 23/54) are complete 54-row grids with no detectable difference from the single agent (exact McNemar on run index 0: 3 to 0 and 4 to 0 for the baseline, p = 0.25 and 0.125). Neither is merged. The early-edit nudge (`sweep-e1`, 31/54) did not help either: on run index 0 it is 2 to 0 for the single agent (p = 0.5), and over all three runs no instance did better and four did worse (exact sign test p = 0.125, exploratory). It did not do what it was built for: the median first edit was model call 11, against 11.5. These comparisons use the 35/54 substituted figure above. Every recorded run is listed in [BENCHMARK/HISTORY.md](../BENCHMARK/HISTORY.md).

## How a run is built

The `repolace-eval` subcommands, in the order a run uses them:

| Subcommand | Does |
|---|---|
| `select` | Chooses instances from SWE-bench Verified (needs network) and writes `eval/instances/<id>.json` |
| `fork` | Creates the private `bench-<id>` repositories and pushes each base commit. Needs a separate GitHub token |
| `enqueue` | Writes the run manifest, then inserts the task rows idempotently |
| `run` | Starts task subprocesses K at a time and waits for them |
| `gold` | Reads two gold runs and writes `eval/instances/VALIDATION.md` |
| `report` | Writes the report from the database and the manifest |
| `retrieval` | Evaluates retrieval strategies with no model calls |

Flags (from each module's argument parser; run `uv run --all-packages repolace-eval <subcommand> --help` for the text):

- `select`: `--count` (default 25), `--max-per-repo` (6), `--seed` (0), `--instances-dir`, `--cache-dir`, `--specs`, `--overwrite`, and dataset options `--dataset`, `--config`, `--split`, `--endpoint`.
- `fork`: `--instances` (comma-separated ids or `all`), `--instances-dir`, `--bench-repos-file`, `--cache-dir`, `--add-to-installation <id>`, `--delete` with `--yes`.
- `enqueue`: `--eval-run-id` (required), `--instances`, `--runs` (3), `--rows 'instance#index,...'` (plan only those rows, for a re-run of rows lost outside the agent), `--agent llm|stub|gold`, `--model`, `--timeout-seconds`, `--open-pr-on-failure`, `--allow-dirty-tree`, `--instances-dir`, `--bench-repos-file`, `--runs-dir`.
- `run`: `--eval-run-id` (required), `-k`/`--concurrency` (3), `--timeout-seconds`, `--agent llm|gold`, `--no-pr`, `--model`, `--max-total-usd`, `--limit`, `--mark-abandoned`, `--runs-dir`.
- `gold`: `--runs` (default `gold-1,gold-2`), `--instances-dir`, `--output`, `--runner-timeout-seconds`.
- `report`: `--run` and `--gold-run` (each repeatable), `--instances-dir`, `--runs-dir`, `--expect`/`--no-expect`, `--allow-partial`, `--supersede none|latest`, `--format markdown|json`, `--output`, `--predictions`, `--predictions-run-index`.
- `retrieval`: `--plan`, `--repos`, `--strategies`, `--query-strategies`, `--max-instances-per-repo`, `--max-chunks-per-repo` (40,000), `--max-index-equivalents` (35), `--min-gain-pp` (10.0), `--instances-dir`, `--cache-dir`, `--format`, `--output`.

### How the number is computed

`passed / planned`, where *planned* is the grid in the run's manifest (instances times runs). Every planned row that is not a pass is a non-pass, whatever the reason: a failure, a harness error, an unscoreable instance, a pass that edited tests. Excluding rows after seeing results is cherry-picking, so the headline does not. The rate over only the scoreable rows is printed as a labelled secondary figure. A planned row that is missing or still running withholds the headline unless you pass `--allow-partial`.

### Gold validation comes first

Before any agent run, the reference fix of each instance goes through the real pipeline twice at no model cost. An instance that does not score `passed` both times is dropped, not fixed. This found the instrument faults (missing dependencies, `setuptools_scm` needing `.git`, truncated test ids) that would otherwise have counted against the agent.

## Reproduce the run

The order is also in the archived runbook [PHASE1_TESTING.md](PHASE1_TESTING.md), with a read-only preflight script. You need the rootless Docker daemon, Postgres, a GitHub App installed on the bench repositories, and a provider key. The recorded run cost about $44 in model calls.

```bash
export DOCKER_HOST=unix:///run/user/$(id -u)/docker.sock
M=vertex-gemini-3-1-pro-preview

# 1. The 18 instance files are committed in eval/instances/, so `select` is only for regenerating them
#    (it refuses to overwrite without --overwrite). `fork` creates private bench repositories in
#    YOUR GitHub organisation; eval/instances/bench_repos.toml maps the committed instances to the
#    author's `repolace/bench-*` repositories, so point it at your own before enqueueing.
REPOLACE_BENCH_GITHUB_TOKEN=... uv run --all-packages repolace-eval fork

# 2. Gold validation: twice, no model cost, no PRs.
uv run --all-packages repolace-eval enqueue --eval-run-id gold-1 --agent gold --runs 1
uv run --all-packages repolace-eval run --eval-run-id gold-1 --agent gold
uv run --all-packages repolace-eval enqueue --eval-run-id gold-2 --agent gold --runs 1
uv run --all-packages repolace-eval run --eval-run-id gold-2 --agent gold
uv run --all-packages repolace-eval gold --runs gold-1,gold-2

# 3. A dry run on a few instances to see real cost, then the sweep.
uv run --all-packages repolace-eval enqueue --eval-run-id dry-1 --agent llm --model $M \
  --instances pallets__flask-5014,pytest-dev__pytest-7236,pylint-dev__pylint-4604 --runs 1
uv run --all-packages repolace-eval run --eval-run-id dry-1 --agent llm --model $M \
  -k 1 --max-total-usd 3 --no-pr
uv run --all-packages repolace-eval enqueue --eval-run-id sweep-1 --agent llm --model $M
uv run --all-packages repolace-eval run --eval-run-id sweep-1 --agent llm --model $M \
  -k 3 --max-total-usd <cap> --no-pr

# 4. The report.
uv run --all-packages repolace-eval report --run sweep-1 --gold-run gold-1 --gold-run gold-2
```

The bench token goes inline on the one `fork` command and is never put in `.env`. `-k` is a RAM decision: about 4 GB per child. `enqueue` refuses a modified tracked tree and records the commit, so run it from a clean checkout. A task row is never re-queued; rows lost to the provider are re-run as a new run id with `enqueue --rows`.

To regenerate the recorded analysis from the committed data:

```bash
python3 -I BENCHMARK/analysis/analyze.py
```

## The retrieval grid

`repolace-eval retrieval` measures whether retrieval finds the code a fix changed, per embedding strategy, with no model calls. The embedder reads only the first 128 tokens of a chunk, so the grid compares four index strategies (`truncate`, `head_tail`, `windows`, `signature_docstring`) by two query strategies (`truncate`, `head_tail`): eight cells, with `truncate / truncate` as the baseline.

The switch rule was written before any number existed: a cell replaces the baseline only if its paired chunk-MRR gain is at least 10 percentage points **and** its 95% bootstrap interval over instances excludes zero.

**No cell met the rule.** Over the 18 instances, the baseline chunk MRR was 7.3%. The best gains were +5.3 points for `signature_docstring / truncate` (interval 0.0 to +14.8) and +5.3 points for `windows / truncate` (interval -10.1 to +20.6). Both fall short of 10 points, and the second interval includes zero. The default strategy therefore stays `truncate`.

On repolace's own 238 chunks, 99 (41.6%) exceed the 128-token window (measured once; re-measure before quoting it for another corpus). Source: `.claude/rules/open-questions.md` (the measurement is recorded there).

## The live reports

The public site serves two interactive reports built from this data:

- `/benchmark/`: the sweep report with figures
- `/retrieval-benchmark/`: the retrieval grid

They are static pages generated from `report.json` and `retrieval.json`; nothing on them is typed by hand except wording.

## Related

- [BENCHMARK/README.md](../BENCHMARK/README.md): file index of the recorded run
- [.claude/rules/benchmark.md](../.claude/rules/benchmark.md): design decisions of the harness
- [.claude/rules/no-oracle.md](../.claude/rules/no-oracle.md): how hidden tests stay hidden
- [Architecture](architecture.md)

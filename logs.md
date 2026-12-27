# logs.md

What happened, in order, newest entry last. Facts only: what was run, found or changed, with the file or command that proves it. No reasoning and no choices here; those go in `decisions.md`. Entries are never rewritten. A later entry that corrects an earlier one says so and links it.

Entry format: `## YYYY-MM-DD - short title`, then bullets. Mark anything not checked this session as `unverified`.

---

## 2026-12-27 - Phase 2 status audit and role-split sweeps found

- State on `main` at `599aa0f` (2026-12-11, merge of PR #97). Uncommitted: formatting and two comments in `pipeline/repolace_pipeline/run.py` and `rag/retrieval/index.py`; untracked `log.json` (a 2026-12-14 product run on `repolace/demo-config-parser` issue 1: outcome `failed`, stop reason `step_cap`, no PR because PRs were off).
- `git fetch --all --tags --prune` run this session. `origin/phase-2/agents` is still `90c0be7` (2026-10-25), 13 commits ahead of its merge base and 163 behind `origin/main`.
- Phase 2 bullets: worker pool, conflict resolver and UI are on `main` (files per the audit: `worker/repolace_worker/tasks.py`, `pipeline/repolace_pipeline/conflicts.py`, `api/repolace_api/ui/`). Only the role split is unmerged.
- Role-split sweeps are recorded in `BENCHMARK/data/` (not in `eval/runs/`; their manifests point at the `repolace-roles` and `repolace-mixed` worktrees, absent from this checkout). Counts read from each `counts.json` and `manifest.json`:
  - `sweep-r1`, 2026-10-25, `2a57210`: 54 rows planned, 2 passed, 5 failed, 3 failed-without-outcome, 44 never ran. Partial.
  - `sweep-r2`, 2026-10-28, `90c0be7`, Gemini 3.1 Pro, roles on: 54 rows, 30 passed, 24 failed. Complete.
  - `sweep-m1`, 2026-10-28, `196bbfe` (`exp/roles-mixed`), 3.8 Flash editor with 3.1 Pro for plan, review and debug: 54 rows, 23 passed, 31 failed. Complete.
  - `sweep-4` (single agent, headline), 2026-10-23, `f02ccb3`: 29 passed, 13 failed, 12 lost without outcome.
- From `BENCHMARK/site/data/report.json` as relayed by a subagent, not opened directly (unverified): `sweep-r2` interval 35 to 76%, McNemar against the baseline 3 to 0 (p = 0.25); `sweep-m1` interval 20 to 65%, 4 to 0 (p = 0.125). Cost per task about $0.69 (r2) and $0.33 (m1), totals derived, not recorded.
- Docs found stale against the above: `CLAUDE.md` (Phase 1 status, "partial runs"), `docs/benchmark.md:55`, `README.md:14`, `docs/INTERVIEW_GUIDE.md:744-754` and `:854`, `BENCHMARK/blog-facts.md:157-179`. Not yet edited.
- Completion dates of `sweep-r2` and `sweep-m1` are not recorded in any doc; only their start times are.
- Mistake worth keeping: the first status answer in this session said the split had only partial runs, because the first search covered `eval/runs/` and `docs/` but not `BENCHMARK/data/`. A file-based status check has to cover `BENCHMARK/data/` for any benchmark claim.

## 2026-12-27 - Phase 2 closed; stale role-split statements corrected

- The user decided to close Phase 2 (see `decisions.md`). Corrected the role-split wording in `CLAUDE.md`, `README.md`, `docs/benchmark.md`, `docs/INTERVIEW_GUIDE.md`, `BENCHMARK/REPORT.md` and `BENCHMARK/blog-facts.md`, by an exact-match script that asserted one hit per edit.
- Before writing figures into `CLAUDE.md` I re-read `BENCHMARK/site/data/report.json`: `sweep-r2` 30/54 (rate 0.556), McNemar baseline-only 3, variant-only 0, both passed 9, both failed 6, p = 0.25, Holm 0.5; `sweep-m1` 23/54 (0.426), 4 to 0, both passed 8, both failed 6, p = 0.125, Holm 0.375. The baseline there is the 35/54 substitution (0.648).
- Found while doing it: `sweep-e1` (early-edit nudge) is also a complete grid, 31 passed and 23 failed per `BENCHMARK/data/sweep-e1/counts.json`. `CLAUDE.md` used to list the early-edit nudge as unmeasured. Its comparison against the baseline was not examined and is not summarised in the docs. Open item.
- The interval figures for r2 and m1 (35 to 76%, 20 to 65%) and the per-task costs come from the subagent's reading of `report.json` and were not re-checked by me. unverified.
- Not changed: uncommitted `run.py` and `index.py` formatting, and untracked `log.json`; left out of the Phase 2 commit.

## 2026-12-27 - Phase 3 started: every suite in CI

- `.github/workflows/ci.yml` added. Before it, only `api/tests` and six site test files ran in CI (`deploy-app.yml`, `deploy-site.yml`).
- Running every suite in a clean worktree with no `.env` found three failures that a developer machine hid. `api/tests/test_docs_site.py::test_committed_pages_are_current`: commit `80b4d9d` changed `docs/benchmark.md` and not the built page. Two cases of `eval/tests/test_eval_runner.py::test_a_real_runner_process_given_the_signal_kills_its_children`: the child needed `REDIS_URL` and `CELERY_BROKER_URL` from the repository's `.env`. All three fixed.
- `REPOLACE_TEST_SHARD` added (`conftest.py`): the pipeline suite took 9 min 5 s as one process beside the other suites.
- AWS: the CLI profile `repolace` does not exist on this machine yet, so the account is not verified and nothing has run there.

## 2026-12-27 - PR #98 merged; tracing written

- PR #98 merged as `fe86d72` after its first CI run on GitHub: 13 of 13 checks passed, the slowest job 3 min 24 s. Merging queued `deploy-app` and `deploy-site`, both waiting for approval.
- Tracing (branch `phase-3/tracing`): `shared/repolace_shared/telemetry.py`, migration 0022 (`tasks.traceparent`), spans for enqueue, task, stage, model call, tool call and sandbox run. Off unless `TELEMETRY_OTLP_ENDPOINT` is set. Reasoning in `.claude/rules/observability.md`.
- Shown by tests with the real graph, tools and gateway client and a fake provider and sandbox: one connected trace per task, and a sentinel planted in the issue, the model's replies and a test id is in no span.
- Not shown: a trace through a real broker and worker, or into a real collector (Tempo). Those are the next steps.
- `task_id` is now on the claim and heartbeat log lines, which lacked it.

## 2026-12-27 - PR #99 merged; metrics and log export written

- PR #99 (tracing) merged after 13 of 13 checks passed.
- Branch `phase-3/metrics-logs`: queue gauges from the maintenance worker, a trace id on every log line, log export, and a span for each retry wait.
- Found by the sentinel test: product tasks' `pipeline.score` line names test ids, and log lines carry error text. The printed lines are unchanged; the exported copy carries neither.
- Corrected: the first version of the span leak test (PR #99) ended in `llm_error` before the PR stage, because its scripted run retried, so it did not cover the last stages. It now asserts that the task opens its PR; no leak was found.

## 2026-12-27 - PR #100 merged; local Grafana stack

- PR #100 (metrics and logs) merged after 13 of 13 checks passed.
- Branch `phase-3/grafana-stack`: `infra/observability/` (collector, Tempo, Prometheus, Loki, Grafana), three dashboards, five alerts, the compose profile `observability`.
- Run on the rootless daemon with synthetic tasks sent through `repolace_shared.telemetry`: all three signals arrive, a request without the token gets 401, every dashboard was rendered in headless Chromium and looked at, and one trace opened with its 17 spans.
- Found: with running totals, `increase()` showed 0 tasks and no spend for the first tasks. Switched to delta storage; seven tasks sent across a collector restart then summed exactly ($0.28, 28 calls, 1 failed).
- Not shown: a real task in it, following a trace to its logs by clicking, or the AWS copy.

## 2026-12-27 - PR #101 merged; end-to-end tests

- PR #101 (local Grafana stack) merged after 13 of 13 checks passed.
- Branch `phase-3/e2e-tests`: `e2e/tests` enqueues through the API's own route and runs the task in a real Celery worker over RabbitMQ, with a scripted model. Passing: one pull request, the final row and one connected trace at a stub collector; a message delivered twice; a lost message republished by the sweeper in the same trace; a worker child killed mid-task (row `runner: abandoned`, no pull request, the next task runs); an unreachable collector.
- The planted sentinel is in the pull request and in nothing the collector received, over the wire this time.
- `test_with_the_real_sandbox` passed once on the rootless daemon: the repository's suite ran in real containers, still with a scripted model. It is not in CI.
- Database tests added for `testruns.record_test_run`, the agent's search tool, and the waitlist insert under the site role's own grants. The plan also listed `github_sync.py`; the webhook and admin-command tests already cover it.
- Found, not fixed: a maintenance worker told to stop while a job is running can hang for ever (Celery's shutdown reads a pipe that its embedded beat still holds open). Docker kills it after the grace period and every maintenance job is safe to repeat, so it costs a slow stop.
- Found: Celery prefers the `CELERY_BROKER_URL` environment variable to the address passed to `Celery(broker=...)`. Both are the same in every deployment here.

## 2026-12-27 - PR #102 merged; Timeline on the task page

- PR #102 (end-to-end tests) merged with every check green, including the first run of the `e2e` job on GitHub.
- Branch `phase-3/task-timeline`: a finished product task's page shows its stages, attempts, model calls, tools and sandbox runs with durations and costs, read from Tempo by the API (`TEMPO_URL`, off by default).
- Looked at in headless Chromium at desktop and phone width and in dark mode, with a synthetic trace sent through the local collector into Tempo. With Tempo stopped the page still loaded and the section said it could not be loaded; it recovered when Tempo came back.
- Not shown: the timeline of a real task, or a click through the folded groups in a real browser.

## 2026-12-27 - Benchmark set v2: parameters fixed before selecting

- `repolace-eval select --instances-dir eval/instances-v2 --seed 0 --count 45 --max-per-repo 15`, the same dataset, filters and seed as v1 (which used count 25 and 6 per repository). Only the two caps change. Fixed here before the command was run; no agent has seen any new instance.
- v2 is its own set. The v1 headline (18 instances) does not change, and no figure may mix the two.
- No sweep is planned on it: gold validation makes no model call, and an agent run needs the user's approval.

## 2026-12-27 - Benchmark set v2 selected; run history; sweep-e1 examined

- `eval/instances-v2/`: 36 instances selected and 37 rejected with the parameters above. All 18 v1 instances are in it with identical files, plus 18 new ones: 9 pytest and 9 sphinx. So it is larger, not broader: 30 of the 36 come from those two repositories.
- **Not validated.** The two gold runs need private bench repositories for the 18 new instances, which needs the user's approval and token. Until then no instance of v2 may be used in a run.
- `repolace-eval history` writes `BENCHMARK/HISTORY.md`, one line per exported run. `sweep-pr-1` is not in it, because it was never exported to `BENCHMARK/data/`.
- `sweep-e1` (early-edit nudge) examined, closing the open item: 31/54. McNemar on run index 0 is 2 to 0 for the substituted baseline (p = 0.5); over all runs no instance did better and four did worse (sign test p = 0.125, exploratory); the median first edit was call 11 against 11.5. Source: `BENCHMARK/site/data/report.json`, `comparisons`. It stays unmerged.
- Mistake: PR #103 was pushed after running only the API tests, and a repository-wide scan in `shared/tests` failed in CI. Fixed on its branch.

## 2026-12-27 - AWS account verified; observability stack written, not deployed

- PRs #103 (task-page Timeline) and #104 (benchmark set v2, run history) merged with every check passing.
- The CLI profile `repolace` signs in to the app host's account as a non-root user. A read-only inventory found both existing stacks healthy, 4 of 8 vCPUs in use, no inbound rule on either host, and **no budget and no CloudWatch alarm**. Listing secret names timed out twice, so which secrets exist is unverified.
- `RepolaceObsStack`, `bootstrap-obs.sh`, `deploy-obs.sh` and the trace proxy are written. The template synthesizes with the real network ids. `deploy-obs.sh` ran on a laptop's rootless daemon with the AWS and GitHub fetches stubbed: a first boot in 46 s and an upgrade in 38 s, each sending a trace and reading it back. That run found that the script checked Grafana before it had started; fixed. `bootstrap-obs.sh` has only had a syntax check.
- CI now runs the AWS stack tests, which no pull request ran before.

## 2026-12-27 - Observability host deployed

- `RepolaceObsStack` created with the user's approval from commit `4948cf4` (PR #105), in 181 s. The first boot finished in 76 s with nothing to fix. `deploy-obs.sh` sent a trace and read it back, and requests without the right token were refused.
- The app does not send anything to it yet: its two env secrets need the endpoint and tokens, and then an app deploy. No real task's trace has been seen.
- A machine whose IPv6 is broken needs `--cli-connect-timeout 2` on Secrets Manager calls. The CLI tries every IPv6 address for 60 s each, and by then the request's signature has expired (`InvalidSignatureException`).

## 2026-12-27 - The live app sends telemetry

- The app's two env secrets were given the endpoint and tokens (by a script the user ran), and `deploy-app` for `4948cf4` was approved by the user and confirmed: migration 0022 applied, `/healthz` reports the sha and `app`, all containers healthy.
- Checked on the observability host: log lines from `repolace-api` and `repolace-worker`, and the four queue gauges. The API reads the trace store with its token (200) and is refused without it (401).
- An older deploy waiting for approval (`fe86d72`) held the queue, so newer runs never asked for one. It was cancelled. When several merges pile up, look for the oldest waiting run.
- **Not seen yet:** a real task's trace or its Timeline, which need a paid task.

## 2026-12-27 - Overview dashboard

- `repolace-overview.json`: when the worker last reported, the queue, tasks, spend, recent tasks and the latest log lines on one page. It is Grafana's home page. Looked at on a laptop with synthetic tasks.

# repolace

repolace is an autonomous agent that takes a GitHub issue, finds the relevant code, writes a patch, runs the repository's own test suite in a locked-down sandbox, and opens a pull request if the checks hold. You register a repository through a GitHub App, pick one open issue and a target branch, and a worker does the rest.

[Documentation](https://repolace.rounakkumarsingh.com/documentation/) | [Benchmark report](https://repolace.rounakkumarsingh.com/benchmark/) | [Retrieval report](https://repolace.rounakkumarsingh.com/retrieval-benchmark/) | [Source](https://github.com/repolace/repolace) | MIT licence

Agents that patch issues are common. What this project is for is the part most of them skip: a measured success rate with cost and latency on real issues, model-written code that runs only inside a rootless container with no network, and hard bounds on every loop (3 scored attempts, 40 steps per attempt, $2 per task by default, one hour of agent time). The numbers below come from a recorded benchmark run, with its caveats stated next to them.

## Status

| Area | State |
|---|---|
| Task pipeline (clone, index, retrieve, baseline, agent, score, gate, push, PR) | Built. Runs from a Celery worker or from the `repolace-run-task` CLI |
| Agent (LangGraph, nine tools, feedback filter, conflict resolver) | Built and benchmarked. The role-split variant (planner, editor, reviewer) is unmerged: two complete 54-row runs (30/54 and, with mixed models, 23/54) showed no detectable difference from the single agent |
| Benchmark harness (`repolace-eval`) | Built and used for one headline sweep and a retrieval grid |
| Verify sandbox (rootless Docker) | Built. The 32 Docker containment tests have passed on a rootless daemon |
| Celery worker | Ran five tasks end to end, each opening a pull request: three on a private smoke-test repository and two on the public demo repository. The deployment checklist in [operations](docs/operations.md#deployment-checks) was run once, on one machine |
| Pull-request opening in the benchmark | Measured once: a single-run sweep of the 18 issues passed 11 and opened 11 pull requests on private benchmark repositories, one per pass. The headline sweep used `--no-pr` |
| Task UI and JSON API | Built (server-rendered pages under `/ui`). **Sign-in required everywhere**: GitHub sign-in on every repo and task route (JSON and `/ui`); a user sees only the repositories GitHub says they can access, and needs push access to start a task. The API will not start without sign-in unless `DEV_NO_AUTH` is set on a loopback-only install. Run a local install on localhost or a private tunnel. A public deployment on its own hostname (the app host) has been live at [app-repolace.rounakkumarsingh.com](https://app-repolace.rounakkumarsingh.com) since 2026-12-11, after a [security review](https://github.com/repolace/repolace/pull/79); one task has run end to end there. **Not yet tested there:** a genuine GitHub webhook delivery, a reboot, a backup restore |
| Public site (landing, pricing preview, benchmark reports, waitlist) | Built as a separate process that mounts none of the API routes |
| Public site on AWS | Deployed: the CDK stack, a push-to-deploy workflow with a reviewer approval, and a commit-sha check on `/healthz`. A nightly backup was restored into a scratch database once (2026-11-14; the table was empty, so it shows the schema restores, not rows). The host was rebooted once (2026-11-14) and the site came back by itself in under a minute. **Not yet tested:** a restore with rows in the table, a rollback under a real failure |
| Observability | Structured JSON logs with a task id on every line. OpenTelemetry traces (one per task), queue metrics and log export, off by default. A local Grafana stack with dashboards and alerts (`--profile observability`); not deployed |
| Languages | Python repositories with pytest only. Indexing and the sandbox assume it |
| Accounts and billing | GitHub sign-in, Stripe Checkout, customer portal and webhook, a monthly task allowance (free 2, paid 60) and `/ui/account`. **Test mode only**: run against a Stripe sandbox with a restricted key and a real GitHub sign-in (Checkout, the customer portal, a subscription change and a cancellation, each reaching the database by webhook; one delivery-order defect found there and fixed, see the billing setup), not public (the webhook must move off the laptop first), and `/pricing` still says billing is not open. See [docs/BILLING_SETUP.md](docs/BILLING_SETUP.md) |

## Architecture

![System overview: the API and UI enqueue a task, a worker runs the pipeline, the agent calls models through the gateway, and the sandbox runs the test suite](docs/img/system-overview.svg)

The API only inserts a `queued` row and publishes the task id to RabbitMQ. A Celery worker claims the row and runs the pipeline, so the retrieval stack and torch stay out of the API image. Model calls go through one gateway that prices, budgets and records every call. Test code runs only in the sandbox. Details: [docs/architecture.md](docs/architecture.md).

## How a task runs

1. **Register.** You install the GitHub App on a repository. GitHub's `installation` webhook registers it; there is no manual register route.
2. **Enqueue.** You pick an open issue and a target branch in `/ui/repos`, or `POST /repos/{id}/tasks`. A `queued` row is written and its id is published.
3. **Prepare.** The worker claims the row, makes a fresh full clone, re-indexes only the files that changed since the last index, retrieves code for the issue, and runs the test suite in the sandbox at the base commit. If that baseline run gives no usable result, the task ends there and the agent never runs.
4. **Edit.** The agent searches, reads, edits and probes with nine tools, then submits. Each attempt is scored in the sandbox against the baseline. A visible regression sends it back for another attempt, at most three.
5. **Gate.** The pipeline checks the score, the size of the change (at most 10 files and 500 lines by default) and whether the agent submitted. If the target branch moved while the task ran, a separate conflict-resolution agent merges it and the result is re-scored.
6. **Open the PR.** The change is squashed to one commit, pushed to a branch, and a pull request is opened that says `Refs #N`. The row records the outcome, the stop reason, the cost and every stage's timing.

## Results

First measurement, single agent, Gemini 3.1 Pro on Vertex AI, 18 instances from SWE-bench Verified, 3 runs each (54 planned rows), `--no-pr`:

| Definition | Passed | Rate | 95% interval over instances |
|---|---|---|---|
| sweep-4, official: 12 rows lost to provider rate limits counted as non-passes | 29 / 54 | **53.7%** | 35 to 72% |

Read it with these caveats:

- The interval is 35 to 40 points wide. One instance moves the rate by 5.6 points.
- The instances are public SWE-bench Verified issues that the model has probably seen. This is not the published Verified score and does not predict performance on unseen issues. Six of the 18 are pytest, and every pytest run passed.
- Twelve of the 54 rows were lost to HTTP 429 errors. Re-running them in sweep-4b passed 6; substituting each lost row by its re-run is a hand-stated calculation (35 of 54, 64.8%), not an output of the report tool, and it is not the headline.
- Across the 54 final rows (re-runs included), the mean task cost $0.75, about $1.16 per pass ($40.54 over the 35 passes of the final rows, not the 29 of the headline), with a median of 1,106 s per task. 52% of tasks ended on the step cap.
- Pull-request opening was not part of this measurement. A later single-run sweep with it switched on (`sweep-pr-1`) passed 11 of 18 and opened 11 pull requests; it is reported separately in [the benchmark page](docs/benchmark.md) and is not pooled with the headline.

Method, statistics and reproduction: [docs/benchmark.md](docs/benchmark.md) and [BENCHMARK/REPORT.md](BENCHMARK/REPORT.md).

## See it work

The task above ran for real on a small public repository. In the first run the agent opened [this pull request](https://github.com/repolace/demo-config-parser/pull/2) for [this issue](https://github.com/repolace/demo-config-parser/issues/1): the repository's tests went from 7 passed and 1 failed to 8 passed, for about $0.29 of model spend and about four minutes. A [read-only replay](https://repolace.rounakkumarsingh.com/demo/) shows that run's stages, tests, model calls and diff, plus a short video made of screenshots of the real app for that run. The issue was also run a second time, for a screen recording the page showed at first; that run cost more ($0.83 over 25 model calls) and its pull request was closed afterwards.

It is two runs on a toy project, not a success rate, and it is shown with the problems found in it (a wrong line in the pull request text, a small regression in the fix, and a task that had to be started by hand). The measured rate is in the [benchmark](https://repolace.rounakkumarsingh.com/benchmark/).

## Quick start

You need Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker, git 2.38+, and a GitHub App. Running tasks also needs rootless Docker; the full list is in [docs/getting-started.md](docs/getting-started.md).

```bash
uv sync --all-packages
cp .env.example .env        # then fill in the GitHub App values
export DOCKER_HOST=unix:///run/user/$(id -u)/docker.sock && docker compose -f infra/docker-compose.yml up -d postgres redis rabbitmq
(cd api && uv run alembic upgrade head)
uv run --project api uvicorn repolace_api.main:app --port 8000
```

Then open `http://localhost:8000/ui/repos`. The guide covers creating the GitHub App, starting a worker and running your first task.

## Repository map

The repository is a uv workspace of nine packages.

| Path | What it holds |
|---|---|
| `api/` | FastAPI app: JSON routes, the server-rendered `/ui`, the GitHub webhook, Alembic migrations, and the separate public `site` app |
| `worker/` | Celery app: the `repolace.run_task` task, plus the sweeper and reaper jobs |
| `agents/` | LangGraph graph, prompts, feedback filter, the nine tools, the conflict resolver |
| `gateway/` | LiteLLM wrapper: stage routing from `models.toml`, pricing, per-task budget, `llm_calls` recorder |
| `rag/` | tree-sitter chunking, local embeddings, pgvector indexing, hybrid retrieval |
| `shared/` | DB models, git workspace, GitHub client, benchmark instance format, path guards |
| `pipeline/` | `run_task` and the stages around the agent; the `repolace-run-task` CLI |
| `verify/` | Docker sandbox backend, scoring, report plugin, hidden-test overlay |
| `eval/` | The `repolace-eval` benchmark harness and instance files |
| `infra/` | Docker Compose, env templates, the AWS CDK app for the public site |
| `BENCHMARK/` | The recorded run: data, analysis script, report |

## Documentation

Start at [docs/README.md](docs/README.md). The main pages:

- [Developer setup](docs/getting-started.md): install, configure, run a task, run the tests
- [Architecture](docs/architecture.md): packages, task flow, retrieval, agent, gateway, sandbox
- [Benchmark](docs/benchmark.md): what is measured, how to reproduce it, the numbers
- [Security](docs/security.md): the sandbox, the oracle rule, what is not protected
- [Operations](docs/operations.md): compose services, worker notes, public site deployment
- [Reference](docs/reference/commands.md): routes, environment variables, tables, migrations, commands

## Security highlights

- Test code runs in a rootless Docker container with `--network=none`, a read-only root, all capabilities dropped, `no-new-privileges`, and memory, CPU and process caps.
- The sandbox receives a byte-exact export of the tracked tree with no `.git`, so it cannot plant hooks or rewrite remotes that the host later acts on. Only pass/fail data comes back out.
- Hidden benchmark tests never reach the agent; a feedback filter is the only place a scored result becomes text a model reads.
- Provider keys are handed to the gateway per call and never exported into the process environment, so git and Docker children cannot inherit them.
- The private API and task UI require GitHub sign-in, with access per repository from GitHub's permissions, and task error text is shown without host paths, with per-user limits on starting tasks (20 an hour) and GitHub reads (300 an hour). The public site is a separate process that mounts none of those routes, and its hostname never serves them. The app host serves the API and `/ui` on a separate public hostname, after a [security review](https://github.com/repolace/repolace/pull/79). Keep a local install on localhost or a private tunnel.

## Contributing and license

Issues and small pull requests are welcome; read [CONTRIBUTING.md](CONTRIBUTING.md) first. Report vulnerabilities as described in [SECURITY.md](SECURITY.md). repolace is released under the MIT license; see [LICENSE](LICENSE).


## Star History

<a href="https://www.star-history.com/?repos=repolace%2Frepolace&type=date&legend=top-left">
 <picture>
   <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/chart?repos=repolace/repolace&type=date&theme=dark&legend=top-left" />
   <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/chart?repos=repolace/repolace&type=date&legend=top-left" />
   <img alt="Star History Chart" src="https://api.star-history.com/chart?repos=repolace/repolace&type=date&legend=top-left" />
 </picture>
</a>

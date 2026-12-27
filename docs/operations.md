# Operations

This page is for running repolace's services: what each compose service is, which env file it reads, how the worker behaves, and how the public site is deployed. For first-time setup, start with [getting-started.md](getting-started.md).

## What has been exercised

Be clear about this before relying on any of it.

- The Celery worker has run five real tasks end to end, each opening a pull request: three on a private smoke-test repository and the two runs of the [demo](demo.md) on the public demo repository. One more task has run end to end on [the app host](#the-app-host-public-api-and-ui) (2026-12-11), opening a pull request on the demo repository. That is the extent of real worker use.
- Every benchmark sweep used the `repolace-run-task` CLI path, not the worker. All but one passed `--no-pr`; the one that did not (`sweep-pr-1`) opened 11 pull requests for its 11 passes.
- The [deployment checks](#deployment-checks) below were run once, on one machine, on 2026-11-14.
- The public site runs on the AWS deployment (CDK stack, deploy script, workflow). A push to `main` was built, deployed and verified by commit sha on `/healthz`. A nightly backup was restored into a scratch database on 2026-11-14 and the instance was rebooted once the same day (both below). Not yet tested: a restore with rows in the table, a rollback under a real failure.
- Observability is structured JSON logs with a task id on every line, plus one OpenTelemetry trace per task when `TELEMETRY_OTLP_ENDPOINT` is set (off by default). The same setting exports queue gauges and a reduced copy of each log line (no free text). Grafana runs locally from a compose profile ([below](#traces-metrics-and-logs)); on AWS it runs on a host of its own. No real task has been traced yet, only synthetic ones.

## Compose services

All services are in `infra/docker-compose.yml`. Run compose from the repository root with `-f infra/docker-compose.yml`, with `DOCKER_HOST` exported to the rootless daemon. Every published port binds to `127.0.0.1`.

| Service | Image or build | Port | Env file | Role |
|---|---|---|---|---|
| `postgres` | `pgvector/pgvector:pg16` | 5432 | none (`POSTGRES_*` from `.env`) | Task state, code chunks and vectors, call records |
| `redis` | `redis:7` | 6379 | none (`REDIS_PASSWORD`) | Sweeper dedupe keys |
| `rabbitmq` | `rabbitmq:3-management` | 5672, 15672 | none (`RABBITMQ_*`) | Task queue. `infra/rabbitmq.conf` raises `consumer_timeout` |
| `api` | `api/Dockerfile` | 8000 | `infra/api.env` | JSON API, task UI, GitHub webhook. No provider keys. Local: localhost or a private tunnel. On the app host: its own public hostname (see [The app host](#the-app-host-public-api-and-ui)) |
| `site` | `api/Dockerfile`, command overridden | 8100 | `infra/site.env` | The public site. The only service the site's tunnel may point at |
| `worker` | `worker/Dockerfile` | none | `infra/worker.env` | Runs tasks on the default queue. Has the provider keys |
| `worker-maintenance` | `worker/Dockerfile` | none | none | Beat: the sweeper and the reaper, on their own queue. No provider keys |

Typical commands:

```bash
docker compose -f infra/docker-compose.yml up -d postgres redis rabbitmq
docker compose -f infra/docker-compose.yml up -d --build api worker worker-maintenance
docker compose -f infra/docker-compose.yml logs -f worker
docker compose -f infra/docker-compose.yml ps
```

`api`, `site` and `worker` define health checks (`/healthz` for the web services, `celery inspect ping` for the workers).

Compose's own `environment:` sets the three service URLs (database, Redis, broker) for the containers and wins over any env file. Fill those values in an env file only to run a process outside compose.

## Env file per service

Copy each `*.env.example` to the same name without `.example`. They are gitignored; the templates hold names only.

| File | Service | Notes |
|---|---|---|
| `.env` | Processes on the host; compose interpolation | Also where `DOCKER_SOCKET` and `WORKSPACE_PARENT_DIR` go for compose |
| `infra/api.env` | `api` | GitHub App values, `API_BASE_URL`, `UI_ALLOWED_HOSTS`, `DAILY_SPEND_CAP_USD` (default 10) |
| `infra/worker.env` | `worker` | GitHub App id and key, provider keys, optional tuning |
| `infra/site.env` | `site` | `SITE_ALLOWED_HOSTS`, `SITE_DATABASE_URL`, optional Turnstile keys |

Every variable is in [reference/env.md](reference/env.md). The security reasons for the split are in [security.md](security.md).

## The worker

### Build and start

The worker image is built from `worker/Dockerfile`: git 2.38 or newer, `prlimit`, and the Docker CLI. It runs as container root on purpose. On the rootless daemon, container uid 0 is the unprivileged host user that owns the Docker socket and the workspace directory; any other uid would map to a subuid that can reach neither.

```bash
docker compose -f infra/docker-compose.yml up -d --build worker worker-maintenance
```

What a first real run taught:

- **Rebuild after code changes.** A stale image registers no tasks. Always pass `--build` after pulling.
- **Keep `WORKER_CONCURRENCY` low on a laptop.** Each prefork child loads the embedding model (and torch) before it reports up. The default is 3, which is about 10 GB of RAM. Set `WORKER_CONCURRENCY=1` in `infra/worker.env` to start.
- **The first start is slow.** A child has up to 300 s to initialize (`worker_proc_alive_timeout`), and the health check allows 120 s before counting failures.
- **Run exactly one `worker-maintenance`.** Beat runs inside it. A second replica would publish every tick twice.

### Mounts

- The rootless Docker socket. `DOCKER_SOCKET` defaults to `/run/user/1000/docker.sock`; set it for another uid. Inside the container it is at `/run/repolace/docker.sock` and `DOCKER_HOST` points there. Never mount the rootful socket.
- `WORKSPACE_PARENT_DIR` (default `/var/tmp/repolace-workspaces`), mounted at **the same path** inside and outside the container. The sandbox bind-mounts paths under it, and the daemon resolves them on the host, so a different container path would give every Verify run an empty `/repo`. Put it on a size- and inode-limited filesystem: a suite can write as much as it likes into its export, and files left behind by the sandbox's subuid may not be deletable by the host.

### Bounds

| Setting | Default | Effect |
|---|---|---|
| `WORKER_CONCURRENCY` | 3 | Prefork children, so concurrent tasks |
| `WORKER_TASK_BOUND_SECONDS` | 11,700 | The task ends with `WorkerTimeout`; Celery's hard limit is this plus 600 s |
| `MAX_CHANGED_FILES`, `MAX_CHANGED_LINES` | 10, 500 | Largest change a task may open a PR for |
| Child recycling | 4,000,000 KiB or 50 tasks | A leak in torch or the model client cannot grow without bound |

If you raise `WORKER_TASK_BOUND_SECONDS`, raise `consumer_timeout` in `infra/rabbitmq.conf` too. It is 14,100,000 ms, the hard limit plus a 30-minute margin, and the broker closes the channel of a task that outlives it.

### Recovery

| Situation | Behavior |
|---|---|
| The API could not reach the broker | The row stays `queued`. The sweeper in `worker-maintenance` republishes `queued` product rows older than 5 minutes, at most once per 15 minutes per row and 50 rows per tick. It runs every 60 s |
| A worker process dies mid-task | The pipeline writes a heartbeat every 30 s. The reaper fails a `running` product row (no `eval_run_id`) whose heartbeat is older than 5 minutes with `runner: abandoned` and removes the task's containers. It leaves benchmark rows to the eval runner |
| A task outlives its bound | The row reads `interrupted: WorkerTimeout`, or `worker: timeout` if the worker had to settle it itself |
| A message is delivered twice | The conditional claim drops the second delivery |
| A benchmark row is published by hand | The worker refuses it untouched; the eval runner owns those rows |

**A row is never re-run.** A retry could re-enter a row that is half done. To try an issue again, enqueue a new task.

## Traces, metrics and logs

`infra/observability/` holds an OpenTelemetry Collector, Tempo, Prometheus, Loki and Grafana, all on localhost and off by default:

```bash
docker compose -f infra/docker-compose.yml --profile observability up -d
```

To send to it, set these in `infra/api.env` and `infra/worker.env`, and export both in the shell that runs compose, because `worker-maintenance` has no env file and takes them from there. A process on the host uses `http://localhost:4318`.

```bash
TELEMETRY_OTLP_ENDPOINT=http://otel-collector:4318
TELEMETRY_OTLP_TOKEN=local
```

Open <http://localhost:3000> (`admin`, and `GRAFANA_ADMIN_PASSWORD` or `admin`). The home page is an overview: whether the worker is reporting, the queue, tasks, spend and the latest log lines. The `repolace` folder has three more dashboards: tasks, cost and model, queue and worker. A row in "Recent tasks" opens that task's trace, and a trace links to its logs. Error text is withheld from the exported logs; read it on the host by task id.

To show each finished task's Timeline on its page, also set `TEMPO_URL=http://tempo:3200` in `infra/api.env`. The API reads the trace; the browser never reaches Tempo. If Tempo is down or the trace has expired, the section says so and the rest of the page works.

| Alert | Fires when |
|---|---|
| A worker died mid-task | a running task has been stale for 3 min |
| Tasks are waiting too long | the oldest queued task is over 15 min old, for 5 min |
| Tasks are failing | at least 2 tasks, and half of all tasks, failed in 6 h |
| Model spend is near the daily cap | over $8 in 24 h |
| The maintenance worker is not reporting | no queue measurement for 10 min |

Alerts show in Grafana only. Nobody is notified until a contact point is added there. Everything is kept for 14 days.

Counts and costs are stored as deltas, so query them with `sum_over_time`, not `rate` or `increase`. A dashboard edited in Grafana is not saved to the repository: export its JSON over the file in `infra/observability/grafana/dashboards/`.

On AWS the same files run on a host of their own, `RepolaceObsStack`, which only the app host can reach. It has run since 2026-12-27 and the live app sends to it: see [infra/aws/README.md](../infra/aws/README.md#the-observability-host).

## Public site deployment

The public site is a separate process (`repolace_api.site.main:app`, port 8100) that mounts none of the API routes. Its operator procedure is [infra/aws/README.md](../infra/aws/README.md). In outline:

- **One small VM.** A CDK stack creates one arm64 instance, a container registry, an encrypted backup bucket, and the roles the pipeline uses. Postgres and Docker volumes live on a separate retained, snapshotted data volume. The security group has no inbound rule, access is through AWS Systems Manager only, and the instance requires IMDSv2.
- **Three compose services on the VM** (`infra/aws/compose.site.yml`): `site`, its own `site-db` Postgres, and a Cloudflare Tunnel connector. Nothing is published on a host port. The tunnel is outbound only.
- **Deploys through GitHub Actions** (`.github/workflows/deploy-site.yml`). Every job is gated by the repository variable `SITE_DEPLOY_ENABLED`, so merging the workflow does nothing until you set it. A push to `main` that touches the site builds an arm64 image and pushes it, tagged with the full commit sha. The deploy job runs in a `production` environment, which you configure in GitHub to restrict deployments to `main` (and, if you want, to require a reviewer; that setting lives in GitHub, not in this repository), and runs `deploy.sh <sha>` on the VM through Systems Manager.
- **The version is proven, not assumed.** The image bakes in its commit sha, and `/healthz` returns it along with the service name (`site`, or `app` on the app host). `deploy.sh` requires the new sha and `site` on both localhost and the public URL, retrying for about two minutes. On any failure it rolls back to the previous image tag and exits non-zero.
- **No long-lived cloud keys.** The workflow assumes two narrowly scoped roles through GitHub's OIDC identity.
- **Backups.** A systemd timer streams `pg_dump` to the versioned, encrypted bucket nightly with a 30-day expiry, and uploads only a dump that `pg_restore -l` lists cleanly.
- **Secrets** are created by hand in the cloud secret store and rendered to files on the VM at deploy. The repository references them by name in the infrastructure code and never holds a value.

A single VM is not highly available. Recovery is a reboot, the nightly backup and the CDK stack. Not yet tested: a rollback under a real failure.

**Reboot test (2026-11-14).** The instance had run since 2026-11-04 without a reboot. After `aws ec2 reboot-instances`, the public `/healthz` answered 502 and then 200 with the deployed commit sha 28 s after the first failed request (the outage is a little longer than that, since the watch started just after the reboot was requested). On the host, with nobody logging in: the data volume was mounted from `/etc/fstab`, Docker and the backup timer were active with the next backup scheduled, and the three containers (`site`, `site-db`, `cloudflared`) were up, the first two healthy, under `restart: unless-stopped`. The database answered a query.

**Backup restore test (2026-11-14).** The backup bucket held ten nightly dumps, one per night since 2026-11-05. The newest was fetched on the host through a five-minute presigned URL (the instance role can write to the bucket and cannot read it, which a first attempt with the role confirmed with a 403), restored with `pg_restore` into a scratch database, compared and dropped. The scratch database had the one table, its two indexes and its five columns, the same as the live one. **Both held zero rows**, so this shows that the dump is fetched and restores to the right schema; it does not show rows surviving the round trip. Repeat it once the table has rows.

The tunnel stays locally managed, and the API and UI are never routed through it. The site's hostname never serves them.

## The app host (public API and UI)

The app host puts the API, task UI, task worker and the GitHub webhook on **their own VM**, behind **their own Cloudflare Tunnel** on a **separate public hostname** from the site (`RepolaceAppStack`, `infra/aws/compose.app.yml`, `deploy-app.sh`, `.github/workflows/deploy-app.yml`). The site hostname still never serves the API or UI, and its hostname is never in the app's `UI_ALLOWED_HOSTS`. Sign-in with GitHub is required on every repo and task route.

**Status: live at https://app-repolace.rounakkumarsingh.com since 2026-12-11.** The first successful deploy was that day. Sign-in, `repolace-register-installations` and a first task end to end were exercised there; the task opened a real pull request ([#4 on the demo repository](https://github.com/repolace/demo-config-parser/pull/4)) in about 4.5 minutes. A security review was done before the app was exposed; the hardening from it is [PR #79](https://github.com/repolace/repolace/pull/79). Known limits stay: rate limits are in memory and per process, a session cannot be revoked server-side within its 8 hours, and error text path scrubbing is a regex. The full list is under "Known limits" in [infra/aws/README.md](../infra/aws/README.md).

Still open:

- Not yet confirmed or tested: a genuine GitHub webhook delivery, a reboot of the app host, a backup restore.
- Not yet set up: Cloudflare rate-limit rules, HSTS.
- Not yet built: a per-user disable flag, replay protection for webhook deliveries, and a fix for a duplicate-task race (two simultaneous requests can both pass the "already queued or running" check).

**First deploy checklist.** Do these in order; each is explained in [infra/aws/README.md](../infra/aws/README.md).

1. Create the three secrets by hand: `repolace-app-api-env` (no provider keys; `API_BASE_URL` and `UI_ALLOWED_HOSTS` for the app hostname; `DEV_NO_AUTH` unset or `false`), `repolace-app-worker-env` (the provider keys live only here) and `repolace-app-tunnel-credentials`.
2. Create the GitHub environment `production-app` with required reviewers. GitHub creates a missing environment with no protection.
3. Set the repository variable `APP_DEPLOY_ENABLED`. Until you do, every job in `deploy-app.yml` is skipped.
4. Run `cdk deploy RepolaceAppStack` with the context `public_url` (`https://host`, no path), `app_ami_id` (a pinned Ubuntu 24.04 amd64 AMI) and `app_bootstrap_ref` (a commit sha, not `main`).
5. Run the `deploy-app` workflow for the first time and approve the `production-app` deployment. It proves the build sha and the service name `app` on `/healthz` locally and through the public URL, and rolls back on failure.
6. Run `repolace-register-installations` on the host to fill the fresh database from the App's existing installations (the exact command is in infra/aws/README.md).
7. Set the GitHub App's webhook URL to `<public_url>/github/webhook` and check that a delivery answers 200 (the App's Advanced page lists deliveries and can redeliver).
8. Update the App's setup URL and callback URL, and the OAuth callback URL, to the app hostname.

## Daily spending cap

`DAILY_SPEND_CAP_USD` in the API's env file limits what the whole install can spend on model calls in 24 hours. It is 10 when unset; empty or `0` turns it off. A new task is refused (HTTP 503, shown on the new-task form) when the last 24 hours of product-task spend, plus $2.00 for it and what is left of $2.00 for each queued or running task, would exceed the cap. At 10 that is five tasks waiting at once with nothing yet spent, and a cap below 2 refuses every task. Each refusal logs `spend_cap.refused` with the figures.

It is checked only when a task is enqueued through the API or UI: it does not stop a running task, and it does not see a raised `REPOLACE_TASK_MAX_USD` on the worker. A task stuck in `queued` keeps its $2.00 reserved. Set a budget alert with the model provider as well.

## Deployment checks

Both of these were open until 2026-11-14, when each was run once. One run on one machine shows that the path works there; it is not a soak test.

### The worker deployment checklist

On the host that runs the sandbox, with `DOCKER_HOST` pointing at the rootless daemon:

1. `docker compose -f infra/docker-compose.yml up -d --build` and wait for every service to report healthy.
2. In the task worker, confirm the docker client reaches the daemon (`docker compose -f infra/docker-compose.yml exec worker docker version`) and that it can create and delete a directory under `WORKSPACE_PARENT_DIR`. Both run as container root, which on the rootless daemon is the host user.
3. Confirm the broker took the timeout file: `docker compose -f infra/docker-compose.yml exec rabbitmq rabbitmqctl eval 'application:get_env(rabbit, consumer_timeout).'` must print `{ok,14100000}`.
4. Run one task end to end on a toy repository with Actions disabled: a clone, a Verify run in a sandbox container, a pull request. A further run on the demo repository has to be added to the demo page's disclosure, which says how many runs there were.
5. Enqueue a task so the API holds a broker connection, restart the broker (`docker compose -f infra/docker-compose.yml restart rabbitmq`), then enqueue another. The API log should show `repos.task.publish_reconnecting` and the task should start at once, not five minutes later through the sweeper. An API that has not published since it started has no connection to lose, and the check then proves nothing.
6. Confirm `WORKSPACE_PARENT_DIR` sits on a size- and inode-limited filesystem.

What the run of 2026-11-14 found:

| Step | Result |
|---|---|
| 1 | All seven services healthy. The images had to be built with `docker build --network host` first; see the DNS note below |
| 2 | Client 28.5.2 reached daemon 29.9.2; the directory was created and removed |
| 3 | `{ok,14100000}` |
| 4 | A task on the private smoke-test repository, enqueued through the JSON API: every stage ok, 7 model calls, $0.05, a pull request. The repository has no failing test at the base commit, so the pull request is opened as not verified |
| 5 | With a connection open, the broker was restarted; the next publish logged `repos.task.publish_reconnecting` and the worker claimed the task 3 s after it was queued. That task also ran to a pull request (8 calls, $0.07) |
| 6 | The directory was a plain directory on a btrfs root, which has no inode limit. It is now a 20 GB ext4 image, loop-mounted from `/etc/fstab` with `nofail` |

Two things the run needed that the steps do not mention:

- **Container DNS on a rootless daemon.** Where the host's resolver listens on loopback (systemd-resolved), rootless Docker gives containers `8.8.8.8`. On a network that blocks port 53 to public resolvers, every image build, clone and model call from a container then fails with a name-resolution error. Setting `"dns": ["10.0.2.3"]` (the slirp4netns forwarder) in `~/.config/docker/daemon.json` and restarting the daemon fixes it.
- **`infra/api.env` must exist.** Without the GitHub App settings the `api` service exits at startup and restarts in a loop.

**After a reboot (checked 2026-11-14):** the workspace image was mounted from `/etc/fstab`, the rootless daemon started by itself (its user service is enabled and lingering is on) with the `dns` setting in place, and all seven services came back healthy under `restart: unless-stopped` with nobody starting them. The worker resolved names, reached the daemon and wrote to the workspace, and the broker still reported `{ok,14100000}`. No task was run after the reboot.

**The image build after the DNS change (partly checked):** `docker compose build worker` works without `--network host`. Two attempts before it failed for other reasons: a timed-out download of one large wheel from PyPI, then a layer-extraction error when `worker` and `worker-maintenance` were built in one command. Both services use one image, so build one of them. That the joint build is what caused the second failure is a guess, not a finding.

Not checked: a `compose up --build` of every service from a clean cache.

**A benchmark run that wants the same quota'd filesystem takes a subdirectory.** On start the task worker deletes every `repolace-task-*` directory directly under its `WORKSPACE_PARENT_DIR` that is older than its hard time limit, with no check of who made it. It does not descend, so give the host runner `WORKSPACE_PARENT_DIR=/var/tmp/repolace-workspaces/bench` (create it first), never the directory itself.

**Stop `worker-maintenance` during a benchmark run if the worker image was built before 2026-11-14.** Until then the reaper had no `eval_run_id` filter and could fail a stalled benchmark row and remove its containers.

### Pull-request opening in the benchmark

The headline sweep and every earlier sweep passed `--no-pr`. One sweep has since run without it:

| | |
|---|---|
| Run | `sweep-pr-1`, 2026-11-14, 18 instances, one run each, Gemini 3.1 Pro, one task at a time |
| Passed | 11 of 18 (61%), 95% interval over instances 39 to 83%, no harness errors |
| Pull requests | 11, one for each pass and none for a non-pass, each on its private `repolace/bench-<instance>` repository |
| Cost and time | $11.49 in total, $0.64 mean per task, $1.04 per pass, median 896 s per task |

A benchmark task opens a pull request only when it scores passed, so the count of pull requests should equal the pass count, and it did. This is one run per instance: it is not the headline, it is not pooled with it, and its pass rate differs from the headline's by far less than either interval is wide.

To repeat it: the sweep command from [PHASE1_TESTING.md](PHASE1_TESTING.md) without `--no-pr` and with a spend cap, `repolace-eval run --eval-run-id <id> --agent llm --model <model> -k 1 --max-total-usd <cap>`, then `repolace-eval report`. Check first that Actions are disabled on every bench repository: a pushed agent branch can carry an edited build file.

## Related

- [Developer setup](getting-started.md)
- [Security](security.md)
- [Architecture: failure and recovery](architecture.md#failure-and-recovery)
- [Environment variables](reference/env.md)

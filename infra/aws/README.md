# Public site on AWS

One small VM runs the public site (`site`), its Postgres (`site-db`) and the Cloudflare Tunnel connector
(`cloudflared`) under Docker Compose. Nothing listens on a public port: the security group has no inbound
rule, admin and deploys go through SSM (no SSH, no key pair), and the tunnel is outbound only.

```
push to main -> test (GitHub) -> build arm64 image -> ECR (build role)
                                  -> deploy job (production environment, deploy role)
                                     -> SSM RunCommand -> /opt/repolace/deploy.sh <sha> on the VM
                                        pull, render secrets, up -d, prove the sha on localhost and the
                                        public URL, roll back to the previous tag on any failure
```

## What is here

| File | Purpose |
| --- | --- |
| `stacks/site_stack.py`, `app.py`, `cdk.json` | The CDK stack `RepolaceSiteStack` (VM, ECR repo, backup bucket, instance role, two OIDC roles) |
| `compose.site.yml` | `site`, `site-db`, `cloudflared`; nothing published on a host port |
| `deploy.sh` | Run by SSM on the VM; refreshes the other files from the image, then deploys |
| `bootstrap.sh` | First boot only, fetched by the (minimal) user data: mounts the data volume, docker with its data root on it, compose plugin, backup timer |
| `backup.sh`, `backup.service`, `backup.timer` | Nightly `pg_dump` streamed to the backup bucket |
| `cloudflared/config.yml` | Tunnel ingress (`http://site:8100`) for the locally managed tunnel `repolace-site` |
| `site-db/init.sql` | `waitlist_signups` (same DDL as alembic 0017) and the INSERT-only role `repolace_site` |
| `../../.github/workflows/deploy-site.yml` | The pipeline, behind `SITE_DEPLOY_ENABLED` |

Stack parameters (context, `-c key=value` or `cdk.json`):
- `ami_id` (**required**): an Amazon Linux 2023 AMI id of the chosen architecture, pinned on purpose. The stack never reads the
  live SSM parameter, so a new AMI release can never replace the instance. Find one (read-only):
  `aws ssm get-parameter --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64 --query Parameter.Value --output text`
  (`x86_64` for the other architecture), then change it only deliberately.
- `architecture` (`arm64` default, or `x86_64`, which selects `t3a.small`; the AMI must match). The workflow's runner and `platforms`
  must change with it (`ubuntu-24.04` and `linux/amd64`). `instance_type`, `github_repo` (default `repolace/repolace`).
- `create_oidc_provider` (`true` default; `false` if the account already has the GitHub OIDC provider, of which it can have only one).
- `bootstrap_ref` (default `main`): the git ref the first boot fetches `bootstrap.sh` and the deploy files from. Pin a commit sha for a rebuild.
- `existing_data_volume_id`: reuse a data volume instead of creating one (see "Losing the instance").

Data safety: Postgres and every docker volume live on a **separate 20 GB encrypted gp3 data volume** (`/var/lib/docker-volumes`, retained
if the stack is deleted, never deleted with the instance, daily snapshots kept 7). The stack has termination protection on, and the
instance's user data is only a small bootstrap, so editing `deploy.sh` or `compose.site.yml` never changes the instance.

- `github_sub_prefix` (default `repo:<github_repo>`): the OIDC subject prefix the two roles trust. `repolace/repolace` uses GitHub's immutable subjects, so `cdk.json` sets `repo:repolace@319966794/repolace@1343131202`
  (see `gh api repos/repolace/repolace/actions/oidc/customization/sub`). A role that trusts the wrong prefix fails with "Not authorized to perform sts:AssumeRoleWithWebIdentity".

The stack is environment-agnostic, so `cdk synth` needs no credentials:

```
cd infra/aws
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt pytest
npx aws-cdk synth -c ami_id=ami-...        # --strict reports one intended warning: the pinned (hardcoded) AMI id
python -m pytest --noconftest -c /dev/null --rootdir=. tests      # the stack's tests
```

## First-time setup (you run these)

1. **Sign in.** `aws login` (profile for the account). Check `aws sts get-caller-identity`. The account had an
   "account being verified" block for Bedrock; EC2 may hit the same, so expect the first launch to be the test.
2. **Bootstrap and deploy the stack** (creates cloud resources, about 15 to 18 USD a month: needs your approval):
   `npx aws-cdk bootstrap` once per account and region, then `npx aws-cdk diff -c ami_id=...` and `npx aws-cdk deploy -c ami_id=...`
   (put `ami_id` in `cdk.json` context once chosen).
   Note the outputs: `InstanceId`, `DataVolumeId`, `EcrRepositoryUri`, `BackupBucketName`, `BuildRoleArn`, `DeployRoleArn`.
   If the account already has a GitHub OIDC provider, use `-c create_oidc_provider=false`.
3. **Create the two secrets by hand in the Secrets Manager console** (plaintext, same region). The names are
   fixed because the instance role is scoped to exactly these two:
   - `repolace-site-env`: the full content of `infra/site.env` for production. `SITE_ALLOWED_HOSTS=repolace.rounakkumarsingh.com`,
     `SITE_TRUST_CF_IP=true`, the Turnstile keys, and
     `SITE_DATABASE_URL=postgresql+asyncpg://repolace_site:<password>@site-db:5432/repolace`. Pick the password
     yourself (URL-encode special characters); `deploy.sh` sets the database role's password from this URL on every deploy.
   - `repolace-tunnel-credentials`: the content of the tunnel's credentials JSON, `~/.cloudflared/5babc1c9-6e2b-489f-9e65-890ac7ec3cbd.json`.
     Open the file in your editor and paste it; do not print it into a terminal log or chat.
   The tunnel stays locally managed: do not migrate it to remote management or fetch a tunnel token.
4. **GitHub.** In `repolace/repolace` (needs org admin): create the environment `production` (**its deployment branches must be restricted to `main`**: environment protection, not AWS, decides who can run a job
   as `production`; the deploy role additionally trusts only `deploy-site.yml@refs/heads/main` through the `job_workflow_ref` claim); set repository variables `AWS_REGION`, `AWS_BUILD_ROLE_ARN`, `AWS_DEPLOY_ROLE_ARN`,
   `SITE_INSTANCE_ID`, `ECR_REPOSITORY_URI` from the stack outputs. Leave `SITE_DEPLOY_ENABLED` unset for now.
5. **Check the host.** Once the instance shows as a managed node: `aws ssm start-session --target <InstanceId>`, then
   `docker --version`, `docker compose version`, `ls /opt/repolace`. (If bootstrap failed: `/var/log/cloud-init-output.log`.)
6. **Pins.** `bootstrap.sh` pins Docker Compose `v2.35.1`; `compose.site.yml` pins `cloudflare/cloudflared:2026.10.7`
   (override with `CLOUDFLARED_IMAGE`). The workflow's actions are pinned to commit shas (with a `# vN` comment); update them deliberately.

## Cutover

The laptop connector must not be running (never two connectors for one tunnel: stop `cloudflared` on the laptop and keep it stopped).

1. Enable the pipeline and run the first deploy: set `SITE_DEPLOY_ENABLED=true`, then run the workflow from the
   Actions tab (`workflow_dispatch`) on `main`. It fails visibly if the version cannot be proven on the public URL.
2. **Restore the signups from the laptop** (waitlist rows are personal data: stream them, never save or print them).
   `ssm start-session` cannot take stdin, so the bucket is the pipe and the object is deleted right after. The instance role can only
   write to the bucket, so the host reads the object through a short-lived presigned URL that you create with your own credentials:
   ```
   docker exec <laptop-postgres-container> pg_dump -U <user> -d repolace --data-only --table waitlist_signups --no-owner \
     | aws s3 cp - s3://<BackupBucketName>/backups/restore/waitlist.sql
   aws s3 presign s3://<BackupBucketName>/backups/restore/waitlist.sql --expires-in 300     # copy the URL
   aws ssm start-session --target <InstanceId>
   # on the host (the first deploy already created the empty table); the URL is a credential, do not log it:
   curl -fsS '<presigned URL>' | docker exec -i repolace-site-db psql -U postgres -d repolace -v ON_ERROR_STOP=1
   aws s3 rm s3://<BackupBucketName>/backups/restore/waitlist.sql      # from your own credentials
   ```
3. Verify: `curl -I https://repolace.rounakkumarsingh.com/`, `curl https://repolace.rounakkumarsingh.com/healthz` (shows `"service": "site"` and the deployed `sha`),
   `/benchmark/` loads, and a test signup lands (then delete that one row).
4. Reboot the instance once and check the site returns without anyone logging in. (Done on 2026-11-14: back in under a minute; see "Reboot test" in `docs/operations.md`.)

## Day to day

- **Re-running a build**: the ECR repository is tag-immutable; the build job skips the push when the sha is already there.
- **Deploy**: merge to `main` (paths filter: site, shared, `api/Dockerfile`, `api/pyproject.toml`, `uv.lock`, `infra/aws/**`, the workflow), or run the workflow by hand.
- **Rollback**: automatic on a failed deploy (`deploy.sh` restores the previous tag and exits non-zero). By hand: run the
  workflow on the older commit, or `aws ssm send-command ... /opt/repolace/deploy.sh <older sha>` (the image must still be among the last 10 in ECR).
- **Look at the host**: `aws ssm start-session --target <InstanceId>`, then `cd /opt/repolace && docker compose -f compose.site.yml ps`.
  Do not paste the contents of `site.env` or `cloudflared/credentials.json` anywhere.
- **Rotate a secret**: edit it in the console, then re-run the workflow (deploy renders the files again).
- **Backups**: `backups/site-db-<timestamp>.dump` (pg_dump custom format, 30-day expiry, versioned). `backup.sh` dumps to a temp file, checks it
  with `pg_restore -l`, and uploads only a dump that lists cleanly.
- **Restore from a backup dump**: generate a presigned URL for the object with your credentials (as in the cutover), then on the host
  `curl -fsS '<URL>' | docker exec -i repolace-site-db pg_restore -U postgres -d repolace --clean --if-exists --no-owner`,
  then re-run the workflow: `deploy.sh` re-applies the table, the grants and the role password. To test a backup, restore into a scratch database
  (`createdb scratch`) and count rows. Done once, on 2026-11-14, with an empty table: see "Backup restore test" in `docs/operations.md`.
  The instance role cannot read the bucket, so the presigned URL is required, not optional.

## Losing the instance

The data volume is the state; the instance is disposable. In order of preference:
1. **Instance gone, volume intact** (terminated, AMI problem, hardware failure): note the volume id (`DataVolumeId` output, or the
   EC2 console). `cdk deploy -c existing_data_volume_id=vol-... -c ami_id=...` after removing the dead instance (a replacement must be in the
   volume's availability zone; the first public subnet is the zone used). The bootstrap finds the existing filesystem, never formats it,
   mounts it, and docker's volumes (Postgres) come back. Run the workflow to start the services.
2. **Volume lost or corrupted**: restore the latest daily snapshot (EC2 console: Snapshots, tag `repolace-snapshot=daily`; create a
   volume from it in the instance's zone), then follow 1 with that volume id.
3. **Snapshot also gone**: deploy a fresh stack (empty database), run the workflow, then restore the newest S3 dump as above (up to a day of signups lost).

The stack has termination protection (turn it off deliberately to delete it); the ECR repository, backup bucket and data volume are
retained when the stack is deleted.

## The app host (`RepolaceAppStack`)

**Live at https://app-repolace.rounakkumarsingh.com since 2026-12-11.** That day the first deploy succeeded, and sign-in, `repolace-register-installations` and one task
end to end (a real pull request, #4 on `repolace/demo-config-parser`, about 4.5 minutes) were exercised. **Not yet confirmed or tested:** a
genuine GitHub webhook delivery, a reboot of the host, a backup restore. **Not yet set up:** Cloudflare rate-limit rules, HSTS.

A second stack, for the real app: the API, the task worker, Postgres, Redis, RabbitMQ and their own Cloudflare Tunnel connector
on **one VM that is not the site's**. The site host holds no model-provider keys and runs no model-written code; this one holds
the provider keys and the GitHub App private key and runs sandboxed test suites, so they must not share a blast radius.
It exists only when `public_url` is given, so everything above (the site's `cdk synth` and `cdk deploy`) is unchanged.

| | Site stack | App stack |
| --- | --- | --- |
| Image | Amazon Linux 2023, arm64 | **Ubuntu 24.04 LTS, x86_64** (Docker's rootless install is documented for Ubuntu; AL2023's docker package ships no rootless setup tool) |
| Size | `t4g.small` | `m6i.large` (2 vCPU, 8 GiB, not burstable) by default |
| Volumes | root + one retained data volume | root 20 GiB, **data 30 GiB** (retained, daily snapshots, Postgres and the broker), **docker 80 GiB** (rootless daemon data root: images and containers, rebuildable), **workspace 30 GiB** (a small ext4 volume: the size and inode limit the sandbox needs). Docker and workspace are deleted with the stack and never snapshotted |
| Secrets (by name, created by hand) | `repolace-site-env`, `repolace-tunnel-credentials` | `repolace-app-api-env`, `repolace-app-worker-env` (**provider keys only here**), `repolace-app-tunnel-credentials` |
| Registries | `repolace-site` | `repolace-api`, `repolace-worker` (x86_64, tags immutable) |
| GitHub roles | `repolace-site-build`, `repolace-site-deploy` (environment `production`) | `repolace-app-build`, `repolace-app-deploy` (environment **`production-app`** for the deploy), **both pinned to the workflow `deploy-app.yml`**. The build job has no environment, so its subject (`...:ref:refs/heads/main`) is the same as the site's build job's; only the pinned workflow file tells them apart. A test checks that no app role can be assumed by a job the site roles trust. Create the GitHub environment `production-app` with required reviewers before the first run: GitHub creates a missing one with no protection |
| OIDC provider | created here | **imported**: the site stack owns it and an account has one |

Context keys the app stack reads (the site stack's are `ami_id`, `architecture`, `instance_type`, `create_oidc_provider`, `existing_data_volume_id` and `bootstrap_ref`; the two stacks share only `github_repo` and `github_sub_prefix`, on purpose): `public_url` (**required**, `https://host`, no path), `app_ami_id` (**required**, a pinned
Canonical Ubuntu 24.04 LTS amd64 AMI; find it read-only with
`aws ssm get-parameter --name /aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id --query Parameter.Value --output text`; the parameter path is from memory and has not been run, so check the id it returns is Canonical's, 24.04, amd64),
`app_instance_type`, `data_volume_gib`, `docker_volume_gib`, `workspace_volume_gib`, `app_existing_data_volume_id` (must be in the instance's availability zone, which is the first public subnet's; a reused volume gets no snapshot policy, so tag it `repolace-app-snapshot=daily` by hand), `app_bootstrap_ref` (**use a commit sha for a real deploy**: `bootstrap-app.sh` is fetched by that ref and runs as root on a host holding the provider keys),
`github_repo`, `github_sub_prefix`. Do not put `public_url` in `cdk.json`: with it set, a missing `app_ami_id` stops the site's synth too. Same safeguards as the site stack: no inbound rule, no key pair, IMDSv2 with a hop limit of one, termination protection, a pinned AMI,
user data that only fetches `bootstrap-app.sh`. **The hop limit is not enough here.** It stops a rootful bridge container (the forwarded
packet's TTL drops) and nothing else: rootless Docker's user-space networking re-originates connections from the host's own network
namespace, so a rootless container (an image build with network on, the api or worker container, an SSRF in the API) can still reach
`169.254.169.254` and fetch the instance role's credentials: the three secrets, ECR pull and backup writes. Test runs are safe, because
the sandbox runs with `--network=none`. `bootstrap-app.sh` must therefore also drop that address for the Docker user with a host firewall
rule (for example an nftables `meta skuid` match), and the deploy checks must prove it from inside a container.

**Disks.** The docker and workspace volumes are NVMe devices on this instance family, so `/dev/sdg` and `/dev/sdh` are not stable names,
and both default to the same size as the data volume's. `host.env` therefore carries all three volume ids (`DATA_`, `DOCKER_`, `WORKSPACE_VOLUME_ID`),
and the bootstrap must find each by `/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_vol<id without the hyphen>`, waiting for the attachments, which
start after the instance (the user data can run first). Replacing the instance while the retained data volume is still attached to the old
one fails: follow "Losing the instance" above, with `app_existing_data_volume_id`.

```
cd infra/aws && . .venv/bin/activate
npx aws-cdk synth RepolaceAppStack -c ami_id=ami-... -c app_ami_id=ami-... -c public_url=https://app.example.com
python -m pytest --noconftest -c /dev/null --rootdir=. tests          # both stacks' tests
```

**The host's files:**

| File | What it does |
|---|---|
| `bootstrap-app.sh` | First boot as root: Docker's apt repository, rootless Docker for the user `repolace`, the three volumes found by id (formatted only when empty), cgroup v2 delegation, the `nft` rule that drops `169.254.169.254` (and the IPv6 address) for that user, then **proof against a real container** (it cannot reach the metadata service; `--memory`/`--pids-limit` work) before it writes `bootstrap.ok`. |
| `compose.app.yml` | postgres (pgvector), redis, rabbitmq (bind-mounted from the retained data volume), a one-shot `migrate`, `api`, `worker`, `worker-maintenance`, `cloudflared`. No host port. Provider keys reach `worker` only. |
| `deploy-app.sh` | Run through SSM with a 40-hex sha. Pulls both images, refreshes its files from the new API image, renders the three secrets, starts the stores, runs `alembic upgrade head` **alone**, starts everything, proves the version (the API's `/healthz` carries the build sha and `"service": "app"`, read locally and through the public URL; both workers must run the expected image and be healthy) and rolls back on failure. Refuses to run without `bootstrap.ok`, the metadata block and all three mounts. |
| `../../.github/workflows/deploy-app.yml` | Test (database tests included, against a Postgres service), build both images (amd64), deploy through SSM. Gated by the repository variable `APP_DEPLOY_ENABLED`; the deploy job uses the GitHub environment `production-app`, which **you create with required reviewers** (its OIDC subject is what the deploy role trusts). |

Secret contents (JSON is not used: each is the text of an env file). `repolace-app-api-env`: the keys of `infra/api.env.example` except
`DATABASE_URL`, `REDIS_URL` and `CELERY_BROKER_URL` (compose sets those, and `environment:` beats `env_file:`), with `API_BASE_URL` and
`UI_ALLOWED_HOSTS` for the public hostname and `DEV_NO_AUTH` unset or `false`. `repolace-app-worker-env`: the keys of `infra/worker.env.example`.
`deploy-app.sh` stops if the API secret holds a model provider key. `repolace-app-tunnel-credentials`: the new tunnel's credentials JSON; the
tunnel id and hostname are rendered from it and `PUBLIC_URL`, so no tunnel id is in the repository.

Known limits (not every statement here has been checked on the live host):

- Migrations must stay **backward compatible with the previous image** (add before you remove). The rollback restarts the previous image against the already migrated schema.
- The store passwords are generated on the host and kept on the root disk (`/opt/repolace/secrets`). Losing the root disk makes the data volume's stores unreadable even though the volume survives; they are **not yet backed up**. The daily snapshot covers the data volume only.
- Docker's apt key is trusted as Docker's documentation does (HTTPS and `signed-by`), with no pinned fingerprint.
- The rootless daemon's data root is on its own 80 GiB ext4 volume; the AppArmor profile that lets `rootlesskit` create a user namespace on Ubuntu 24.04 comes with `docker-ce-rootless-extras` (Docker's troubleshooting page says so; not tested here).
- The `nft` match is on the owning uid, which holds for rootless Docker's user-space networking (the connection is re-originated by a process of that user). The bootstrap tests it with a real container and stops if a container can still reach the service. It proves three things separately, because on the first boot (2026-12-10) a container's request to the metadata address never reached the host's firewall at all (rootless networking does not forward it, so the rule's counter stays at zero): a container's connections are made by that uid (a temporary counting rule), a container cannot get a token, and the block rule drops and counts a request from a process of that user.
- The AWS CLI comes from the `aws-cli` snap (linked into `/usr/local/bin`). Under SSM it **writes nothing when stdout is redirected to a file**, which left the secret files empty on the first deploy. `deploy-app.sh` pipes the output instead and stops if a secret comes back empty (PR #82). Do the same in any command you run there.
- **Secret files are root-only** (`api.env`, `worker.env`, `stack.env`: root, 0600). `deploy-app.sh` runs docker as root against the rootless socket, because the task worker holds that socket as the user `repolace`: a takeover of that user could otherwise read every secret by bind-mounting `/opt/repolace`. The one exception is the tunnel credentials (owned by `repolace`, 0400), which `cloudflared` reads as that user. The tunnel credential is therefore reachable from the worker's socket; everything else is not.
- The metadata block is checked three ways at bootstrap (a session-token request must fail, a positive control must succeed, the rule's own packet counter must be above zero), and again before every deploy. If the rule is missing the user manager, and so the rootless daemon, does not start. `IPAddressDeny` on the user manager is a second layer, unverified.
- `env_file` values are interpolated by compose: a secret that contains `$` is mangled or rejected. Escape it as `$$` in the secret.
- **A deploy while a task runs ends that task `interrupted`** (the worker is recreated). Deploy when the queue is empty.
- The rollback runs the previous images with the **new** `compose.app.yml`; a compose change the old image cannot take breaks the rollback.
- `app_bootstrap_ref` defaults to `main`, and root runs the script it points to. Pin a commit sha for a real deploy (the stack does not enforce it yet).

**Registering existing installations.** A fresh database knows no repositories, and GitHub only sends an `installation` webhook when something
changes. After the first deploy, run this once on the host, as root:

```
cd /opt/repolace
DOCKER_HOST=unix:///run/user/$(id -u repolace)/docker.sock docker compose -f compose.app.yml --project-directory /opt/repolace \
  --env-file stack.env --env-file last-good.env exec -T api uv run --project api repolace-register-installations
```

It covers every installation of the App (`--installation-id N` for one), is safe to run again, and exits 1 if any installation failed. It
makes nothing visible by itself: each user signs in afterwards, which records the repositories they may see. It was run on the app host on 2026-12-11.

Then set the GitHub App's webhook URL to `<public_url>/github/webhook`, so later changes arrive by themselves, and check that one delivery
answers 200 (the App's "Advanced" page lists them and can redeliver).

**Public exposure.** The app host makes the API, UI and webhook public on `public_url`, a hostname separate from the site's. The site's hostname must never serve them and must never be added to the app's `UI_ALLOWED_HOSTS`; the app's hostname has one route, the app's own tunnel. Sign-in is required on every repo and task route. A security review was done before the app was exposed; the hardening from it is [PR #79](https://github.com/repolace/repolace/pull/79). The limits above and in [docs/security.md](../../docs/security.md) stand: in-memory per-process rate limits, no server-side session revocation within 8 hours, path scrubbing by regex.

**Open follow-ups:** a per-user disable flag; replay protection for webhook deliveries; a duplicate-task race (two simultaneous requests can both pass the "already queued or running" check); Cloudflare rate-limit rules; HSTS; and the untested items at the top of this section.

**DNS record on the wrong tunnel.** On the first deploy, `cloudflared tunnel route dns` pointed the app's record at the **site** tunnel. This fixed it:

```
cloudflared --config /dev/null tunnel route dns --overwrite-dns <app tunnel id> <app hostname>
```

The likely cause, not confirmed, is the local `config.yml` overriding the tunnel argument. `/healthz` now names its service (`site` or `app`) and both deploy scripts check it, so a deploy fails if the other service answers (PR #83).

**First deploy checklist** (the same list is in [docs/operations.md](../../docs/operations.md#the-app-host-public-api-and-ui)):

1. Create the secrets `repolace-app-api-env`, `repolace-app-worker-env` and `repolace-app-tunnel-credentials` (contents above).
2. Create the GitHub environment `production-app` with required reviewers.
3. Set the repository variable `APP_DEPLOY_ENABLED`.
4. `cdk deploy RepolaceAppStack` with context `public_url`, `app_ami_id` and `app_bootstrap_ref` (a commit sha).
5. Run the `deploy-app` workflow for the first time and approve the deployment.
6. Run `repolace-register-installations` (above).
7. Set the App's webhook URL to `<public_url>/github/webhook` and check that a delivery answers 200.
8. Update the App's setup URL and callback URL, and the OAuth callback URL, to `public_url`.

The prices in the plan were from memory and are to be checked.

## The observability host

**`RepolaceObsStack`: running since 2026-12-27.** The app does not send to it until its secrets name it (step 4 below). One `t4g.medium` (Amazon Linux 2023, arm64) in the app host's subnet, running
`infra/observability/` plus `compose.aws.yml`. It exists only when `obs_account` is given, so the other stacks' commands are unchanged.
About $32 a month (prices looked up on 2026-12-27: instance $24.53, 50 GiB of gp3 $4.00, public IPv4 address $3.65).

| Port | What | Who can reach it |
|---|---|---|
| 4318 | the collector, with `TELEMETRY_OTLP_TOKEN` | the app host's security group |
| 3201 | one trace by id, with `TEMPO_READ_TOKEN` (`infra/observability/Caddyfile`) | the app host's security group |
| 3000 | Grafana, with a login | localhost: SSM port forwarding |

Both open ports need a token because a container on the app host leaves from the same address as the worker. The traffic is plain HTTP inside
the VPC. The disk holds 14 days of telemetry, has no snapshots and is deleted with the stack.

**First deploy**, every AWS command with `--profile repolace`:

1. Create the secret `repolace-obs-env`, as plain text (not JSON), three different values of at least 32 letters and digits:
   `TELEMETRY_OTLP_TOKEN=...`, `TEMPO_READ_TOKEN=...`, `GRAFANA_ADMIN_PASSWORD=...`.
2. Deploy the stack. `obs_bootstrap_ref` is a commit on GitHub, because root runs what is fetched at it.

   ```
   npx aws-cdk deploy RepolaceObsStack --profile repolace -c obs_account=<account id> -c obs_ami_id=ami-... -c obs_bootstrap_ref=<40-hex sha> \
     -c obs_vpc_id=vpc-... -c obs_subnet_id=subnet-... -c obs_zone=us-east-1a -c obs_app_security_group_id=sg-...
   ```
3. On the host, through SSM: `/opt/repolace/deploy-obs.sh <40-hex sha>`. It ends by sending a trace, reading it back, and checking that
   requests without the right token get a 401. Run it again with a newer sha to upgrade; there is no workflow for it.
4. Add to `repolace-app-worker-env`: `TELEMETRY_OTLP_ENDPOINT` (the stack's `OtlpEndpoint` output) and `TELEMETRY_OTLP_TOKEN`. Add to
   `repolace-app-api-env`: the same two, plus `TEMPO_URL` (the `TempoUrl` output) and `TEMPO_TOKEN` (the value of `TEMPO_READ_TOKEN`).
5. Deploy the app. To turn telemetry off again, empty those settings and deploy.

Grafana: `aws ssm start-session --profile repolace --target <instance id> --document-name AWS-StartPortForwardingSession --parameters portNumber=3000,localPortNumber=3000`,
then <http://localhost:3000>. The admin password is read on the first boot only; change it in Grafana afterwards.

A replaced instance has a new address, so steps 3 to 5 are repeated. If the host is down, tasks and the app are unaffected: spans are dropped.

## Honest limits

A single VM is not highly available: recovery is a reboot (everything restarts at boot), a nightly backup and the
CDK stack. Not yet tested on the site host: a restore with rows in the table, a rollback under a real failure.

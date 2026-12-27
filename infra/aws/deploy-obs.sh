#!/usr/bin/env bash
# Put one commit's infra/observability on this host and start it. Run as root through SSM:
#   /opt/repolace/deploy-obs.sh <40-hex sha>
# It never prints a secret. It ends by proving, with a trace of its own, that a sender without the token is refused,
# that a trace sent with it can be read back, and that reading needs the other token.
set -euo pipefail
set +x
umask 077
exec 9>/run/repolace-deploy.lock
flock -n 9 || { echo "another deploy is running" >&2; exit 1; }

APP_DIR="/opt/repolace"
# shellcheck source=/dev/null
source "${APP_DIR}/host.env"   # AWS_REGION, OBS_ENV_SECRET, BOOTSTRAP_REPO
log() { printf '[deploy-obs %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }

sha="${1:-}"
[[ "${sha}" =~ ^[0-9a-f]{40}$ ]] || { echo "usage: deploy-obs.sh <40-hex git sha>" >&2; exit 2; }
[[ -f "${APP_DIR}/bootstrap.ok" ]] || { echo "bootstrap-obs.sh has not finished on this host" >&2; exit 1; }
mountpoint -q /var/lib/docker-volumes || { echo "the data volume is not mounted" >&2; exit 1; }

# --- 1. The files, at the commit ---
stage="$(mktemp -d)"
trap 'rm -rf "${stage}"' EXIT
curl -fsSL "https://codeload.github.com/${BOOTSTRAP_REPO}/tar.gz/${sha}" | tar -xz -C "${stage}" --strip-components=1 --wildcards '*/infra/observability/*'
# The containers read these as other users; nothing in them is secret.
chmod -R u=rwX,go=rX "${stage}/infra/observability"

# --- 2. The secret: three KEY=value lines, letters and digits only, so none can mean something to compose or Caddy ---
aws secretsmanager get-secret-value --region "${AWS_REGION}" --secret-id "${OBS_ENV_SECRET}" \
  --query SecretString --output text | tr -d '\r' > "${stage}/obs.env"
for key in TELEMETRY_OTLP_TOKEN TEMPO_READ_TOKEN GRAFANA_ADMIN_PASSWORD; do
  grep -Eq "^${key}=[A-Za-z0-9]{32,}\$" "${stage}/obs.env" \
    || { log "${OBS_ENV_SECRET} needs ${key}, at least 32 letters and digits"; exit 1; }
done
value() { sed -n "s/^$1=//p" "${stage}/obs.env" | tail -1; }
otlp_token="$(value TELEMETRY_OTLP_TOKEN)"
read_token="$(value TEMPO_READ_TOKEN)"
[[ "${otlp_token}" != "${read_token}" ]] || { log "the ingest and read tokens must differ"; exit 1; }
printf 'OTLP_BIND=0.0.0.0\n' >> "${stage}/obs.env"   # the security group admits the app host only

rm -rf "${APP_DIR}/observability.old"
[[ -d "${APP_DIR}/observability" ]] && mv "${APP_DIR}/observability" "${APP_DIR}/observability.old"
mv "${stage}/infra/observability" "${APP_DIR}/observability"
install -m 0600 "${stage}/obs.env" "${APP_DIR}/obs.env"

# --- 3. Start it. Recreated every time, because a changed config file alone does not restart a container ---
compose() {
  docker compose -p repolace-obs -f "${APP_DIR}/observability/compose.yml" -f "${APP_DIR}/observability/compose.aws.yml" \
    --env-file "${APP_DIR}/obs.env" --profile observability "$@"
}
log "starting ${sha}"
compose pull --quiet
compose up -d --force-recreate --remove-orphans >/dev/null

# --- 4. Prove it ---
request() {  # request <token or ""> <curl arguments...>: the status code. The token goes in on stdin, never in argv
  local token="$1"; shift
  { [[ -z "${token}" ]] || printf 'header = "Authorization: Bearer %s"\n' "${token}"; } \
    | curl -s -K - --max-time 5 -o "${stage}/body" -w '%{http_code}' "$@" || true
}
trace_id="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
span_id="$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
now="$(date +%s)"
printf '{"resourceSpans":[{"resource":{"attributes":[{"key":"service.name","value":{"stringValue":"repolace-obs-check"}}]},"scopeSpans":[{"spans":[{"traceId":"%s","spanId":"%s","name":"deploy.check","kind":1,"startTimeUnixNano":"%s000000000","endTimeUnixNano":"%s000000000"}]}]}]}' \
  "${trace_id}" "${span_id}" "${now}" "${now}" > "${stage}/trace.json"
otlp=(-X POST -H 'Content-Type: application/json' --data-binary "@${stage}/trace.json" http://127.0.0.1:4318/v1/traces)
read_url="http://127.0.0.1:3201/api/v2/traces/${trace_id}"

sent="" found=""
for _ in $(seq 1 40); do
  [[ -n "${sent}" ]] || { [[ "$(request "${otlp_token}" "${otlp[@]}")" == 200 ]] && sent=1; }
  if [[ -n "${sent}" && "$(request "${read_token}" "${read_url}")" == 200 ]] && grep -q deploy.check "${stage}/body"; then
    found=1
    break
  fi
  sleep 3
done
[[ -n "${found}" ]] || { log "FAILED: the test trace did not come back (sent: ${sent:-no})"; compose ps --format '{{.Service}} {{.Status}}'; exit 1; }
for attempt in "$(request "" "${otlp[@]}")" "$(request "${read_token}" "${otlp[@]}")" "$(request "" "${read_url}")" "$(request "${otlp_token}" "${read_url}")"; do
  [[ "${attempt}" == 401 ]] || { log "FAILED: a request without the right token got ${attempt}; stopping"; compose stop; exit 1; }
done
# Grafana is the slowest to start: its first boot creates a database.
grafana=""
for _ in $(seq 1 40); do
  [[ "$(request "" http://127.0.0.1:3000/api/health)" == 200 ]] && { grafana=1; break; }
  sleep 3
done
[[ -n "${grafana}" ]] || { log "FAILED: Grafana is not healthy"; exit 1; }

printf '%s\n' "${sha}" > "${APP_DIR}/current_sha"
rm -rf "${APP_DIR}/observability.old"
docker image prune --all --force >/dev/null 2>&1 || true   # this host runs nothing else
log "deployed ${sha}: a trace was sent and read back, and requests without the right token were refused"

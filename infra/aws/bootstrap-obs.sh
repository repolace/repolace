#!/usr/bin/env bash
# First-boot setup of the observability host (Amazon Linux 2023), run once by the instance's user data, which has
# written /opt/repolace/host.env. It installs Docker and the compose plugin and puts Docker's data on the data
# volume. It starts nothing: deploy-obs.sh does, once the secret exists.
set -euo pipefail

COMPOSE_VERSION="v2.35.1"
APP_DIR="/opt/repolace"
DATA_MOUNT="/var/lib/docker-volumes"

# shellcheck source=/dev/null
source "${APP_DIR}/host.env"   # DATA_VOLUME_ID, BOOTSTRAP_REPO, BOOTSTRAP_REF

dnf install -y docker tar xfsprogs

# The disk is an NVMe device whose by-id name carries the volume id without its dash. It can attach after boot.
device="/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_${DATA_VOLUME_ID/-/}"
for _ in $(seq 1 60); do
  [[ -e "${device}" ]] && break
  sleep 2
done
[[ -e "${device}" ]] || { echo "data volume ${DATA_VOLUME_ID} did not appear" >&2; exit 1; }
# A volume that already holds a filesystem (a replaced instance) is never formatted.
if ! blkid "${device}" >/dev/null 2>&1; then
  mkfs.xfs -L repolace-obs "${device}"   # an XFS label is at most 12 characters
fi
mkdir -p "${DATA_MOUNT}"
uuid="$(blkid -s UUID -o value "${device}")"
grep -q "${uuid}" /etc/fstab || echo "UUID=${uuid} ${DATA_MOUNT} xfs defaults,nofail 0 2" >> /etc/fstab
mountpoint -q "${DATA_MOUNT}" || mount "${DATA_MOUNT}"

mkdir -p /etc/docker /etc/systemd/system/docker.service.d
printf '{\n  "data-root": "%s/docker"\n}\n' "${DATA_MOUNT}" > /etc/docker/daemon.json
printf '[Unit]\nRequiresMountsFor=%s\n' "${DATA_MOUNT}" > /etc/systemd/system/docker.service.d/10-data-volume.conf
systemctl daemon-reload
systemctl enable --now docker

# --- Compose plugin (pinned, checksum verified) ---
arch="$(uname -m)"
plugin_dir="/usr/local/lib/docker/cli-plugins"
mkdir -p "${plugin_dir}"
base="https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}"
tmp="$(mktemp -d)"
curl -fsSL -o "${tmp}/docker-compose" "${base}/docker-compose-linux-${arch}"
curl -fsSL -o "${tmp}/docker-compose.sha256" "${base}/docker-compose-linux-${arch}.sha256"
expected="$(cut -d' ' -f1 "${tmp}/docker-compose.sha256")"
echo "${expected}  ${tmp}/docker-compose" | sha256sum --check --status
install -m 0755 "${tmp}/docker-compose" "${plugin_dir}/docker-compose"
rm -rf "${tmp}"

curl -fsSL -o "${APP_DIR}/deploy-obs.sh" "https://raw.githubusercontent.com/${BOOTSTRAP_REPO}/${BOOTSTRAP_REF}/infra/aws/deploy-obs.sh"
chmod 0755 "${APP_DIR}/deploy-obs.sh"
touch "${APP_DIR}/bootstrap.ok"

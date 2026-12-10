#!/usr/bin/env bash
# Install or update KFARM remotely. Set SSH_CONFIG for ports, User and keys.
set -euo pipefail
if (( $# < 2 )); then
  echo "Usage: $0 CONTROLLER IP_OR_DNS [WORKER_SSH_ALIAS ...]" >&2
  exit 2
fi
root="$(cd "$(dirname "$0")/.." && pwd)"
controller=$1
domain=$2
shift 2
[[ $domain =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || exit 2
[[ ${KFARM_SSH_NETWORKS:-} =~ ^[a-fA-F0-9:.,/]*$ ]] || exit 2
[[ ${KFARM_PUBLIC_ID_SCOPE:-} =~ ^([0-9]+:[0-9]+)?$ ]] || exit 2
for target in "$controller" "$@"; do
  [[ $target =~ ^[A-Za-z0-9][A-Za-z0-9_.@-]*$ ]] || exit 2
done
ssh_args=(-o StrictHostKeyChecking=yes -o ConnectTimeout=10)
[[ -z ${SSH_CONFIG:-} ]] || ssh_args+=(-F "$SSH_CONFIG")
remote() { ssh "${ssh_args[@]}" "$@"; }
stage() {
  tar -C "$root" --exclude=__pycache__ -czf - Dockerfile requirements.txt requirements-agent.txt kfarm migrations deploy |
    remote "$1" 'umask 077; install -d /opt/kfarm-deploy; tar -xzf - -C /opt/kfarm-deploy'
}
docker_setup() {
  remote "$1" 'if ! docker compose version >/dev/null 2>&1; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    if apt-cache show docker-compose-plugin >/dev/null 2>&1; then package=docker-compose-plugin
    else package=docker-compose-v2; fi
    if command -v docker >/dev/null; then apt-get install -y "$package"
    else apt-get install -y docker.io "$package"; fi
  fi
  systemctl start docker'
}
docker_setup "$controller"
stage "$controller"
remote "$controller" bash -s -- "$domain" "${KFARM_SSH_NETWORKS:-}" "${KFARM_PUBLIC_ID_SCOPE:-}" <<'REMOTE'
set -euo pipefail
cd /opt/kfarm-deploy
umask 077
install -d -m 0755 trust
if [[ ! -e .env ]]; then
  printf 'KFARM_DOMAIN=%s\nKFARM_ADMIN=admin\nDB_PASSWORD=%s\nMQ_PASSWORD=%s\nSSH_NETWORKS=%s\n' \
   "$1" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" "$2" > .env
fi
grep -Fxq "KFARM_DOMAIN=$1" .env || { echo "Existing deployment uses a different domain" >&2; exit 1; }
if [[ -n $2 ]]; then
  sed -i '/^SSH_NETWORKS=/d' .env
  printf 'SSH_NETWORKS=%s\n' "$2" >> .env
fi
if [[ -n $3 ]]; then
  sed -i '/^KFARM_PUBLIC_HLS=/d; /^KFARM_PUBLIC_ID_SCOPE=/d' .env
  printf 'KFARM_PUBLIC_HLS=1\nKFARM_PUBLIC_ID_SCOPE=%s\n' "$3" >> .env
fi
docker compose -p kfarm -f deploy/standalone.yaml --env-file .env up -d --build --wait --wait-timeout 180 </dev/null
docker compose -p kfarm -f deploy/standalone.yaml --env-file .env exec -T caddy \
  cat /data/caddy/pki/authorities/local/root.crt </dev/null > trust/ca.crt.new
chmod 0644 trust/ca.crt.new
mv trust/ca.crt.new trust/ca.crt
REMOTE
if ! remote "$controller" 'test -s /opt/kfarm-deploy/admin-password'; then
  remote "$controller" 'cd /opt/kfarm-deploy && umask 077 && openssl rand -hex 24 > admin-password.new &&
     docker compose -p kfarm -f deploy/standalone.yaml --env-file .env exec -T connector python -m kfarm.cli user admin --role administrator < admin-password.new && mv admin-password.new admin-password'
fi
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
remote "$controller" 'cd /opt/kfarm-deploy && docker compose -p kfarm -f deploy/standalone.yaml --env-file .env exec -T caddy cat /data/caddy/pki/authorities/local/root.crt' > "$tmp/ca.crt"
for agent in "$@"; do
  id="worker-$(printf '%s' "$agent" | sha256sum | cut -c1-12)"
  docker_setup "$agent"
  stage "$agent"
  remote "$controller" bash -s -- "$id" > "$tmp/enrollment.json" <<'REMOTE'
set -euo pipefail
cd /opt/kfarm-deploy
umask 077
mkdir -p workers
if [[ ! -s workers/$1.json ]]; then
  docker compose -p kfarm -f deploy/standalone.yaml --env-file .env exec -T connector \
    python -m kfarm.cli enroll admin "$1" --threads 4 < /dev/null > "workers/$1.json.new"
  mv "workers/$1.json.new" "workers/$1.json"
fi
cat "workers/$1.json"
REMOTE
  python3 - "$tmp/enrollment.json" "$domain" > "$tmp/agent.json" <<'PY'
import json,sys
data=json.load(open(sys.argv[1]))
data.update(public="https://"+sys.argv[2],catalog="https://kinescope.io",storage="/srv/kfarm",
            threads=4,ca="/run/kfarm-ca.crt")
print(json.dumps(data))
PY
  tar -C "$tmp" -czf - ca.crt agent.json |
    remote "$agent" 'umask 077; tar -xzf - -C /opt/kfarm-deploy; chown 10001:10001 /opt/kfarm-deploy/agent.json; chmod 0600 /opt/kfarm-deploy/agent.json; chmod 0644 /opt/kfarm-deploy/ca.crt; install -d -o 10001 -g 10001 -m 0750 /srv/kfarm'
  remote "$agent" 'cd /opt/kfarm-deploy; docker compose -p kfarm-agent -f deploy/worker.yaml up -d --build'
done
printf 'KFARM URL: https://%s\n' "$domain"
printf 'Admin password file on controller: /opt/kfarm-deploy/admin-password\n'

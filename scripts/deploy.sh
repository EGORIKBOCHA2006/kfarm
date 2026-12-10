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
[[ ${KFARM_PROTOCOL:-} =~ ^(http|https)?$ ]] || exit 2
[[ ${KFARM_OPEN_REGISTRATION:-} =~ ^[01]?$ ]] || exit 2
[[ ${KFARM_SSH_NETWORKS:-} =~ ^[a-fA-F0-9:.,/]*$ ]] || exit 2
[[ ${KFARM_PUBLIC_ID_SCOPE:-} =~ ^([0-9]+:[0-9]+)?$ ]] || exit 2
for target in "$controller" "$@"; do
  [[ $target =~ ^[A-Za-z0-9][A-Za-z0-9_.@-]*$ ]] || exit 2
done
ssh_args=(-o StrictHostKeyChecking=yes -o ConnectTimeout=10)
[[ -z ${SSH_CONFIG:-} ]] || ssh_args+=(-F "$SSH_CONFIG")
remote() { ssh "${ssh_args[@]}" "$@"; }
stage() {
  tar -C "$root" --exclude=__pycache__ -czf - .dockerignore Dockerfile requirements.txt requirements-agent.txt kfarm migrations deploy |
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
# SSH passes a shell command string. Quote even empty optional settings.
bootstrap=$(printf 'bash -s -- %q %q %q %q %q' "$domain" "${KFARM_SSH_NETWORKS:-}" \
  "${KFARM_PUBLIC_ID_SCOPE:-}" "${KFARM_PROTOCOL:-}" "${KFARM_OPEN_REGISTRATION:-}")
deployment=$(remote "$controller" "$bootstrap" <<'REMOTE'
set -euo pipefail
cd /opt/kfarm-deploy
umask 077
install -d -m 0755 trust
domain=$1
protocol=${4:-http}
if [[ -f .env ]]; then
  stored_protocol=$(sed -n 's/^KFARM_PROTOCOL=//p' .env)
  stored_protocol=${stored_protocol:-https}
  if [[ -n $4 && $4 != "$stored_protocol" ]]; then
    echo "Existing deployment uses $stored_protocol; the agents must be migrated together before changing protocol." >&2
    exit 1
  fi
  protocol=$stored_protocol
fi
compose=(docker compose -p kfarm -f deploy/standalone.yaml --env-file .env)
if [[ ! -e .env ]]; then
  printf 'KFARM_DOMAIN=%s\nKFARM_PROTOCOL=%s\nKFARM_ADMIN=admin\nDB_PASSWORD=%s\nMQ_PASSWORD=%s\nSSH_NETWORKS=%s\n' \
    "$domain" "$protocol" "$(openssl rand -hex 32)" "$(openssl rand -hex 32)" "$2" > .env
  if [[ $protocol == http ]]; then
    printf 'KFARM_PORT=80\nKFARM_CADDYFILE=Caddyfile.http\nKFARM_HTTP=1\nKFARM_AGENT_CA=\n' >> .env
  fi
fi
grep -Fxq "KFARM_DOMAIN=$domain" .env || { echo "Existing deployment uses a different domain" >&2; exit 1; }
if [[ -n $2 ]]; then
  sed -i '/^SSH_NETWORKS=/d' .env
  printf 'SSH_NETWORKS=%s\n' "$2" >> .env
fi
if [[ -n $3 ]]; then
  sed -i '/^KFARM_PUBLIC_HLS=/d; /^KFARM_PUBLIC_ID_SCOPE=/d' .env
  printf 'KFARM_PUBLIC_HLS=1\nKFARM_PUBLIC_ID_SCOPE=%s\n' "$3" >> .env
fi
if [[ -n $5 ]]; then
  sed -i '/^KFARM_OPEN_REGISTRATION=/d' .env
  printf 'KFARM_OPEN_REGISTRATION=%s\n' "$5" >> .env
fi
"${compose[@]}" up -d --build --wait --wait-timeout 180 </dev/null >&2
if [[ $protocol == https ]]; then
  "${compose[@]}" exec -T caddy cat /data/caddy/pki/authorities/local/root.crt </dev/null > trust/ca.crt.new
  chmod 0644 trust/ca.crt.new
  mv trust/ca.crt.new trust/ca.crt
fi
if [[ ! -s admin-password ]]; then
  if [[ ! -s admin-password.new ]]; then
    openssl rand -hex 24 > admin-password.new
  fi
  "${compose[@]}" exec -T connector python -m kfarm.cli user admin --role administrator < admin-password.new >&2
  mv admin-password.new admin-password
fi
printf '%s %s\n' "$domain" "$protocol"
REMOTE
)
read -r domain protocol <<< "$deployment"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
if [[ $protocol == https ]]; then
  remote "$controller" 'cat /opt/kfarm-deploy/trust/ca.crt' > "$tmp/ca.crt"
  install -m 0644 "$tmp/ca.crt" "./kfarm-ca.crt"
else
  touch "$tmp/ca.crt"
fi
python3 - "$domain" "$tmp/ca.crt" "$protocol" <<'PYTHON'
import json
import ssl
import sys
import time
from urllib.request import urlopen

domain, ca, protocol = sys.argv[1:]
context = ssl.create_default_context(cafile=ca) if protocol == "https" else None
url = f"{protocol}://{domain}/health"
deadline = time.monotonic() + 180
while True:
    try:
        with urlopen(url, context=context, timeout=5) as response:
            if json.load(response).get("ok") is True:
                break
    except (OSError, ValueError) as error:
        if time.monotonic() >= deadline:
            raise SystemExit(f"KFARM is not ready at {url}: {error}")
    if time.monotonic() >= deadline:
        raise SystemExit(f"Unexpected health response at {url}")
    time.sleep(3)
PYTHON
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
  python3 - "$tmp/enrollment.json" "$domain" "$protocol" > "$tmp/agent.json" <<'PY'
import json,sys
data=json.load(open(sys.argv[1]))
protocol = sys.argv[3]
data.update(public=f"{protocol}://{sys.argv[2]}", catalog="https://kinescope.io", storage="/srv/kfarm",
            threads=4, ca="/run/kfarm-ca.crt" if protocol == "https" else None, allow_http=protocol == "http")
print(json.dumps(data))
PY
  tar -C "$tmp" -czf - ca.crt agent.json |
    remote "$agent" 'umask 077; tar -xzf - -C /opt/kfarm-deploy; chown 10001:10001 /opt/kfarm-deploy/agent.json; chmod 0600 /opt/kfarm-deploy/agent.json; chmod 0644 /opt/kfarm-deploy/ca.crt; install -d -o 10001 -g 10001 -m 0750 /srv/kfarm'
  remote "$agent" 'cd /opt/kfarm-deploy; docker compose -p kfarm-agent -f deploy/worker.yaml up -d --build'
done
printf 'KFARM URL: %s://%s\n' "$protocol" "$domain"
if [[ $protocol == https ]]; then
  printf 'Internal CA certificate: %s/kfarm-ca.crt\n' "$PWD"
fi
printf 'Admin password file on controller: /opt/kfarm-deploy/admin-password\n'

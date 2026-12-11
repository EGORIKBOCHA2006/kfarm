#!/usr/bin/env bash
set -euo pipefail

usage() {
  printf 'Использование: %s [КОЛИЧЕСТВО] [ВЛАДЕЛЕЦ]\nПо умолчанию: 3 admin.\n' "${0##*/}"
}

if [[ ${1:-} == -h || ${1:-} == --help ]]; then
  usage
  exit 0
fi
count=${1:-3}
owner=${2:-admin}
if (( $# > 2 )) || [[ ! $count =~ ^[1-9][0-9]{0,2}$ ]] || (( count > 128 )) ||
   [[ ! $owner =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{2,79}$ ]]; then
  usage >&2
  exit 2
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
umask 077
mkdir -p .secrets/demo
exec 9>.secrets/demo/start.lock
flock -n 9 || { printf 'Демоагенты уже запускаются.\n' >&2; exit 1; }

docker compose exec -T connector python -c '
import os
from urllib.parse import urlsplit
from urllib.request import urlopen

public = urlsplit(os.environ["PUBLIC_ORIGIN"])
if public.scheme != "http" or public.hostname not in {"127.0.0.1", "localhost"}:
    raise SystemExit("Демоагенты доступны в локальном HTTP-режиме координатора.")
if os.getenv("KFARM_LAB") == "1" or os.environ["CATALOG_ORIGIN"] != "https://kinescope.io":
    raise SystemExit("Запустите локальный координатор с реальным источником Kinescope по README.")
with urlopen("http://127.0.0.1:8000/health", timeout=5) as response:
    if response.status != 200:
        raise SystemExit("Координатор ещё не готов.")
'

export DEMO_UID="$(id -u)" DEMO_GID="$(id -g)"
compose=(docker compose -f compose.yaml -f compose.demo.yaml)
for ((i = 1; i <= count; i++)); do
  worker="demo-worker-$i"
  container="kfarm-$worker"
  config=".secrets/demo/$worker.json"
  storage=".secrets/demo/$worker"
  mkdir -p "$storage"

  if [[ -s $config ]]; then
    worker_id=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["worker_id"])' "$config")
    docker compose exec -T connector python -c '
import sys
from kfarm.db import connect

worker_id, owner = sys.argv[1:]
with connect() as db:
    registered = db.execute(
        "SELECT u.username FROM workers w JOIN users u ON u.id=w.owner WHERE w.id=%s",
        [worker_id],
    ).fetchone()
if not registered or registered["username"] != owner.lower():
    raise SystemExit("Сохранённая регистрация демоагента не найдена у указанного владельца.")
' "$worker_id" "$owner"
  elif docker container inspect "$container" >/dev/null 2>&1; then
    printf 'Контейнер %s существует, но его конфигурация %s недоступна.\n' "$container" "$config" >&2
    exit 1
  else
    credentials=$(docker compose exec -T connector python -m kfarm.cli enroll "$owner" "$worker" --threads 1 |
      python3 -c 'import json,sys; c=json.load(sys.stdin); c.update(public="http://connector:8000", allow_http=True, catalog="https://kinescope.io", storage="/srv/kfarm", threads=1); print(json.dumps(c))')
    printf '%s\n' "$credentials" > "$config"
  fi

  if docker container inspect "$container" >/dev/null 2>&1; then
    docker start "$container"
  else
    DEMO_CONFIG="./$config" DEMO_STORAGE="./$storage" \
      "${compose[@]}" run -d --no-deps --name "$container" demo-worker
  fi
done

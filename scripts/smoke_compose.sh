#!/usr/bin/env bash
# Deployability check: bring the whole stack up with docker compose, run one incident end to end through
# the real containers, tear everything down. Used by the `compose-smoke` CI job; runnable locally.
#
#   login -> inject (bad payments deploy) -> detect -> investigate -> verify (sandbox) -> approve
#
# Injection and ingestion run inside the worker container (that is where the platform's CLI, the target
# repository and the telemetry volume live); everything after that goes through the HTTP API only.
set -euo pipefail
cd "$(dirname "$0")/.."

export POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')}"
export GRAFANA_ADMIN_PASSWORD="${GRAFANA_ADMIN_PASSWORD:-$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')}"
export RCP_AUTH_COOKIE_SECURE=false
export SMOKE_PW="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
COMPOSE="docker compose -p rcp-smoke"

cleanup() {
  status=$?
  if [ $status -ne 0 ]; then
    echo "::group::container logs"; $COMPOSE logs --no-color --tail 200 api worker migrate || true; echo "::endgroup::"
  fi
  $COMPOSE down -v --remove-orphans >/dev/null 2>&1 || true
  exit $status
}
trap cleanup EXIT

echo "[smoke] build images"
$COMPOSE build api
echo "[smoke] database, then migrations as an explicit one-shot step"
$COMPOSE up -d --wait --wait-timeout 120 postgres
$COMPOSE run --rm migrate
echo "[smoke] api (waits for its health check)"
$COMPOSE up -d --no-deps --wait --wait-timeout 300 api
# the worker's health check is disabled on purpose, and 'up --wait' treats a service without one as an
# error, so start it without --wait and wait for its own start-up log line instead
echo "[smoke] worker (waits for 'worker started' in its log)"
$COMPOSE up -d --no-deps worker
for _ in $(seq 1 60); do
  if $COMPOSE logs worker 2>/dev/null | grep -q '"worker started"'; then break; fi
  sleep 2
done
$COMPOSE logs worker | grep -q '"worker started"' || { echo "[smoke] worker did not start"; exit 1; }

echo "[smoke] create a reviewer account"
printf '%s\n' "$SMOKE_PW" | $COMPOSE exec -T api python -m rcp.cli users create smoke-reviewer --role reviewer --password-stdin

echo "[smoke] inject a bad deploy into the target app and ingest its telemetry"
tdir=$($COMPOSE exec -T worker python -m rcp.cli simulate payments-bad-deploy --baseline 30 --fault 25 \
  | python3 -c 'import re, sys; print(re.search(r"\"telemetry_dir\": \"([^\"]+)\"", sys.stdin.read()).group(1))')
$COMPOSE exec -T worker python -m rcp.cli ingest "$tdir" >/dev/null

uv run --no-project --with 'httpx<1' python scripts/smoke_api.py --base http://localhost:8000 --user smoke-reviewer --password-env SMOKE_PW

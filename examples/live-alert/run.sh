#!/bin/sh
# One command: start the stack, wait for the real alert, let IncidentTrail take it, stop the stack.
#   examples/live-alert/run.sh            rule engine
#   examples/live-alert/run.sh claude     Claude (needs ANTHROPIC_API_KEY, optional ANTHROPIC_BASE_URL)
# Needs Docker with compose, a running Meko (`meko start`) and a seeded datapack (`python3 -m incident_trail seed`).
# Linux without Docker Desktop: RECEIVER_HOST=0.0.0.0 (Alertmanager reaches the host through the bridge gateway).
set -eu
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
MODEL="${1:-rules}"
COMPOSE="docker compose -f $HERE/docker-compose.yml"
trap '$COMPOSE down -v >/dev/null 2>&1 || true' EXIT INT TERM
$COMPOSE up -d
echo "stack up: exports-api fills its 16 MiB scratch volume in about 30 s; alerts fire about a minute later"
cd "$ROOT"
python3 -m incident_trail --model "$MODEL" receive --once --timeout 300 --host "${RECEIVER_HOST:-127.0.0.1}" \
  --metrics-url http://127.0.0.1:18080/metrics \
  --logs-cmd "$COMPOSE logs --no-log-prefix --no-color --since 10m exports-api" \
  --log-lines 120 --out "${INCIDENT_TRAIL_HOME:-.incident-trail}/live" --run --yes

#!/usr/bin/env bash
# Load test (OPS-06): seeds history into a scratch database, times every
# dashboard query and a rule-evaluation pass against it, then ramps up
# simulated agents against a real API until it stops keeping up.
# Needs the dev Postgres (scripts/dev-db.sh up) and ingest/.venv with dev deps.
# Usage: scripts/load-test.sh [--history-hosts N] [--history-hours H] [--hosts 50,100,...]
#                             [--interval S] [--step-seconds S] [--skip-ingest] [--keep]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT/ingest/.venv/bin/python"

if [ ! -x "$PYTHON" ]; then
  echo "ingest/.venv not found; set it up first (see docs/setup.md)" >&2
  exit 2
fi
exec "$PYTHON" -m pulse_ingest.loadtest "$@"

#!/usr/bin/env bash
# Copy this file to var/stop-satellite.sh and adjust DAGR_PYTHON to the target interpreter.
# Requests the satellite watchdog to gracefully stop the agent and exit.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PY="${DAGR_PYTHON:-python3}"
exec "$PY" -m dagrunner.watchdog --stop --role satellite --root "$ROOT"

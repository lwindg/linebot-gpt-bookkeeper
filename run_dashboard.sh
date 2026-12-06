#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
HOST="${DASHBOARD_HOST:-127.0.0.1}"
PORT="${DASHBOARD_PORT:-8765}"
exec env PYTHONPATH=. uv run python -m app.dashboard_app --host "$HOST" --port "$PORT"

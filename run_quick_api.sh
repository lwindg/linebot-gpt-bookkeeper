#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
HOST="${QUICK_API_HOST:-127.0.0.1}"
PORT="${QUICK_API_PORT:-8766}"
exec env PYTHONPATH=. uv run python -m app.quick_api_app --host "$HOST" --port "$PORT"

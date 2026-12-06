#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
exec env PYTHONPATH=. uv run python -m app.telegram_bot

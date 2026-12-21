#!/bin/sh
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$SCRIPT_DIR"

if [ -x "$SCRIPT_DIR/.venv/bin/trading-lab" ]; then
    BIN="$SCRIPT_DIR/.venv/bin/trading-lab"
else
    BIN="trading-lab"
fi

exec "$BIN" weekly --symbol BTC --days 7 "$@"

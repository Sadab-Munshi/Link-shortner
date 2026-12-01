#!/usr/bin/env bash
# Start the Snip URL shortener.
set -euo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-8000}" exec python3 app/server.py

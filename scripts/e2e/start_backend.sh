#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BACKEND_DIR="$ROOT_DIR/backend"

DEFAULT_DB_URL="sqlite:///$BACKEND_DIR/.tmp/e2e.sqlite3"
export DATABASE_URL="${DATABASE_URL:-$DEFAULT_DB_URL}"
export BACKEND_PORT="${BACKEND_PORT:-8010}"
export JWT_SECRET="${JWT_SECRET:-e2e-test-secret-32-bytes-minimum}"
# The e2e suite runs on machines with and without Maia3 weights, so the local
# engine is off by default (opponent moves 503, then browser Stockfish). Opt in
# for a manual run with MAIA3_ENABLED=1.
export MAIA3_ENABLED="${MAIA3_ENABLED:-0}"

if [[ "$DATABASE_URL" == sqlite:///* ]]; then
  DB_PATH="${DATABASE_URL#sqlite:///}"
  mkdir -p "$(dirname "$DB_PATH")"
fi

cd "$BACKEND_DIR"
source .venv/bin/activate
python scripts/seed_e2e_data.py --reset --database-url "$DATABASE_URL"

# Builds the opening registry before binding the port, so a green /health means the
# server is ready even in a checkout with no opening-graph cache. The uvicorn
# settings live there too.
exec python scripts/serve_e2e.py --port "$BACKEND_PORT"

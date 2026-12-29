#!/usr/bin/env bash
# Run the mitmproxy TLS test from any folder.
#
#   scripts/tls-test.sh            uses the foundryproxy:local image (builds it if missing)
#   scripts/tls-test.sh --build    rebuilds the image first
#
# Exits 0 when every check passes. Everything it starts is removed afterwards.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE=(docker compose --project-directory "$ROOT" -f "$ROOT/docker/docker-compose.tls-test.yml")

if [[ "${1:-}" == "--build" ]] || ! docker image inspect foundryproxy:local >/dev/null 2>&1; then
  "$ROOT/scripts/compose.sh" build
fi
cleanup() { "${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1 || true; }
trap cleanup EXIT
"${COMPOSE[@]}" up --abort-on-container-exit --exit-code-from check --attach check

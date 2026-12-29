#!/usr/bin/env bash
# Run every test FoundryProxy has, from any folder.
#
#   scripts/test-all.sh               unit tests with coverage, then the Docker tests if Docker is there
#   scripts/test-all.sh --no-docker   only the unit tests (about 1.5 minutes)
#   scripts/test-all.sh --docker-only only the Docker tests (builds the image: several minutes)
#
# Step 1 runs `pytest --cov`: everything except the Docker tests, and it fails if total
#        coverage drops below 95% (pyproject.toml, [tool.coverage.report]).
# Step 2 runs `pytest -m docker`: builds the image and checks it gets healthy, that a new CA in
#        certs/ is installed at start-up, the mitmproxy TLS test and the Python 3.13 TLS run.
#        Skipped, with a note, when Docker isn't installed or not running.
#
# Uses .venv/bin/python when it exists (set it up with: python3.12 -m venv .venv &&
# .venv/bin/pip install -e ".[dev]"), otherwise python3. Exit code: 0 when everything passed.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

unit=1 docker=1
case "${1:-}" in
  "") ;;
  --no-docker) docker=0 ;;
  --docker-only) unit=0 ;;
  -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
  *) echo "test-all.sh: unknown option $1 (try --help)" >&2; exit 2 ;;
esac

PY="$ROOT/.venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3)"
"$PY" -c "import pytest, pytest_cov" 2>/dev/null || {
  echo "test-all.sh: pytest isn't installed for $PY. Run: $PY -m pip install -e \".[dev]\"" >&2
  exit 2
}

status=0
if [[ $unit == 1 ]]; then
  echo "=== 1/2 unit tests with coverage ==="
  "$PY" -m pytest --cov || status=1
fi
if [[ $docker == 1 ]]; then
  echo "=== 2/2 Docker tests ==="
  if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    "$PY" -m pytest -m docker -v || status=1
  else
    echo "Docker isn't available here: Docker tests skipped."
  fi
fi

if [[ $status == 0 ]]; then echo "=== all tests passed ==="; else echo "=== SOME TESTS FAILED (see above) ==="; fi
exit $status

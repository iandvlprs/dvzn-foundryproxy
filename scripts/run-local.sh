#!/usr/bin/env bash
# Run FoundryProxy without Docker on Linux or macOS.
# Only calls scripts/run_local.py, which does the work; see there for the options:
#   scripts/run-local.sh            set up on first use, then start the proxy
#   scripts/run-local.sh --check    (or --doctor, --fetch-certs, --test, --setup)
# Any Python 3 can start it; run_local.py then finds Python 3.12 for the proxy itself.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
for py in python3.12 python3 python; do
  if command -v "$py" >/dev/null 2>&1; then exec "$py" "$DIR/run_local.py" "$@"; fi
done
echo "run-local.sh: Python 3 is not installed. Install Python 3.12 (pyenv, or your package manager) and try again." >&2
exit 2

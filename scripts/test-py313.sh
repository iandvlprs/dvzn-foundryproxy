#!/usr/bin/env bash
# Run the TLS tests under Python 3.13 in Docker.
#
# Python 3.13 turns on VERIFY_X509_STRICT, which rejects many corporate CAs. These tests
# check that TLS_RELAX_X509_STRICT=true fixes that, with a real handshake.
#
#   scripts/test-py313.sh                  # TLS tests (default)
#   scripts/test-py313.sh tests/           # anything else pytest accepts
#
# The project pins Python 3.12, so the package is installed with --ignore-requires-python.
# Your proxy settings (HTTPS_PROXY etc., from the shell or .env) are passed to pip.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="python:3.13-slim-bookworm"
[[ $# -gt 0 ]] || set -- tests/test_tls_strict.py tests/test_tls.py tests/test_proxy.py

env_get() { [[ -f "$ROOT/.env" ]] && grep -E "^[[:space:]]*$1=" "$ROOT/.env" | tail -n1 | cut -d= -f2- | tr -d "\"'" || true; }
args=()
for v in HTTPS_PROXY HTTP_PROXY NO_PROXY; do
  val="${!v:-$(env_get "$v")}"
  [[ -n "$val" ]] && args+=(-e "$v=$val" -e "${v,,}=$val")
done
[[ -d "$ROOT/certs" ]] && args+=(-v "$ROOT/certs:/usr/local/share/ca-certificates/corp:ro")

exec docker run --rm --network host "${args[@]}" -v "$ROOT:/src:ro" "$IMAGE" sh -c '
  set -e
  update-ca-certificates >/dev/null 2>&1 || true
  export PIP_CERT=/etc/ssl/certs/ca-certificates.crt PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore
  mkdir /w && cd /src && tar --exclude=.venv --exclude=__pycache__ --exclude=.git -cf - . | tar -xf - -C /w && cd /w
  pip install -q --ignore-requires-python -e ".[dev]"
  python -m pytest -q -p no:cacheprovider "$@"
' sh "$@"

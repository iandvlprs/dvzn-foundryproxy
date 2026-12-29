#!/usr/bin/env bash
# Run docker compose for FoundryProxy from any folder.
#
#   scripts/compose.sh up -d --build     build and start
#   scripts/compose.sh logs -f           follow the logs
#   scripts/compose.sh down              stop
#
# It runs:  docker compose --project-directory <repo root> -f <repo root>/docker/docker-compose.yml "$@"
# so .env, models.yaml, certs/ and secrets/ are always taken from the repo root.
#
# Before handing over it also:
#   - builds the proxy URLs for the image build from .env: PROXY_USERNAME / PROXY_PASSWORD
#     (or PROXY_PASSWORD_FILE) are URL-encoded into them, and PROXY_APPLY_TO_BUILD=false
#     turns the proxy off for the build (FP_BUILD_* variables, read by the compose file);
#   - sets APP_UID / APP_GID to your user, so the container can use your ~/.azure;
#   - creates ~/.azure if it is missing (otherwise Docker would create it owned by root).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_FILE="$ROOT/docker/docker-compose.yml"
ENV_FILE="$ROOT/.env"

# .env is parsed, never sourced (it may contain anything).
env_get() {
  local key="$1" line val
  [[ -f "$ENV_FILE" ]] || return 0
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=" "$ENV_FILE" | tail -n 1 || true)"
  [[ -n "$line" ]] || return 0
  val="${line#*=}"
  val="${val#"${val%%[![:space:]]*}"}"
  if [[ "$val" == \"*\" ]]; then val="${val:1}"; val="${val%%\"*}"
  elif [[ "$val" == \'*\' ]]; then val="${val:1}"; val="${val%%\'*}"
  else val="${val%%[[:space:]]#*}"; val="${val%"${val##*[![:space:]]}"}"
  fi
  printf '%s' "$val"
}

# Like docker compose: a variable set in your shell wins over .env.
setting() { local key="$1"; if [[ -n "${!key+x}" ]]; then printf '%s' "${!key}"; else env_get "$key"; fi; }

urlencode() {
  local s="$1" out="" c i
  for (( i = 0; i < ${#s}; i++ )); do
    c="${s:i:1}"
    case "$c" in
      [a-zA-Z0-9.~_-]) out+="$c" ;;
      *) out+="$(printf '%%%02X' "'$c")" ;;
    esac
  done
  printf '%s' "$out"
}

# http://host:port + user + password -> http://user:pass@host:port (unless the URL has a login already)
with_login() {
  local url="$1" user="$2" pass="$3" scheme rest
  [[ -n "$url" && -n "$user" ]] || { printf '%s' "$url"; return; }
  if [[ "$url" == *://* ]]; then scheme="${url%%://*}://"; rest="${url#*://}"; else scheme="http://"; rest="$url"; fi
  if [[ "${rest%%/*}" == *@* ]]; then printf '%s' "$url"; return; fi
  printf '%s%s:%s@%s' "$scheme" "$(urlencode "$user")" "$(urlencode "$pass")" "$rest"
}

build_proxy_vars() {
  local apply user pass pf
  apply="$(setting PROXY_APPLY_TO_BUILD)"
  case "${apply,,}" in
    false|0|no|off)
      export FP_BUILD_HTTP_PROXY="" FP_BUILD_HTTPS_PROXY="" FP_BUILD_NO_PROXY=""
      return ;;
  esac
  user="$(setting PROXY_USERNAME)"
  pass="$(setting PROXY_PASSWORD)"
  if [[ -z "$pass" ]]; then
    pf="$(setting PROXY_PASSWORD_FILE)"
    if [[ -n "$pf" ]]; then
      # /secrets/... is the path inside the container; on this machine it's ./secrets/...
      if [[ "$pf" == /secrets/* && ! -r "$pf" ]]; then pf="$ROOT$pf"
      elif [[ "$pf" != /* ]]; then pf="$ROOT/$pf"
      fi
      [[ -r "$pf" ]] || { echo "compose.sh: PROXY_PASSWORD_FILE $pf can't be read" >&2; exit 2; }
      pass="$(tr -d '\r\n' < "$pf")"
    fi
  fi
  export FP_BUILD_HTTP_PROXY FP_BUILD_HTTPS_PROXY FP_BUILD_NO_PROXY
  FP_BUILD_HTTP_PROXY="$(with_login "$(setting HTTP_PROXY)" "$user" "$pass")"
  FP_BUILD_HTTPS_PROXY="$(with_login "$(setting HTTPS_PROXY)" "$user" "$pass")"
  FP_BUILD_NO_PROXY="$(setting NO_PROXY)"
}

command -v docker >/dev/null 2>&1 || { echo "compose.sh: docker is not installed" >&2; exit 1; }
docker compose version >/dev/null 2>&1 || {
  echo "compose.sh: 'docker compose' (Compose v2) is not available. Install the docker-compose-plugin package." >&2
  exit 1
}

if [[ ! -f "$ENV_FILE" ]]; then
  echo "compose.sh: $ENV_FILE is missing. Copy env.example to .env and fill it in." >&2
  exit 2
fi
if [[ ! -f "$ROOT/models.yaml" ]]; then
  echo "compose.sh: $ROOT/models.yaml is missing. Copy models.example.yaml to models.yaml and edit it." >&2
  exit 2
fi

# root (uid 0) would clash with the image's own root user: fall back to 1000
uid="$(id -u)"; gid="$(id -g)"; [[ "$uid" == 0 ]] && uid=1000 gid=1000
export APP_UID="${APP_UID:-$uid}" APP_GID="${APP_GID:-$gid}"
mkdir -p "$HOME/.azure"
build_proxy_vars

exec docker compose --project-directory "$ROOT" -f "$COMPOSE_FILE" "$@"

#!/usr/bin/env bash
# =============================================================================
# fetch-corp-certs.sh: save your company's TLS-interception CA certificates
# into certs/ so the FoundryProxy image (and pip/apt during the build) trust them.
#
# Run it on your Linux host, from anywhere, before building the image:
#
#     scripts/fetch-corp-certs.sh                 # check the usual hosts
#     scripts/fetch-corp-certs.sh --dry-run       # just show what it would do
#     scripts/fetch-corp-certs.sh --from-system --match "Example Corp"
#
# What it does (network method, the default):
#   1. Connects to each host with `openssl s_client` (through your proxy if set)
#      and looks at the certificate chain your network presents.
#   2. If that chain is signed by a normal public CA, nothing is intercepted:
#      it says "no interception detected" and saves nothing.
#   3. Otherwise it keeps only the CA certificates (not the website's own
#      certificate), adds the self-signed root from /etc/ssl/certs if the server
#      left it out, and writes them to certs/<name>.crt.
#
# Exit codes: 0 OK, 1 network/openssl error, 2 bad arguments.
# =============================================================================
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"

DEFAULT_HOSTS=(login.microsoftonline.com:443 management.azure.com:443 pypi.org:443 packages.microsoft.com:443)

HOSTS=()
PROXY_ARG=""
OUT_DIR="$REPO_ROOT/certs"
ENV_FILE="$REPO_ROOT/.env"
FROM_SYSTEM=0
MATCH=""
DRY_RUN=0
FORCE=0
SYSTEM_STORE="/etc/ssl/certs"
PUBLIC_BUNDLE=""
CONNECT_TIMEOUT=15

usage() {
  cat <<'EOF'
Usage: scripts/fetch-corp-certs.sh [options]

Options:
  --host HOST[:PORT]    Host to check (repeatable). Default: login.microsoftonline.com,
                        management.azure.com, pypi.org, packages.microsoft.com and the
                        FOUNDRY_DEFAULT_ENDPOINT host from .env
  --proxy URL           Proxy to connect through, e.g. http://user:pass@proxy:8080.
                        Default: HTTPS_PROXY from your shell, then from .env
  --out DIR             Where to write certificates (default: <repo>/certs)
  --env-file FILE       .env to read proxy/endpoint settings from (default: <repo>/.env)
  --from-system         Copy CAs from this machine's trust store instead of the network
  --match PATTERN       With --from-system: only CAs whose subject matches PATTERN
                        (case-insensitive extended regex, e.g. "Example Corp")
  --system-store DIR    Trust store folder to search (default: /etc/ssl/certs)
  --public-bundle FILE  Bundle of public CAs used to detect "no interception"
                        (default: Python certifi, else /usr/share/ca-certificates/mozilla)
  --timeout SECONDS     Connection timeout per host (default: 15)
  --dry-run             Show what would be written, write nothing
  --force               Overwrite existing files with different content
  -h, --help            Show this help
EOF
}

die_usage() { echo "error: $*" >&2; echo "Run with --help for usage." >&2; exit 2; }
info() { echo "$*" >&2; }
warn() { echo "WARNING: $*" >&2; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --host) [[ $# -ge 2 && -n "$2" ]] || die_usage "--host needs a value"; HOSTS+=("$2"); shift 2 ;;
    --proxy) [[ $# -ge 2 ]] || die_usage "--proxy needs a value"; PROXY_ARG="$2"; shift 2 ;;
    --out) [[ $# -ge 2 && -n "$2" ]] || die_usage "--out needs a value"; OUT_DIR="$2"; shift 2 ;;
    --env-file) [[ $# -ge 2 ]] || die_usage "--env-file needs a value"; ENV_FILE="$2"; shift 2 ;;
    --from-system) FROM_SYSTEM=1; shift ;;
    --match) [[ $# -ge 2 && -n "$2" ]] || die_usage "--match needs a value"; MATCH="$2"; shift 2 ;;
    --system-store) [[ $# -ge 2 && -n "$2" ]] || die_usage "--system-store needs a value"; SYSTEM_STORE="$2"; shift 2 ;;
    --public-bundle) [[ $# -ge 2 && -n "$2" ]] || die_usage "--public-bundle needs a value"; PUBLIC_BUNDLE="$2"; shift 2 ;;
    --timeout) [[ $# -ge 2 && "$2" =~ ^[0-9]+$ ]] || die_usage "--timeout needs a number"; CONNECT_TIMEOUT="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --force) FORCE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die_usage "unknown option: $1" ;;
  esac
done

if [[ $FROM_SYSTEM -eq 1 && -z "$MATCH" ]]; then
  die_usage "--from-system needs --match PATTERN (for example: --match \"Example Corp\")"
fi
if [[ $FROM_SYSTEM -eq 1 && ${#HOSTS[@]} -gt 0 ]]; then
  die_usage "--host and --from-system can't be used together"
fi
command -v openssl >/dev/null 2>&1 || { echo "error: openssl is not installed (try: sudo apt install openssl)" >&2; exit 1; }

# ---------------------------------------------------------------------------
# .env reading: parsed, never sourced (it may contain anything)
# ---------------------------------------------------------------------------
env_get() {
  local key="$1" line val
  [[ -f "$ENV_FILE" ]] || return 0
  line="$(grep -E "^[[:space:]]*(export[[:space:]]+)?${key}[[:space:]]*=" "$ENV_FILE" | tail -n 1 || true)"
  [[ -n "$line" ]] || return 0
  val="${line#*=}"
  val="${val#"${val%%[![:space:]]*}"}"   # trim leading space
  if [[ "$val" == \"*\" ]]; then val="${val:1}"; val="${val%%\"*}"
  elif [[ "$val" == \'*\' ]]; then val="${val:1}"; val="${val%%\'*}"
  else val="${val%%[[:space:]]#*}"; val="${val%"${val##*[![:space:]]}"}"
  fi
  printf '%s' "$val"
}

urldecode() { local s="${1//+/ }"; printf '%b' "${s//%/\\x}"; }

# ---------------------------------------------------------------------------
# Proxy settings: --proxy > shell HTTPS_PROXY/https_proxy > .env
# ---------------------------------------------------------------------------
PROXY_URL="$PROXY_ARG"
[[ -n "$PROXY_URL" ]] || PROXY_URL="${HTTPS_PROXY:-${https_proxy:-}}"
[[ -n "$PROXY_URL" ]] || PROXY_URL="$(env_get HTTPS_PROXY)"
NO_PROXY_LIST="${NO_PROXY:-${no_proxy:-$(env_get NO_PROXY)}}"
PROXY_USER="${PROXY_USERNAME:-$(env_get PROXY_USERNAME)}"
PROXY_PASS="${PROXY_PASSWORD:-$(env_get PROXY_PASSWORD)}"
if [[ -z "$PROXY_PASS" ]]; then
  pf="${PROXY_PASSWORD_FILE:-$(env_get PROXY_PASSWORD_FILE)}"
  [[ -n "$pf" && -r "$pf" ]] && PROXY_PASS="$(tr -d '\r\n' < "$pf")"
fi

PROXY_HOSTPORT=""
if [[ -n "$PROXY_URL" ]]; then
  [[ "$PROXY_URL" == *"://"* ]] || die_usage "proxy URL '$PROXY_URL' has no scheme (write http://host:port)"
  rest="${PROXY_URL#*://}"
  rest="${rest%%/*}"
  if [[ "$rest" == *@* ]]; then
    userinfo="${rest%@*}"; rest="${rest##*@}"
    if [[ -z "$PROXY_USER" ]]; then
      PROXY_USER="$(urldecode "${userinfo%%:*}")"
      [[ "$userinfo" == *:* ]] && PROXY_PASS="$(urldecode "${userinfo#*:}")"
    fi
  fi
  [[ "$rest" == *:* ]] || rest="$rest:80"
  PROXY_HOSTPORT="$rest"
fi

OPENSSL_MAJOR="$(openssl version | awk '{print $2}' | cut -d. -f1)"
if [[ -n "$PROXY_USER" && "${OPENSSL_MAJOR:-0}" -lt 3 ]]; then
  warn "your openssl ($(openssl version)) can't log in to a proxy (needs OpenSSL 3). Trying without a login."
fi

no_proxy_matches() {  # host -> 0 if NO_PROXY says go direct
  local host="${1,,}" entry
  IFS=', ' read -r -a entries <<< "$NO_PROXY_LIST"
  for entry in "${entries[@]}"; do
    entry="${entry,,}"; entry="${entry#\*}"; entry="${entry#.}"
    [[ -z "$entry" ]] && continue
    [[ "$entry" == "*" ]] && return 0
    [[ "$host" == "$entry" || "$host" == *".$entry" ]] && return 0
  done
  return 1
}

mask() { [[ -n "$PROXY_USER" ]] && echo "$PROXY_USER:****@$PROXY_HOSTPORT" || echo "$PROXY_HOSTPORT"; }

# ---------------------------------------------------------------------------
# Public CA bundle, used only to recognise "not intercepted"
# ---------------------------------------------------------------------------
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

find_public_bundle() {
  if [[ -n "$PUBLIC_BUNDLE" ]]; then
    [[ -r "$PUBLIC_BUNDLE" ]] || die_usage "--public-bundle $PUBLIC_BUNDLE is not readable"
    echo "$PUBLIC_BUNDLE"; return
  fi
  local py c
  for py in python3 python; do
    c="$("$py" -c 'import certifi; print(certifi.where())' 2>/dev/null || true)"
    if [[ -n "$c" && -r "$c" ]]; then echo "$c"; return; fi
  done
  if compgen -G "/usr/share/ca-certificates/mozilla/*.crt" >/dev/null; then
    cat /usr/share/ca-certificates/mozilla/*.crt > "$WORK/mozilla.pem"
    echo "$WORK/mozilla.pem"; return
  fi
  echo ""
}

# ---------------------------------------------------------------------------
# Certificate helpers
# ---------------------------------------------------------------------------
cert_is_ca() { openssl x509 -noout -ext basicConstraints -in "$1" 2>/dev/null | grep -q "CA:TRUE"; }
cert_field_cn() {  # file subject|issuer
  local line
  line="$(openssl x509 -noout "-$2" -nameopt RFC2253 -in "$1" 2>/dev/null)"
  line="${line#*=}"
  if [[ "$line" =~ (^|,)CN=([^,]*) ]]; then echo "${BASH_REMATCH[2]}"
  elif [[ "$line" =~ (^|,)O=([^,]*) ]]; then echo "${BASH_REMATCH[2]}"
  else echo "${line:-unknown}"; fi
}
cert_fp() { openssl x509 -noout -fingerprint -sha256 -in "$1" | sed 's/.*=//; s/://g' | tr 'A-F' 'a-f'; }
cert_end() { openssl x509 -noout -enddate -in "$1" | sed 's/notAfter=//'; }
cert_self_signed() {
  [[ "$(openssl x509 -noout -subject -nameopt RFC2253 -in "$1" | sed 's/^subject=//')" == \
     "$(openssl x509 -noout -issuer -nameopt RFC2253 -in "$1" | sed 's/^issuer=//')" ]]
}
sanitize() { local s="${1,,}"; s="$(printf '%s' "$s" | tr -c 'a-z0-9' '-' | sed 's/--*/-/g; s/^-//; s/-$//')"; echo "${s:-ca}"; }

split_pem() {  # file outprefix -> writes outprefix-N.pem, prints count
  awk -v p="$2" '
    /-----BEGIN CERTIFICATE-----/ { n++; f = sprintf("%s-%02d.pem", p, n); inblk = 1 }
    inblk { print > f }
    /-----END CERTIFICATE-----/ { inblk = 0; close(f) }
    END { print n + 0 }' "$1"
}

find_issuer_in_store() {  # cert -> path of issuer cert in SYSTEM_STORE, or nothing
  local cert="$1" h cand issuer
  issuer="$(openssl x509 -noout -issuer -nameopt RFC2253 -in "$cert" | sed 's/^issuer=//')"
  h="$(openssl x509 -noout -issuer_hash -in "$cert")"
  for cand in "$SYSTEM_STORE/$h".*; do
    [[ -e "$cand" ]] || continue
    if [[ "$(openssl x509 -noout -subject -nameopt RFC2253 -in "$cand" 2>/dev/null | sed 's/^subject=//')" == "$issuer" ]]; then
      echo "$cand"; return
    fi
  done
  # Store without hash links: slow path
  for cand in "$SYSTEM_STORE"/*.pem "$SYSTEM_STORE"/*.crt; do
    [[ -f "$cand" ]] || continue
    if [[ "$(openssl x509 -noout -subject -nameopt RFC2253 -in "$cand" 2>/dev/null | sed 's/^subject=//')" == "$issuer" ]]; then
      echo "$cand"; return
    fi
  done
}

# Candidates collected from all hosts: CAND_FILES[i], CAND_SRC[i]
CAND_FILES=()
CAND_SRC=()
add_candidate() { CAND_FILES+=("$1"); CAND_SRC+=("$2"); }

ERRORS=0
INTERCEPTED=0
CLEAN_HOSTS=()

fetch_host() {
  local target="$1" host port idx=${#CAND_FILES[@]} out err n i top root last
  host="${target%:*}"; port="${target##*:}"
  [[ "$target" == *:* ]] || { host="$target"; port=443; }
  local -a args=(s_client -connect "$host:$port" -servername "$host" -showcerts)
  local via="direct"
  if [[ -n "$PROXY_HOSTPORT" ]] && ! no_proxy_matches "$host"; then
    args+=(-proxy "$PROXY_HOSTPORT")
    via="via proxy $(mask)"
    if [[ -n "$PROXY_USER" && "${OPENSSL_MAJOR:-0}" -ge 3 ]]; then
      args+=(-proxy_user "$PROXY_USER")
      export FP_PROXY_PASS="$PROXY_PASS"
      args+=(-proxy_pass env:FP_PROXY_PASS)
    fi
  fi
  out="$WORK/host-$idx.out"; err="$WORK/host-$idx.err"
  info "Checking $host:$port ($via) ..."
  local -a runner=()
  command -v timeout >/dev/null 2>&1 && runner=(timeout "$CONNECT_TIMEOUT")
  if ! "${runner[@]}" openssl "${args[@]}" </dev/null >"$out" 2>"$err"; then
    : # s_client often exits non-zero after printing the chain; judge by output below
  fi
  n="$(split_pem "$out" "$WORK/chain-$idx")"
  if [[ "$n" -eq 0 ]]; then
    ERRORS=$((ERRORS + 1))
    local reason
    reason="$(grep -m1 -iE 'error|refused|denied|407|timed out|unable|failure' "$err" "$out" 2>/dev/null | sed 's/^[^:]*://' || true)"
    if grep -q "407" "$err" "$out" 2>/dev/null; then
      reason="proxy asked for a login (HTTP 407): set PROXY_USERNAME/PROXY_PASSWORD"
    fi
    warn "could not get a certificate chain from $host:$port: ${reason:-no response (timeout?)}"
    return 0
  fi

  # Is this chain trusted by the public CAs? Then nothing is intercepted.
  if [[ -n "$PUBLIC" ]]; then
    local untrusted="$WORK/untrusted-$idx.pem"
    : > "$untrusted"
    for ((i = 2; i <= n; i++)); do cat "$(printf '%s-%02d.pem' "$WORK/chain-$idx" "$i")" >> "$untrusted"; done
    # Only the public bundle: don't let the machine's own store (which may hold the corp CA) count.
    local -a vargs=(verify -no-CApath -CAfile "$PUBLIC")
    [[ "${OPENSSL_MAJOR:-0}" -ge 3 ]] && vargs+=(-no-CAstore)
    [[ -s "$untrusted" ]] && vargs+=(-untrusted "$untrusted")
    if openssl "${vargs[@]}" "$(printf '%s-%02d.pem' "$WORK/chain-$idx" 1)" >/dev/null 2>&1; then
      info "  no interception detected for $host (chain is signed by a public CA)"
      CLEAN_HOSTS+=("$host")
      return 0
    fi
  fi
  INTERCEPTED=$((INTERCEPTED + 1))
  info "  chain for $host is NOT signed by a public CA: corporate interception (or a private CA)"

  last=""
  for ((i = 1; i <= n; i++)); do
    local f
    f="$(printf '%s-%02d.pem' "$WORK/chain-$idx" "$i")"
    last="$f"
    if cert_is_ca "$f"; then add_candidate "$f" "$host"; fi
  done
  # Add the self-signed root if the server didn't send it
  top="$last"
  if ! cert_self_signed "$top"; then
    root="$(find_issuer_in_store "$top")"
    if [[ -n "$root" ]]; then
      cp "$root" "$WORK/root-$idx.pem"
      add_candidate "$WORK/root-$idx.pem" "$host (root from $SYSTEM_STORE)"
    else
      warn "the root CA that signed '$(cert_field_cn "$top" issuer)' was not sent by the server and is not in $SYSTEM_STORE."
      warn "Export it from your browser (padlock > certificate > top of the chain > export as PEM) into $OUT_DIR/."
    fi
  fi
}

from_system() {
  local f idx=0
  shopt -s nullglob
  local -a files=("$SYSTEM_STORE"/*.pem "$SYSTEM_STORE"/*.crt)
  [[ -d /usr/local/share/ca-certificates ]] && files+=(/usr/local/share/ca-certificates/*.crt /usr/local/share/ca-certificates/*/*.crt)
  shopt -u nullglob
  for f in "${files[@]}"; do
    [[ -f "$f" ]] || continue
    local subj
    subj="$(openssl x509 -noout -subject -nameopt RFC2253 -in "$f" 2>/dev/null || true)"
    [[ -n "$subj" ]] || continue
    if grep -qiE -- "$MATCH" <<< "$subj" && cert_is_ca "$f"; then
      idx=$((idx + 1))
      openssl x509 -in "$f" -out "$WORK/sys-$idx.pem" 2>/dev/null || continue
      add_candidate "$WORK/sys-$idx.pem" "system: $f"
    fi
  done
  if [[ $idx -eq 0 ]]; then
    warn "no CA certificate in $SYSTEM_STORE has a subject matching '$MATCH'"
  fi
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
PUBLIC=""
if [[ $FROM_SYSTEM -eq 1 ]]; then
  info "Looking for CAs matching '$MATCH' in $SYSTEM_STORE ..."
  from_system
else
  if [[ ${#HOSTS[@]} -eq 0 ]]; then
    HOSTS=("${DEFAULT_HOSTS[@]}")
    ep="${FOUNDRY_DEFAULT_ENDPOINT:-$(env_get FOUNDRY_DEFAULT_ENDPOINT)}"
    if [[ -n "$ep" ]]; then
      eph="${ep#*://}"; eph="${eph%%/*}"
      [[ "$eph" == *:* ]] || eph="$eph:443"
      HOSTS+=("$eph")
    fi
  fi
  PUBLIC="$(find_public_bundle)"
  if [[ -z "$PUBLIC" ]]; then
    warn "no public CA bundle found (install python3-certifi or pass --public-bundle FILE);"
    warn "every CA in every chain will be treated as corporate."
  fi
  for h in "${HOSTS[@]}"; do fetch_host "$h"; done
fi

# De-duplicate and write
declare -A SEEN_FP=()
declare -A SEEN_NAME=()
ROWS=()
WRITTEN=0
SOON=0
[[ $DRY_RUN -eq 1 ]] || mkdir -p "$OUT_DIR"
for ((i = 0; i < ${#CAND_FILES[@]}; i++)); do
  f="${CAND_FILES[$i]}"
  fp="$(cert_fp "$f")"
  [[ -n "${SEEN_FP[$fp]:-}" ]] && continue
  SEEN_FP[$fp]=1
  cn="$(cert_field_cn "$f" subject)"
  icn="$(cert_field_cn "$f" issuer)"
  name="$(sanitize "$cn")"
  if [[ -n "${SEEN_NAME[$name]:-}" ]]; then name="$name-${fp:0:8}"; fi
  SEEN_NAME[$name]=1
  dest="$OUT_DIR/$name.crt"
  status="new"
  if [[ -f "$dest" ]]; then
    if [[ "$(cert_fp "$dest" 2>/dev/null || true)" == "$fp" ]]; then
      status="unchanged"
    elif [[ $FORCE -eq 1 ]]; then
      status="replaced"
    else
      status="SKIPPED (exists, use --force)"
    fi
  fi
  if [[ $DRY_RUN -eq 1 && "$status" != unchanged && "$status" != SKIPPED* ]]; then status="would write ($status)"; fi
  if [[ $DRY_RUN -eq 0 && ( "$status" == new || "$status" == replaced ) ]]; then
    openssl x509 -in "$f" -out "$dest"
    WRITTEN=$((WRITTEN + 1))
  fi
  expiry="$(cert_end "$f")"
  if ! openssl x509 -noout -checkend $((30 * 24 * 3600)) -in "$f" >/dev/null 2>&1; then
    SOON=$((SOON + 1))
    warn "'$cn' expires within 30 days ($expiry)"
  fi
  ROWS+=("$status|$cn|$icn|$expiry|${fp:0:16}|${CAND_SRC[$i]}|$name.crt")
done

echo
if [[ ${#ROWS[@]} -gt 0 ]]; then
  {
    echo "STATUS|SUBJECT|ISSUER|EXPIRES|SHA256 (first 16)|FROM|FILE"
    printf '%s\n' "${ROWS[@]}"
  } | awk -F'|' '
      { for (i = 1; i <= NF; i++) { cell[NR, i] = $i; if (length($i) > w[i]) w[i] = length($i) } if (NF > nf) nf = NF }
      END { for (r = 1; r <= NR; r++) { line = ""; for (i = 1; i <= nf; i++) line = line sprintf("%-" w[i] "s  ", cell[r, i]); sub(/ +$/, "", line); print line } }'

  echo
fi

if [[ $FROM_SYSTEM -eq 0 && $INTERCEPTED -eq 0 && $ERRORS -eq 0 ]]; then
  echo "No interception detected: your network shows the real public certificates."
  echo "certs/ can stay empty."
elif [[ $DRY_RUN -eq 1 ]]; then
  echo "Dry run: nothing written. Run again without --dry-run to save to $OUT_DIR"
else
  echo "Wrote $WRITTEN new certificate(s) to $OUT_DIR"
  [[ $WRITTEN -gt 0 ]] && echo "Next: rebuild the image (scripts/compose.sh up -d --build)."
fi
[[ ${#CLEAN_HOSTS[@]} -gt 0 && $INTERCEPTED -gt 0 ]] && echo "Not intercepted: ${CLEAN_HOSTS[*]}"

if [[ $ERRORS -gt 0 ]]; then
  echo "$ERRORS host(s) could not be checked; see the warnings above." >&2
  exit 1
fi
exit 0

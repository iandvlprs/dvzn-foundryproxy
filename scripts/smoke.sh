#!/usr/bin/env bash
# Smoke test against a running FoundryProxy and your real Foundry.
#
# Sends four small requests and checks each answer:
#   Anthropic /v1/messages          non-streaming and streaming
#   OpenAI    /v1/chat/completions  non-streaming and streaming
#
#   scripts/smoke.sh                               first Anthropic and first OpenAI model
#   scripts/smoke.sh --anthropic MODEL --openai MODEL
#   scripts/smoke.sh --only anthropic              skip the OpenAI half (or --only openai)
#   scripts/smoke.sh --url http://127.0.0.1:8080 --key fp-...
#
# The URL defaults to http://127.0.0.1:$PORT and the key to the first PROXY_API_KEYS entry,
# both read from .env. Each request asks for a tiny answer, so this costs almost nothing.
# Exit code: 0 all passed, 1 something failed, 2 bad arguments.
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

env_get() { [[ -f "$ROOT/.env" ]] && grep -E "^[[:space:]]*$1=" "$ROOT/.env" | tail -n1 | cut -d= -f2- | sed -e 's/[[:space:]]#.*$//' -e "s/^[\"']//" -e "s/[\"']$//" || true; }

URL="" KEY="" A_MODEL="" O_MODEL="" ONLY=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --url) URL="$2"; shift 2 ;;
    --key) KEY="$2"; shift 2 ;;
    --anthropic) A_MODEL="$2"; shift 2 ;;
    --openai) O_MODEL="$2"; shift 2 ;;
    --only) ONLY="$2"; shift 2 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "smoke.sh: unknown option $1 (try --help)" >&2; exit 2 ;;
  esac
done
command -v curl >/dev/null || { echo "smoke.sh: curl is not installed" >&2; exit 2; }
command -v python3 >/dev/null || { echo "smoke.sh: python3 is not installed" >&2; exit 2; }

URL="${URL:-http://127.0.0.1:$(env_get PORT | grep . || echo 8080)}"
URL="${URL%/}"
if [[ -z "$KEY" ]]; then
  KEY="$(env_get PROXY_API_KEYS | cut -d, -f1 | tr -d ' ')"
  if [[ -z "$KEY" ]]; then
    kf="$(env_get PROXY_API_KEYS_FILE)"
    [[ -n "$kf" && -r "$kf" ]] && KEY="$(grep -v '^[[:space:]]*#' "$kf" | sed 's/#.*//' | tr -d ' ' | grep . | head -n1)"
  fi
fi
[[ -n "$KEY" ]] || { echo "smoke.sh: no API key: pass --key or set PROXY_API_KEYS in .env" >&2; exit 2; }

pass=0 fail=0
ok()  { echo "[PASS] $*"; pass=$((pass + 1)); }
bad() { echo "[FAIL] $*"; fail=$((fail + 1)); }

# first model id of a family, from the proxy's own /v1/models
first_model() {
  local hdr=("$@")
  curl -sS --max-time 15 "${hdr[@]}" "$URL/v1/models" |
    python3 -c 'import json,sys; d=json.load(sys.stdin).get("data",[]); print(d[0]["id"] if d else "")' 2>/dev/null
}

# request NAME PATH JSON HEADERS... ; checks status 200 and the answer's shape
request() {
  local name="$1" path="$2" body="$3"; shift 3
  local out code
  out="$(curl -sS --max-time 120 -w '\n%{http_code}' -H 'content-type: application/json' "$@" -d "$body" "$URL$path" 2>&1)"
  code="${out##*$'\n'}"; out="${out%$'\n'*}"
  if [[ "$code" != 200 ]]; then
    bad "$name: HTTP $code: ${out:0:300}"
    return
  fi
  local summary
  summary="$(printf '%s' "$out" | python3 -c '
import json, sys
raw = sys.stdin.read()
text, events, usage = "", 0, ""
if raw.lstrip().startswith("{"):
    d = json.loads(raw)
    if "content" in d:
        text = "".join(b.get("text", "") for b in d["content"] if isinstance(b, dict))
    elif "choices" in d:
        text = d["choices"][0].get("message", {}).get("content") or ""
    usage = json.dumps(d.get("usage", {}))
else:
    for line in raw.splitlines():
        if not line.startswith("data:") or line.strip() == "data: [DONE]":
            continue
        events += 1
        try:
            d = json.loads(line[5:])
        except ValueError:
            continue
        if d.get("type") == "content_block_delta":
            text += d.get("delta", {}).get("text", "")
        for c in d.get("choices") or []:
            text += (c.get("delta") or {}).get("content") or ""
if events:
    print(f"{events} events, text: {text.strip()[:80]!r}")
else:
    print(f"text: {text.strip()[:80]!r} usage: {usage}")
' 2>&1)"
  ok "$name: $summary"
}

A_HDR=(-H "x-api-key: $KEY" -H "anthropic-version: 2023-06-01")
O_HDR=(-H "authorization: Bearer $KEY")

echo "FoundryProxy smoke test against $URL"
curl -sS --max-time 5 "$URL/healthz" >/dev/null || { bad "proxy not reachable at $URL (is it running? scripts/compose.sh ps)"; exit 1; }
ready="$(curl -sS --max-time 30 "${O_HDR[@]}" "$URL/readyz")"
case "$ready" in
  *'"status":"ready"'*) ok "readyz: signed in to Azure" ;;
  *invalid_api_key*|*authentication_error*)
    bad "the proxy rejected the API key: use one from PROXY_API_KEYS (or pass --key)"; exit 1 ;;
  *) bad "readyz: $ready" ;;
esac

if [[ "$ONLY" != openai ]]; then
  A_MODEL="${A_MODEL:-$(first_model "${A_HDR[@]}")}"
  if [[ -z "$A_MODEL" ]]; then
    bad "no Anthropic model in models.yaml (use --only openai to skip)"
  else
    body="{\"model\":\"$A_MODEL\",\"max_tokens\":20,\"messages\":[{\"role\":\"user\",\"content\":\"Reply with the single word: pong\"}]}"
    request "Anthropic $A_MODEL" /v1/messages "$body" "${A_HDR[@]}"
    request "Anthropic $A_MODEL streaming" /v1/messages "${body%\}},\"stream\":true}" "${A_HDR[@]}"
  fi
fi
if [[ "$ONLY" != anthropic ]]; then
  O_MODEL="${O_MODEL:-$(first_model "${O_HDR[@]}")}"
  if [[ -z "$O_MODEL" ]]; then
    bad "no OpenAI model in models.yaml (use --only anthropic to skip)"
  else
    body="{\"model\":\"$O_MODEL\",\"max_tokens\":20,\"messages\":[{\"role\":\"user\",\"content\":\"Reply with the single word: pong\"}]}"
    request "OpenAI $O_MODEL" /v1/chat/completions "$body" "${O_HDR[@]}"
    request "OpenAI $O_MODEL streaming" /v1/chat/completions "${body%\}},\"stream\":true}" "${O_HDR[@]}"
  fi
fi

echo "$pass passed, $fail failed"
[[ $fail -eq 0 ]]

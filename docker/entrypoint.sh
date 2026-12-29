#!/bin/sh
# FoundryProxy container entrypoint.
#
# 1. If the certificates in the mounted /certs folder differ from the ones installed,
#    install them and rerun update-ca-certificates (so a new corporate CA needs no rebuild).
# 2. Make sure the device-code cache volume belongs to the app user.
# 3. Drop root and run the command (default: `foundryproxy`, which serves on 0.0.0.0:8080).
set -eu

APP_USER=app
CERTS_DIR="${EXTRA_CA_DIR:-/certs}"   # where compose mounts ./certs
RUNTIME_CA_DIR=/usr/local/share/ca-certificates/runtime
STAMP=/var/lib/foundryproxy/certs.sha256

certs_hash() {
    (cd "$1" && find . -maxdepth 1 -type f -name '*.crt' | sort | xargs -r sha256sum) | sha256sum | cut -d' ' -f1
}

if [ "$(id -u)" = "0" ]; then
    if [ -d "$CERTS_DIR" ]; then
        new="$(certs_hash "$CERTS_DIR")"
        old="$(cat "$STAMP" 2>/dev/null || true)"
        if [ "$new" != "$old" ]; then
            echo "entrypoint: $CERTS_DIR changed, updating the trusted CA certificates"
            rm -rf "$RUNTIME_CA_DIR"
            mkdir -p "$RUNTIME_CA_DIR"
            find "$CERTS_DIR" -maxdepth 1 -type f -name '*.crt' -exec cp {} "$RUNTIME_CA_DIR/" \;
            update-ca-certificates --fresh >/dev/null
            echo "$new" > "$STAMP"
        fi
    fi
    chown "$APP_USER:$APP_USER" /data/msal-cache 2>/dev/null || true
    export HOME=/home/app USER="$APP_USER" LOGNAME="$APP_USER"
    exec setpriv --reuid="$APP_USER" --regid="$APP_USER" --init-groups -- "$@"
fi

# Started as a non-root user (e.g. `user:` in compose): certificates can't be updated here.
echo "entrypoint: running as uid $(id -u); skipping the $CERTS_DIR check (needs root)" >&2
exec "$@"

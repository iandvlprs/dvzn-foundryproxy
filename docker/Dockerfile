# FoundryProxy image.
#
# Build context is the REPO ROOT, not this folder. Use the wrapper:
#     scripts/compose.sh build
# or by hand, from the repo root:
#     docker build -f docker/Dockerfile .
# The file list sent to the build is limited by docker/Dockerfile.dockerignore.
#
# Corporate networks:
#   - Corporate CA certificates in certs/*.crt are trusted BEFORE anything is downloaded.
#   - Proxy settings arrive as Docker's predefined build args (HTTP_PROXY, HTTPS_PROXY,
#     NO_PROXY and their lowercase forms). They are deliberately NOT declared with ARG:
#     Docker then keeps them out of `docker history` and the image config, so proxy
#     passwords never end up in the image.

FROM python:3.12-slim-bookworm

# --- 1. Corporate CA certificates, before any apt or pip step -------------------------------
# certs/ may be empty (no interception): then only the public CAs are trusted.
COPY certs/ /tmp/build-certs/
RUN set -eu; \
    mkdir -p /usr/local/share/ca-certificates/corp /var/lib/foundryproxy; \
    find /tmp/build-certs -maxdepth 1 -type f -name '*.crt' -exec cp {} /usr/local/share/ca-certificates/corp/ \; ; \
    update-ca-certificates; \
    # Remember what was installed, so the entrypoint only reruns update-ca-certificates
    # when the mounted /certs folder differs.
    (cd /tmp/build-certs && find . -maxdepth 1 -type f -name '*.crt' | sort | xargs -r sha256sum) \
        | sha256sum | cut -d' ' -f1 > /var/lib/foundryproxy/certs.sha256; \
    rm -rf /tmp/build-certs

# --- 2. Every tool uses the system CA bundle -------------------------------------------
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    PIP_CERT=/etc/ssl/certs/ca-certificates.crt \
    CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# --- 3. apt packages and the Azure CLI (Microsoft's apt repo) ----------------------------------
# The apt proxy file is written only when a proxy is set, and removed again in the SAME step,
# so no image layer ever contains it. Python (Microsoft key download) and pip read the proxy
# variables directly. Debian's mirrors are switched to HTTPS, which also works through
# proxies that only allow CONNECT, and is checked against the corporate CA from step 1.
RUN set -eu; \
    sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources; \
    proxy_conf=/etc/apt/apt.conf.d/95proxy; \
    hp="${http_proxy:-${HTTP_PROXY:-}}"; sp="${https_proxy:-${HTTPS_PROXY:-}}"; \
    if [ -n "$hp" ]; then echo "Acquire::http::Proxy \"$hp\";" >> "$proxy_conf"; fi; \
    if [ -n "$sp" ]; then echo "Acquire::https::Proxy \"$sp\";" >> "$proxy_conf"; fi; \
    install -d -m 0755 /etc/apt/keyrings; \
    # Microsoft's signing key, fetched with Python (honours the proxy variables and the CA
    # bundle above; no curl/gnupg needed: apt reads ASCII-armoured .asc keys directly).
    python -c "import urllib.request as u; open('/etc/apt/keyrings/microsoft.asc','wb').write(u.urlopen('https://packages.microsoft.com/keys/microsoft.asc', timeout=60).read())"; \
    chmod 0644 /etc/apt/keyrings/microsoft.asc; \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/microsoft.asc] https://packages.microsoft.com/repos/azure-cli/ bookworm main" \
        > /etc/apt/sources.list.d/azure-cli.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends azure-cli; \
    rm -f "$proxy_conf"; \
    rm -rf /var/lib/apt/lists/*; \
    az version --output none

# --- 4. Non-root user (match your host user so ~/.azure stays yours) ---------------------------
ARG APP_UID=1000
ARG APP_GID=1000
RUN set -eu; \
    groupadd --gid "$APP_GID" app; \
    useradd --uid "$APP_UID" --gid app --create-home --home-dir /home/app --shell /bin/bash app; \
    install -d -o app -g app /home/app/.azure /data/msal-cache /config

# --- 5. The app ---------------------------------------------------------------------------------
WORKDIR /opt/foundryproxy
COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN pip install . && rm -rf build src/*.egg-info

COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

# Inside the container the server listens on all interfaces; compose publishes it on
# 127.0.0.1 only (BIND_ADDRESS), so it still can't be reached from other machines.
# The paths are where compose mounts things. CONFIG_DIR=/ makes relative paths in .env
# (e.g. PROXY_PASSWORD_FILE=secrets/proxy_password) mean /secrets/..., so one .env works
# both here and for a native run, where they mean ./secrets/...
ENV LISTEN_HOST=0.0.0.0 \
    LISTEN_PORT=8080 \
    MODELS_FILE=/config/models.yaml \
    AUTH_CACHE_DIR=/data/msal-cache \
    EXTRA_CA_DIR=/certs \
    CONFIG_DIR=/ \
    HOME=/home/app

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request as u; u.build_opener(u.ProxyHandler({})).open('http://127.0.0.1:8080/healthz', timeout=4)"]

# The entrypoint starts as root only to refresh CA certificates from /certs, then drops to `app`.
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["foundryproxy"]

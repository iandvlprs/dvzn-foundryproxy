"""Runs inside the FoundryProxy image for the mitmproxy TLS test (docker/docker-compose.tls-test.yml).

The image's entrypoint has already installed mitmproxy's CA from /certs, exactly as it
does for a corporate CA. This script then checks, with the production code paths:

1. foundryproxy-doctor's endpoint check: CONNECT through mitmproxy, TLS OK
2. the upstream httpx client (truststore + proxy routing) reaches Foundry through mitmproxy
3. the whole proxy app: Anthropic and OpenAI requests, streaming and not, end to end
4. a context WITHOUT the corporate CA fails, and shows mitmproxy's certificate chain
5. NO_PROXY: a bypassed host is reached directly (and fails, since only mitmproxy is trusted)

Exits 0 when all pass. (Check 4 runs first, before truststore is injected.)
"""

from __future__ import annotations

import asyncio
import ssl
import sys
import time
from pathlib import Path

import certifi
import httpx

from foundryproxy.app import create_app
from foundryproxy.clientauth import ClientKeys
from foundryproxy.config import ModelStore, Settings
from foundryproxy.doctor import check_endpoint
from foundryproxy.proxy import ProxyConfig
from foundryproxy.tls import TLSSetup, create_upstream_client, inject_truststore

PROXY = "http://mitm:8080"
ORIGIN = "https://origin:8443"
KEY = "fp-tls-test-key"
results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{': ' + detail if detail else ''}", flush=True)


class FakeTokens:
    async def get_token(self, scope: str) -> str:
        return "test-entra-token"

    def status(self) -> dict:
        return {"mode": "fake"}

    async def aclose(self) -> None:
        pass


def wait_for_services() -> None:
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            res = check_endpoint("origin", 8443, PROXY, TLSSetup.from_settings(Settings()).context, 3)
            if res.connect_status == 200:
                return
        except Exception:
            pass
        time.sleep(1)


async def main() -> int:
    # 4. without the corporate CA: fails, and the chain shows mitmproxy.
    #    (Before inject_truststore(), which makes every ssl context use the OS store.)
    bare = ssl.create_default_context(cafile=certifi.where())
    res = check_endpoint("origin", 8443, PROXY, bare, 10)
    shows_mitm = any("mitmproxy" in c for c in res.chain)
    record("without the CA: TLS fails", not res.tls_ok, res.error)
    record("without the CA: chain shows the interception CA", shows_mitm, res.chain[-1] if res.chain else "no chain")

    inject_truststore()
    settings = Settings(https_proxy=PROXY, http_proxy=PROXY, proxy_api_keys=KEY)
    tls = TLSSetup.from_settings(settings)
    proxy = ProxyConfig.from_settings(settings)
    record("trusted CA source", True, tls.describe())

    # 1. doctor endpoint check
    res = check_endpoint("origin", 8443, PROXY, tls.context, 10)
    record("doctor: CONNECT through mitmproxy", res.connect_status == 200, f"status {res.connect_status}")
    record("doctor: TLS with the installed CA", res.tls_ok, res.error or res.tls_version)

    # 2. the upstream client
    async with create_upstream_client(settings, tls=tls, proxy=proxy) as client:
        r = await client.post(f"{ORIGIN}/anthropic/v1/messages", json={"model": "ok"})
        record("upstream client through mitmproxy", r.status_code == 200, f"HTTP {r.status_code}")

    # 3. the whole app
    models = Path("/tmp/models.yaml")
    models.write_text(
        "models:\n"
        f"  - {{name: claude, family: anthropic, style: anthropic-foundry, url: \"{ORIGIN}\", deployment: c}}\n"
        f"  - {{name: gpt, family: openai, style: azure-openai-v1, url: \"{ORIGIN}\", deployment: g}}\n"
    )
    store = ModelStore(models)
    store.load_initial()
    keys = ClientKeys(KEY)
    keys.load_initial()
    upstream = create_upstream_client(settings, tls=tls, proxy=proxy)
    app = create_app(settings, store=store, tokens=FakeTokens(), client=upstream, keys=keys, watch_models=False)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy") as c:
            a = {"x-api-key": KEY, "anthropic-version": "2023-06-01"}
            o = {"authorization": f"Bearer {KEY}"}
            for label, path, h, body in (
                ("Anthropic", "/v1/messages", a, {"model": "claude", "messages": []}),
                ("OpenAI", "/v1/chat/completions", o, {"model": "gpt", "messages": []}),
            ):
                r = await c.post(path, headers=h, json=body)
                record(f"app: {label} non-streaming", r.status_code == 200, f"HTTP {r.status_code}")
                r = await c.post(path, headers=h, json={**body, "stream": True})
                events = r.text.count("data:")
                record(f"app: {label} streaming", r.status_code == 200 and events >= 5, f"{events} events")
    await upstream.aclose()

    # 5. NO_PROXY bypass goes direct (origin's own self-signed cert is not trusted)
    bypass = ProxyConfig.from_values(https_proxy=PROXY, no_proxy="origin")
    record("NO_PROXY: origin goes direct", bypass.proxy_for("https", "origin", 8443) == "")
    res = check_endpoint("origin", 8443, bypass.proxy_for("https", "origin", 8443), tls.context, 10)
    record("NO_PROXY: direct connection skips mitmproxy", res.route == "direct" and not res.tls_ok,
           res.error)

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} passed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    wait_for_services()
    sys.exit(asyncio.run(main()))

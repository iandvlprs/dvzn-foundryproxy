"""End-to-end tests: real uvicorn servers for the proxy and a fake Foundry, real HTTP between them."""

from __future__ import annotations

import json
import time

import httpx
import pytest

from foundryproxy.app import create_app
from foundryproxy.auth import AuthError, AuthPending
from foundryproxy.config import ModelStore, Settings
from foundryproxy.proxy import ProxyConfig
from foundryproxy.tls import TLSSetup, create_upstream_client
from tests.helpers.upstream import FakeFoundry, serve


class FakeTokens:
    def __init__(self) -> None:
        self.calls = 0
        self.fail: Exception | None = None

    async def get_token(self, scope: str) -> str:
        self.calls += 1
        if self.fail:
            raise self.fail
        return "ENTRA-TOKEN"

    def status(self) -> dict:
        return {"mode": "fake", "state": "ok" if not self.fail else "error"}

    async def aclose(self) -> None:
        pass


@pytest.fixture
def foundry():
    f = FakeFoundry()
    with serve(f.app) as url:
        f.url = url
        yield f


@pytest.fixture
def tokens():
    return FakeTokens()


@pytest.fixture
def proxy_url(foundry, tokens, tmp_path):
    models = tmp_path / "models.yaml"
    models.write_text(f"""
endpoints:
  f: {{url: "{foundry.url}"}}
models:
  - {{name: claude-sonnet-4-5, aliases: [sonnet], family: anthropic, style: anthropic-foundry, endpoint: f, deployment: claude-dep}}
  - {{name: gpt-4o, family: openai, style: azure-openai-v1, endpoint: f, deployment: gpt-4o-prod}}
  - {{name: gpt-legacy, family: openai, style: azure-openai-legacy, endpoint: f, deployment: gpt-old, api_version: "2024-10-21"}}
  - {{name: rate-limited, family: openai, style: azure-openai-v1, endpoint: f, deployment: rate-limited}}
  - {{name: claude-limited, family: anthropic, style: anthropic-foundry, endpoint: f, deployment: rate-limited}}
""")
    settings = Settings(models_file=models, proxy_api_keys="fp-client-key")
    store = ModelStore(models)
    store.load_initial()
    tls = TLSSetup.from_settings(settings)
    client = create_upstream_client(settings, tls=tls, proxy=ProxyConfig.from_values())
    app = create_app(settings, store=store, tokens=tokens, client=client, watch_models=False)
    with serve(app) as url:
        yield url


ANTHROPIC_HEADERS = {"x-api-key": "fp-client-key", "anthropic-version": "2023-06-01"}
OPENAI_HEADERS = {"authorization": "Bearer fp-client-key"}


# --- health and unknown paths ---------------------------------------------------------


def test_healthz(proxy_url, tokens):
    r = httpx.get(f"{proxy_url}/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}
    assert tokens.calls == 0  # liveness never signs in


def test_unknown_paths_in_family_format(proxy_url):
    r = httpx.post(f"{proxy_url}/v1/complete", headers=ANTHROPIC_HEADERS, json={})
    assert r.status_code == 404
    assert r.json()["type"] == "error" and r.json()["error"]["type"] == "not_found_error"
    r = httpx.get(f"{proxy_url}/v2/whatever", headers=OPENAI_HEADERS)
    assert r.status_code == 404
    assert "error" in r.json() and "type" not in r.json()
    assert "/v1/chat/completions" in r.json()["error"]["message"]
    r = httpx.get(f"{proxy_url}/v1/messages", headers=ANTHROPIC_HEADERS)
    assert r.status_code == 405 and r.json()["type"] == "error"


# --- /v1/messages -------------------------------------------------------------------------


def test_messages_non_streaming(proxy_url, foundry):
    r = httpx.post(f"{proxy_url}/v1/messages", headers={**ANTHROPIC_HEADERS, "anthropic-beta": "x-beta"},
                   json={"model": "sonnet", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    assert r.json() == {"echo": True, "kind": "anthropic", "path": "/anthropic/v1/messages", "model": "claude-dep"}
    assert r.headers["x-request-id"] == "up-1" and r.headers["apim-request-id"] == "abc"
    up = foundry.requests[-1]
    assert up["headers"]["authorization"] == "Bearer ENTRA-TOKEN"
    assert "x-api-key" not in up["headers"]
    assert up["headers"]["anthropic-beta"] == "x-beta"
    assert "fp-client-key" not in json.dumps(up)


def test_messages_upstream_error_passed_through(proxy_url):
    r = httpx.post(f"{proxy_url}/v1/messages", headers=ANTHROPIC_HEADERS,
                   json={"model": "claude-limited", "max_tokens": 5, "messages": []})
    assert r.status_code == 429
    assert r.json()["error"]["message"] == "Rate limit is exceeded."
    assert r.headers["retry-after"] == "7"


def test_messages_routing_errors(proxy_url, tokens):
    r = httpx.post(f"{proxy_url}/v1/messages", headers=ANTHROPIC_HEADERS, json={"model": "gpt-4o", "messages": []})
    assert r.status_code == 400 and r.json()["error"]["type"] == "invalid_request_error"
    r = httpx.post(f"{proxy_url}/v1/messages", headers=ANTHROPIC_HEADERS, json={"model": "nope", "messages": []})
    assert r.status_code == 404 and "claude-sonnet-4-5" in r.json()["error"]["message"]
    r = httpx.post(f"{proxy_url}/v1/messages", headers=ANTHROPIC_HEADERS, content=b"{bad json")
    assert r.status_code == 400
    assert tokens.calls == 0


def test_messages_sign_in_failure_is_503(proxy_url, tokens):
    tokens.fail = AuthError("Please run 'az login'", mode="azure_cli", hint="Run `az login` on the host.")
    r = httpx.post(f"{proxy_url}/v1/messages", headers=ANTHROPIC_HEADERS, json={"model": "sonnet", "messages": []})
    assert r.status_code == 503
    assert r.json()["type"] == "error" and "az login" in r.json()["error"]["message"]


def test_messages_streaming_is_not_buffered(proxy_url, foundry):
    foundry.stream_events, foundry.stream_delay = 5, 0.3
    events = []
    t0 = time.monotonic()
    with httpx.stream("POST", f"{proxy_url}/v1/messages", headers=ANTHROPIC_HEADERS, timeout=30,
                      json={"model": "sonnet", "max_tokens": 5, "stream": True, "messages": []}) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        assert r.headers["cache-control"] == "no-cache"
        for line in r.iter_lines():
            if line.startswith("data:"):
                events.append((time.monotonic() - t0, line))
    assert len(events) == 6  # 5 deltas + message_stop
    first_at, last_at = events[0][0], events[-1][0]
    assert first_at < 1.0, "first event should arrive right away, not after the whole stream"
    assert last_at - first_at > 1.0  # events arrived spread out, as Foundry sent them
    assert '"t0"' in events[0][1] and "message_stop" in events[-1][1]
    assert foundry.requests[-1]["body"]["model"] == "claude-dep"


def test_messages_client_disconnect_closes_upstream(proxy_url, foundry):
    foundry.stream_events, foundry.stream_delay = 50, 0.1
    with httpx.stream("POST", f"{proxy_url}/v1/messages", headers=ANTHROPIC_HEADERS, timeout=30,
                      json={"model": "sonnet", "max_tokens": 5, "stream": True, "messages": []}) as r:
        for line in r.iter_lines():
            if line.startswith("data:"):
                break  # the client hangs up after the first event
    assert foundry.stream_cancelled.wait(5), "upstream stream should be closed when the client goes away"
    assert not foundry.stream_finished.is_set()


# --- /v1/messages/count_tokens ------------------------------------------------------------


def test_count_tokens_forwarded(proxy_url, foundry):
    r = httpx.post(f"{proxy_url}/v1/messages/count_tokens", headers=ANTHROPIC_HEADERS,
                   json={"model": "sonnet", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and r.json() == {"input_tokens": 42}
    assert foundry.requests[-1]["path"] == "/anthropic/v1/messages/count_tokens"
    assert foundry.requests[-1]["body"]["model"] == "claude-dep"


def test_count_tokens_unsupported_is_501(proxy_url, foundry):
    foundry.count_tokens_supported = False
    r = httpx.post(f"{proxy_url}/v1/messages/count_tokens", headers=ANTHROPIC_HEADERS,
                   json={"model": "sonnet", "messages": []})
    assert r.status_code == 501
    assert r.json()["type"] == "error" and "Token counting isn't available" in r.json()["error"]["message"]


# --- OpenAI endpoints ----------------------------------------------------------------------


@pytest.mark.parametrize("path,upstream", [
    ("/v1/chat/completions", "/openai/v1/chat/completions"),
    ("/v1/responses", "/openai/v1/responses"),
    ("/v1/embeddings", "/openai/v1/embeddings"),
])
def test_openai_non_streaming(proxy_url, foundry, path, upstream):
    r = httpx.post(f"{proxy_url}{path}", headers=OPENAI_HEADERS, json={"model": "gpt-4o", "input": "hi", "messages": []})
    assert r.status_code == 200, r.text
    assert r.json()["path"] == upstream and r.json()["model"] == "gpt-4o-prod"
    up = foundry.requests[-1]
    assert up["headers"]["authorization"] == "Bearer ENTRA-TOKEN"
    assert "anthropic-version" not in up["headers"]


@pytest.mark.parametrize("path,upstream", [
    ("/v1/chat/completions", "/openai/deployments/gpt-old/chat/completions"),
    ("/v1/embeddings", "/openai/deployments/gpt-old/embeddings"),
    ("/v1/responses", "/openai/responses"),
])
def test_openai_legacy_style(proxy_url, foundry, path, upstream):
    r = httpx.post(f"{proxy_url}{path}", headers=OPENAI_HEADERS, json={"model": "gpt-legacy", "input": "x"})
    assert r.status_code == 200, r.text
    assert foundry.requests[-1]["path"] == upstream
    assert foundry.requests[-1]["query"] == "api-version=2024-10-21"


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses"])
def test_openai_streaming(proxy_url, foundry, path):
    foundry.stream_events, foundry.stream_delay = 3, 0.2
    lines = []
    t0 = time.monotonic()
    with httpx.stream("POST", f"{proxy_url}{path}", headers=OPENAI_HEADERS, timeout=30,
                      json={"model": "gpt-4o", "stream": True, "messages": []}) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        for line in r.iter_lines():
            if line:
                lines.append((time.monotonic() - t0, line))
    assert lines[-1][1] == "data: [DONE]" and len(lines) == 4
    assert lines[0][0] < 0.5


def test_openai_upstream_error_and_family(proxy_url):
    r = httpx.post(f"{proxy_url}/v1/chat/completions", headers=OPENAI_HEADERS, json={"model": "rate-limited"})
    assert r.status_code == 429 and r.headers["retry-after"] == "7"
    r = httpx.post(f"{proxy_url}/v1/embeddings", headers=OPENAI_HEADERS, json={"model": "sonnet", "input": "x"})
    assert r.status_code == 400
    assert "type" not in r.json() and r.json()["error"]["type"] == "invalid_request_error"


# --- /v1/models ---------------------------------------------------------------------------------


def test_models_anthropic_format(proxy_url):
    r = httpx.get(f"{proxy_url}/v1/models", headers=ANTHROPIC_HEADERS)
    body = r.json()
    assert r.status_code == 200
    assert [m["id"] for m in body["data"]] == ["claude-sonnet-4-5", "claude-limited"]
    assert body["data"][0]["type"] == "model" and body["has_more"] is False
    assert body["first_id"] == "claude-sonnet-4-5" and body["last_id"] == "claude-limited"
    r = httpx.get(f"{proxy_url}/v1/models/sonnet", headers=ANTHROPIC_HEADERS)
    assert r.status_code == 200 and r.json()["id"] == "claude-sonnet-4-5"


def test_models_openai_format(proxy_url):
    r = httpx.get(f"{proxy_url}/v1/models", headers=OPENAI_HEADERS)
    body = r.json()
    assert body["object"] == "list"
    assert [m["id"] for m in body["data"]] == ["gpt-4o", "gpt-legacy", "rate-limited"]
    assert body["data"][0]["object"] == "model"
    r = httpx.get(f"{proxy_url}/v1/models/claude-sonnet-4-5", headers=OPENAI_HEADERS)
    assert r.status_code == 404 and "error" in r.json()


# --- /readyz ----------------------------------------------------------------------------------------


def test_readyz_ok(proxy_url, tokens):
    r = httpx.get(f"{proxy_url}/readyz", headers=OPENAI_HEADERS)
    assert r.status_code == 200
    assert r.json()["status"] == "ready" and r.json()["models"] == 5
    assert tokens.calls == 1


def test_readyz_auth_error(proxy_url, tokens):
    tokens.fail = AuthError("not logged in", mode="azure_cli", hint="Run `az login`.")
    r = httpx.get(f"{proxy_url}/readyz", headers=OPENAI_HEADERS)
    assert r.status_code == 503
    assert r.json()["status"] == "auth_error" and "az login" in r.json()["hint"]


def test_readyz_device_code_pending(proxy_url, tokens):
    tokens.fail = AuthPending(mode="device_code", verification_uri="https://microsoft.com/devicelogin", user_code="ABC123")
    r = httpx.get(f"{proxy_url}/readyz", headers=OPENAI_HEADERS)
    assert r.status_code == 503
    assert r.json()["status"] == "auth_pending" and "ABC123" in r.json()["hint"]

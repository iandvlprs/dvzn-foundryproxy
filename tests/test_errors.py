"""Errors. Real HTTP between client, proxy and a fake Foundry."""

from __future__ import annotations

import socket
import threading

import httpx
import pytest

from foundryproxy.app import create_app
from foundryproxy.auth import AuthError
from foundryproxy.config import ModelStore, Settings
from foundryproxy.proxy import ProxyConfig
from foundryproxy.tls import TLSSetup, create_upstream_client
from tests.helpers.upstream import FakeFoundry, serve

A = {"x-api-key": "k", "anthropic-version": "2023-06-01"}
O = {"authorization": "Bearer k"}


class FakeTokens:
    def __init__(self) -> None:
        self.fail: Exception | None = None

    async def get_token(self, scope: str) -> str:
        if self.fail:
            raise self.fail
        return "T"

    def status(self) -> dict:
        return {"mode": "fake", "state": "ok"}

    async def aclose(self) -> None:
        pass


def _models(url: str, extra: str = "") -> str:
    lines = ["models:"]
    for fam, style in (("anthropic", "anthropic-foundry"), ("openai", "azure-openai-v1")):
        for dep in ("ok", "status-400", "status-401", "status-403", "status-404", "status-500", "status-503",
                    "status-529", "slow", "stream-error"):
            lines.append(f"  - {{name: {fam}-{dep}, family: {fam}, style: {style}, url: \"{url}\", deployment: {dep}}}")
    return "\n".join(lines) + extra


@pytest.fixture
def foundry():
    f = FakeFoundry()
    with serve(f.app) as url:
        f.url = url
        yield f


def make_proxy(tmp_path, upstream_url: str, tokens: FakeTokens, read_timeout: float = 1.0, client=None):
    models = tmp_path / "models.yaml"
    models.write_text(_models(upstream_url))
    settings = Settings(models_file=models, upstream_read_timeout=read_timeout, upstream_connect_timeout=1,
                        proxy_api_keys="k")
    store = ModelStore(models)
    store.load_initial()
    client = client or create_upstream_client(settings, tls=TLSSetup.from_settings(settings), proxy=ProxyConfig.from_values())
    return create_app(settings, store=store, tokens=tokens, client=client, watch_models=False)


@pytest.fixture
def tokens():
    return FakeTokens()


@pytest.fixture
def proxy_url(tmp_path, foundry, tokens):
    with serve(make_proxy(tmp_path, foundry.url, tokens)) as url:
        yield url


# --- 1. upstream errors pass through unchanged ---------------------------------------------


@pytest.mark.parametrize("code", [400, 401, 403, 404, 500, 503, 529])
@pytest.mark.parametrize("fam,path,h", [("anthropic", "/v1/messages", A), ("openai", "/v1/chat/completions", O)])
def test_upstream_status_and_body_unchanged(proxy_url, code, fam, path, h):
    r = httpx.post(f"{proxy_url}{path}", headers=h, json={"model": f"{fam}-status-{code}", "messages": []})
    assert r.status_code == code
    # byte-for-byte, including the odd spacing: the proxy doesn't re-encode upstream errors
    assert r.content == b'{"error":{"code":"%d","message":"upstream says %d"},  "odd_spacing" :true}' % (code, code)
    assert r.headers["x-ms-error-code"] == f"E{code}"
    assert r.headers["content-type"] == "application/json"


@pytest.mark.parametrize("fam,path,h", [("anthropic", "/v1/messages", A), ("openai", "/v1/responses", O)])
def test_error_instead_of_stream_passes_through(proxy_url, fam, path, h):
    r = httpx.post(f"{proxy_url}{path}", headers=h, json={"model": f"{fam}-stream-error", "stream": True})
    assert r.status_code == 529
    assert r.json() == {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}


# --- 2. the proxy's own errors, in the caller's format ----------------------------------------


def _assert_family_shape(fam: str, body: dict) -> str:
    if fam == "anthropic":
        assert set(body) == {"type", "error"} and body["type"] == "error"
        assert set(body["error"]) == {"type", "message"}
    else:
        assert set(body) == {"error"}
        assert set(body["error"]) == {"message", "type", "param", "code"}
    return body["error"]["message"]


@pytest.mark.parametrize("fam,path,h", [("anthropic", "/v1/messages", A), ("openai", "/v1/chat/completions", O)])
def test_own_errors_family_format(proxy_url, tokens, fam, path, h):
    cases = [
        (b'{"model": "nope"}', 404),
        (b"not json", 400),
        (b'{"model": "%s-ok"}' % (b"openai" if fam == "anthropic" else b"anthropic"), 400),
    ]
    for body, status in cases:
        r = httpx.post(f"{proxy_url}{path}", headers={**h, "content-type": "application/json"}, content=body)
        assert r.status_code == status, (body, r.text)
        _assert_family_shape(fam, r.json())
    tokens.fail = AuthError("expired", mode="azure_cli", hint="Run `az login`.")
    r = httpx.post(f"{proxy_url}{path}", headers=h, json={"model": f"{fam}-ok"})
    assert r.status_code == 503
    assert "az login" in _assert_family_shape(fam, r.json())


def test_unexpected_crash_is_500_in_family_format(tmp_path, foundry):
    class Broken(FakeTokens):
        async def get_token(self, scope):
            raise ZeroDivisionError("boom")

    with serve(make_proxy(tmp_path, foundry.url, Broken())) as url:
        r = httpx.post(f"{url}/v1/messages", headers=A, json={"model": "anthropic-ok"})
        assert r.status_code == 500
        msg = _assert_family_shape("anthropic", r.json())
        assert "boom" not in msg  # internals stay in the logs
        r = httpx.post(f"{url}/v1/embeddings", headers=O, json={"model": "openai-ok"})
        assert r.status_code == 500
        _assert_family_shape("openai", r.json())


# --- 3. timeouts, connection errors and sign-in failures ------------------------------------


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.mark.parametrize("fam,path,h", [("anthropic", "/v1/messages", A), ("openai", "/v1/chat/completions", O)])
def test_upstream_timeout_is_504(proxy_url, fam, path, h):
    r = httpx.post(f"{proxy_url}{path}", headers=h, json={"model": f"{fam}-slow"}, timeout=10)
    assert r.status_code == 504
    assert "in time" in _assert_family_shape(fam, r.json())


@pytest.mark.parametrize("fam,path,h", [("anthropic", "/v1/messages", A), ("openai", "/v1/embeddings", O)])
def test_upstream_refused_is_502(tmp_path, tokens, fam, path, h):
    dead = f"http://127.0.0.1:{_free_port()}"
    with serve(make_proxy(tmp_path, dead, tokens)) as url:
        r = httpx.post(f"{url}{path}", headers=h, json={"model": f"{fam}-ok"})
    assert r.status_code == 502
    assert "127.0.0.1" in _assert_family_shape(fam, r.json())


def test_unreachable_proxy_server_is_502_with_advice(tmp_path, tokens, foundry):
    settings = Settings(upstream_connect_timeout=1)
    proxy = ProxyConfig.from_values(http_proxy=f"http://127.0.0.1:{_free_port()}")
    client = create_upstream_client(settings, tls=TLSSetup.from_settings(settings), proxy=proxy)
    # the fake Foundry is on 127.0.0.1, which is always in NO_PROXY; use another loopback name
    with serve(make_proxy(tmp_path, foundry.url.replace("127.0.0.1", "127.0.0.2"), tokens, client=client)) as url:
        r = httpx.post(f"{url}/v1/messages", headers=A, json={"model": "anthropic-ok"})
    assert r.status_code == 502
    assert "proxy" in _assert_family_shape("anthropic", r.json()).lower()


# --- 4. no retries on POST -------------------------------------------------------------------


class SlamDoor:
    """Accepts TCP connections, counts them, and closes each one straight away."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.connections = 0
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            conn.recv(65536)
            conn.close()

    def close(self) -> None:
        self.sock.close()


@pytest.mark.parametrize("fam,path,h", [("anthropic", "/v1/messages", A), ("openai", "/v1/responses", O)])
def test_post_is_never_retried(tmp_path, tokens, fam, path, h):
    door = SlamDoor()
    try:
        with serve(make_proxy(tmp_path, door.url, tokens)) as url:
            r = httpx.post(f"{url}{path}", headers=h, json={"model": f"{fam}-ok"})
        assert r.status_code == 502
        _assert_family_shape(fam, r.json())
        assert door.connections == 1
    finally:
        door.close()


def test_upstream_error_is_not_retried(proxy_url, foundry):
    before = len(foundry.requests)
    r = httpx.post(f"{proxy_url}/v1/messages", headers=A, json={"model": "anthropic-status-503"})
    assert r.status_code == 503
    assert len(foundry.requests) == before + 1

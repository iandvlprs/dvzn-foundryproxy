"""The app's remaining paths (lifespan wiring, reloads, broken upstreams, odd errors)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import socket
import threading

import httpx
import pytest
from starlette.exceptions import HTTPException

import foundryproxy.app as app_mod
from foundryproxy.app import create_app
from foundryproxy.clientauth import ClientKeys
from foundryproxy.config import ModelStore, Settings
from foundryproxy.logging import REQUEST_LOGGER
from foundryproxy.proxy import ProxyConfig
from foundryproxy.tls import TLSSetup, create_upstream_client

KEY = "fp-app-more-key"
O = {"authorization": f"Bearer {KEY}"}
A = {"x-api-key": KEY, "anthropic-version": "2023-06-01"}


def _models(url: str) -> str:
    return ("models:\n"
            f"  - {{name: claude, family: anthropic, style: anthropic-foundry, url: \"{url}\", deployment: c}}\n"
            f"  - {{name: gpt, family: openai, style: azure-openai-v1, url: \"{url}\", deployment: g}}\n")


class Tokens:
    def __init__(self, delay: float = 0):
        self.delay = delay

    async def get_token(self, scope):
        await asyncio.sleep(self.delay)
        return "tok"

    def status(self):
        return {"mode": "fake"}

    async def aclose(self):
        pass


def _app(tmp_path, url="https://x.example", tokens=None, **kw):
    models = tmp_path / "models.yaml"
    models.write_text(_models(url))
    s = Settings(models_file=models, proxy_api_keys=KEY, upstream_read_timeout=2, upstream_connect_timeout=2)
    store = ModelStore(models)
    store.load_initial()
    keys = ClientKeys(KEY)
    keys.load_initial()
    client = create_upstream_client(s, tls=TLSSetup.from_settings(s), proxy=ProxyConfig.from_values())
    return create_app(s, store=store, tokens=tokens or Tokens(), client=client, keys=keys, watch_models=False, **kw)


async def _call(app, method, path, **kw):
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                     base_url="http://proxy") as c:
            return await c.request(method, path, **kw)


# --- lifespan builds everything from settings, watches files, handles SIGHUP ---------------------


async def test_lifespan_builds_everything_and_reloads_on_sighup(tmp_path, monkeypatch):
    monkeypatch.setattr(app_mod, "inject_truststore", lambda *a: True)
    models = tmp_path / "models.yaml"
    models.write_text(_models("https://x.example"))
    keys_file = tmp_path / "keys.txt"
    keys_file.write_text(f"{KEY}\n")
    s = Settings(models_file=models, proxy_api_keys_file=str(keys_file), auth_mode="managed_identity")
    app = create_app(s)  # nothing injected: store, client, tokens and keys come from settings
    async with app.router.lifespan_context(app):
        svc = app.state.services
        assert [m.name for m in svc.store.registry.models] == ["claude", "gpt"]
        assert svc.client.trust_env is False and len(svc.keys) == 1
        models.write_text(_models("https://x.example") + "  - {name: extra, family: openai, "
                          "style: azure-openai-v1, url: \"https://y.example\", deployment: e}\n")
        keys_file.write_text("fp-new-key\n")
        os.kill(os.getpid(), signal.SIGHUP)
        for _ in range(50):
            await asyncio.sleep(0.02)
            if len(svc.store.registry.models) == 3:
                break
        assert len(svc.store.registry.models) == 3
        assert svc.keys.is_valid("fp-new-key") and not svc.keys.is_valid(KEY)
    assert svc.client.is_closed  # the proxy closes the client it created


# --- odd errors --------------------------------------------------------------------------------


async def test_crash_outside_forwarding_routes_is_500_and_logged(tmp_path, caplog):
    app = _app(tmp_path)

    class Broken:
        @property
        def registry(self):
            raise RuntimeError("boom")

    async with app.router.lifespan_context(app):
        app.state.services.store = Broken()
        with caplog.at_level(logging.INFO):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                         base_url="http://proxy") as c:
                r = await c.get("/v1/models", headers=O)
    assert r.status_code == 500
    lines = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == REQUEST_LOGGER]
    assert lines[-1]["status"] == 500 and lines[-1]["error"] == "unexpected error"


async def test_other_http_exceptions_use_family_format(tmp_path):
    app = _app(tmp_path)

    async def teapot():
        raise HTTPException(status_code=418, detail="short and stout")

    app.add_api_route("/v1/teapot", teapot, methods=["GET"])
    r = await _call(app, "GET", "/v1/teapot", headers=A)
    assert r.status_code == 418
    assert r.json() == {"type": "error", "error": {"type": "api_error", "message": "short and stout"}}


async def test_readyz_times_out_as_pending(tmp_path, monkeypatch):
    monkeypatch.setattr(app_mod, "READYZ_TIMEOUT", 0.05)
    r = await _call(_app(tmp_path, tokens=Tokens(delay=1)), "GET", "/readyz", headers=O)
    assert r.status_code == 503 and r.json()["status"] == "auth_pending"
    assert "longer than expected" in r.json()["hint"]


# --- upstream hangs up in the middle of an answer ----------------------------------------------


class HangUp:
    """Sends response headers and part of the body, then closes the connection."""

    def __init__(self, stream: bool):
        self.stream = stream
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            conn.recv(65536)
            if self.stream:
                conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ntransfer-encoding: chunked\r\n\r\n"
                             b"1a\r\ndata: {\"type\":\"partial\"}\n\n\r\n")
            else:
                conn.sendall(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: 500\r\n\r\n"
                             b'{"partial": ')
            conn.close()

    def close(self):
        self.sock.close()


async def test_upstream_hangs_up_mid_body_is_502(tmp_path, caplog):
    up = HangUp(stream=False)
    try:
        with caplog.at_level(logging.INFO):
            r = await _call(_app(tmp_path, up.url), "POST", "/v1/chat/completions", headers=O,
                            json={"model": "gpt", "messages": []})
    finally:
        up.close()
    assert r.status_code == 502 and "mid-response" in r.json()["error"]["message"]
    line = [json.loads(x.getMessage()) for x in caplog.records if x.name == REQUEST_LOGGER][-1]
    assert line["status"] == 502 and "mid-response" in line["error"]


async def test_upstream_hangs_up_mid_stream_is_logged(tmp_path, caplog):
    up = HangUp(stream=True)
    try:
        with caplog.at_level(logging.INFO):
            r = await _call(_app(tmp_path, up.url), "POST", "/v1/messages", headers=A,
                            json={"model": "claude", "messages": [], "stream": True})
    finally:
        up.close()
    assert r.status_code == 200 and b"partial" in r.content  # what arrived was passed on
    line = [json.loads(x.getMessage()) for x in caplog.records if x.name == REQUEST_LOGGER][-1]
    assert line["error"] == "stream from upstream broke" and line["completed"] is False

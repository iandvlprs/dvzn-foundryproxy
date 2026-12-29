"""Per-request JSON lines, token usage, bodies, redaction, exposure warning."""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from foundryproxy.app import create_app, is_loopback, warn_if_exposed
from foundryproxy.config import ModelStore, Settings
from foundryproxy.logging import (
    REQUEST_LOGGER,
    StreamUsage,
    _Formatter,
    install_redaction,
    redactor,
    usage_from_body,
)
from foundryproxy.proxy import ProxyConfig
from foundryproxy.tls import TLSSetup, create_upstream_client
from tests.helpers.upstream import FakeFoundry, serve

KEY = "fp-log-test-key-0123456789"
# Looks like a real Entra access token (a JWT), so the pattern-based redaction is exercised too.
TOKEN = "eyJ0eXAiOiJKV1QiLCJhbGciOiJSUzI1NiJ9.eyJhdWQiOiJjb2duaXRpdmVzZXJ2aWNlcyJ9.c2lnbmF0dXJlLXNlY3JldA"
A = {"x-api-key": KEY, "anthropic-version": "2023-06-01"}
O = {"authorization": f"Bearer {KEY}"}


class FakeTokens:
    async def get_token(self, scope: str) -> str:
        return TOKEN

    def status(self) -> dict:
        return {"mode": "fake", "state": "ok"}

    async def aclose(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _redaction():
    install_redaction()
    yield
    redactor.clear()


@pytest.fixture
def foundry():
    f = FakeFoundry()
    f.stream_events = 2
    f.stream_delay = 0.01
    with serve(f.app) as url:
        f.url = url
        yield f


def _proxy(tmp_path, upstream: str, **kw):
    models = tmp_path / "models.yaml"
    models.write_text(
        "models:\n"
        f"  - {{name: claude, aliases: [sonnet], family: anthropic, style: anthropic-foundry, url: \"{upstream}\", "
        "deployment: claude-dep}\n"
        f"  - {{name: gpt, family: openai, style: azure-openai-v1, url: \"{upstream}\", deployment: gpt-dep}}\n"
    )
    settings = Settings(models_file=models, proxy_api_keys=KEY, **kw)
    store = ModelStore(models)
    store.load_initial()
    client = create_upstream_client(settings, tls=TLSSetup.from_settings(settings), proxy=ProxyConfig.from_values())
    return create_app(settings, store=store, tokens=FakeTokens(), client=client, watch_models=False)


def _lines(caplog) -> list[dict]:
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == REQUEST_LOGGER]


# --- 1. one JSON line per request ---------------------------------------------------------------


def test_one_json_line_per_request(tmp_path, foundry, caplog):
    with caplog.at_level(logging.INFO), serve(_proxy(tmp_path, foundry.url)) as url:
        httpx.get(f"{url}/healthz")
        httpx.post(f"{url}/v1/messages", headers=A, json={"model": "sonnet", "messages": []})
        httpx.post(f"{url}/v1/chat/completions", headers=O, json={"model": "nope", "messages": []})
        httpx.post(f"{url}/v1/chat/completions", headers={}, json={"model": "gpt"})
        httpx.get(f"{url}/v1/models", headers=O)
    lines = _lines(caplog)
    assert len(lines) == 4  # /healthz isn't logged
    ok, unknown, nokey, models = lines
    assert ok["family"] == "anthropic" and ok["endpoint"] == "messages"
    assert ok["model"] == "sonnet" and ok["deployment"] == "claude-dep"
    assert ok["status"] == 200 and isinstance(ok["latency_ms"], float) and ok["stream"] is False
    assert ok["time"].endswith("Z") and ok["key"].startswith("fp-l")
    assert unknown["status"] == 404 and unknown["model"] == "nope" and "error" in unknown
    assert nokey["status"] == 401 and nokey["error"] == "no API key"
    assert models["path"] == "/v1/models" and models["status"] == 200


def test_request_line_is_bare_json_in_output():
    rec = logging.LogRecord(REQUEST_LOGGER, logging.INFO, __file__, 1, '{"status":200}', None, None)
    assert _Formatter().format(rec) == '{"status":200}'
    rec = logging.LogRecord("foundryproxy.app", logging.INFO, __file__, 1, "hello", None, None)
    assert _Formatter().format(rec).endswith("INFO foundryproxy.app: hello")


def test_upstream_failure_is_logged(tmp_path, caplog):
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    dead = f"http://127.0.0.1:{s.getsockname()[1]}"
    s.close()
    with caplog.at_level(logging.INFO), serve(_proxy(tmp_path, dead)) as url:
        httpx.post(f"{url}/v1/chat/completions", headers=O, json={"model": "gpt", "messages": []})
    (line,) = _lines(caplog)
    assert line["status"] == 502 and "unreachable" in line["error"]


# --- 2. token usage -----------------------------------------------------------------------------


def test_usage_from_bodies():
    assert usage_from_body(b'{"usage": {"input_tokens": 10, "output_tokens": 5, "service_tier": "x"}}') == {
        "input_tokens": 10, "output_tokens": 5}
    assert usage_from_body(b'{"usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7, '
                           b'"prompt_tokens_details": {"cached_tokens": 2}}}') == {
        "prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7, "prompt_tokens.cached_tokens": 2}
    assert usage_from_body(b"not json") is None
    assert usage_from_body(b'{"no": "usage"}') is None


def _feed(events: list[bytes], split: int = 7) -> dict:
    data = b"".join(events)
    u = StreamUsage()
    for i in range(0, len(data), split):  # arbitrary chunk boundaries
        u.feed(data[i:i + split])
    u.close()
    return u.usage


def test_usage_from_anthropic_stream():
    events = [
        b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":25,'
        b'"output_tokens":1,"cache_read_input_tokens":0}}}\n\n',
        b'event: content_block_delta\ndata: {"type":"content_block_delta","delta":{"text":"usage"}}\n\n',
        b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":15}}\n\n',
        b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
    ]
    assert _feed(events) == {"input_tokens": 25, "output_tokens": 15, "cache_read_input_tokens": 0}


def test_usage_from_openai_streams():
    chat = [b'data: {"choices":[{"delta":{"content":"hi"}}],"usage":null}\n\n',
            b'data: {"choices":[],"usage":{"prompt_tokens":9,"completion_tokens":3,"total_tokens":12}}\n\n',
            b"data: [DONE]\n\n"]
    assert _feed(chat) == {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12}
    responses = [b'event: response.created\ndata: {"type":"response.created","response":{"usage":null}}\n\n',
                 b'event: response.completed\ndata: {"type":"response.completed","response":{"usage":'
                 b'{"input_tokens":4,"output_tokens":6,"total_tokens":10}}}\n\n']
    assert _feed(responses, split=3) == {"input_tokens": 4, "output_tokens": 6, "total_tokens": 10}


def test_usage_in_request_lines(tmp_path, caplog):
    up = FastAPI()

    @up.post("/anthropic/v1/messages")
    async def messages(request: Request):
        body = await request.json()
        if body.get("stream"):
            async def gen():
                yield b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":7}}}\n\n'
                yield b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":3}}\n\n'
            return StreamingResponse(gen(), media_type="text/event-stream")
        return JSONResponse({"content": [], "usage": {"input_tokens": 11, "output_tokens": 2}})

    with serve(up) as upstream, caplog.at_level(logging.INFO), serve(_proxy(tmp_path, upstream)) as url:
        httpx.post(f"{url}/v1/messages", headers=A, json={"model": "claude", "messages": []})
        with httpx.stream("POST", f"{url}/v1/messages", headers=A,
                          json={"model": "claude", "messages": [], "stream": True}) as r:
            r.read()
        for _ in range(50):  # the stream's line is written as the stream closes
            if len(_lines(caplog)) == 2:
                break
            import time
            time.sleep(0.02)
    plain, streamed = _lines(caplog)
    assert plain["usage"] == {"input_tokens": 11, "output_tokens": 2}
    assert streamed["usage"] == {"input_tokens": 7, "output_tokens": 3} and streamed["stream"] is True


# --- 3. bodies only with LOG_BODIES -------------------------------------------------------------


@pytest.mark.parametrize("log_bodies", [False, True])
def test_bodies_only_when_enabled(tmp_path, foundry, caplog, log_bodies):
    with caplog.at_level(logging.DEBUG), serve(_proxy(tmp_path, foundry.url, log_bodies=log_bodies)) as url:
        httpx.post(f"{url}/v1/messages", headers=A, json={"model": "claude", "messages": [{"content": "SECRET-PROMPT"}]})
        with httpx.stream("POST", f"{url}/v1/chat/completions", headers=O,
                          json={"model": "gpt", "messages": [{"content": "STREAM-PROMPT"}], "stream": True}) as r:
            r.read()
        import time
        time.sleep(0.2)
    text = caplog.text
    for marker in ("SECRET-PROMPT", "STREAM-PROMPT", '"echo":true', "t1"):
        assert (marker in text) is log_bodies, marker


# --- 4. redaction -------------------------------------------------------------------------------


def test_redaction_patterns():
    install_redaction()
    redactor.add_secret("hunter2-proxy-pass")
    log = logging.getLogger("foundryproxy.test")
    cases = [
        f"headers: {{'Authorization': 'Bearer {TOKEN}', 'x-api-key': '{KEY}'}}",
        f"authorization: Basic dXNlcjpwYXNz and api-key={KEY}",
        f"token {TOKEN} inside text",
        "proxy http://jdoe:hunter2-proxy-pass@proxy.example:8080",
        '{"access_token": "abc.def.ghi", "refresh_token": "r-123456", "client_secret": "cs-secret-value"}',
    ]
    redactor.add_secret(KEY)
    for c in cases:
        rec = logging.getLogRecordFactory()(log.name, logging.INFO, __file__, 1, "%s", (c,), None)
        out = rec.getMessage()
        for secret in (TOKEN, KEY, "dXNlcjpwYXNz", "hunter2-proxy-pass", "abc.def.ghi", "r-123456", "cs-secret-value"):
            assert secret not in out, (c, out)
        assert "****" in out


def test_redaction_in_exceptions(caplog):
    install_redaction()
    redactor.add_secret(KEY)
    log = logging.getLogger("foundryproxy.test")
    with caplog.at_level(logging.ERROR):
        try:
            raise RuntimeError(f"bad key {KEY} with Bearer {TOKEN}")
        except RuntimeError:
            log.exception("failed: %s", KEY)
    assert KEY not in caplog.text and TOKEN not in caplog.text
    assert "****" in caplog.text and "RuntimeError" in caplog.text


def test_no_secret_in_any_log_line(tmp_path, foundry, caplog):
    """Drive every path that logs (success, stream, errors, 401s, LOG_BODIES) and search all output."""
    other_secret = "sp-client-secret-value-xyz"
    with caplog.at_level(logging.DEBUG):
        app = _proxy(tmp_path, foundry.url, log_bodies=True, azure_client_secret=other_secret)
        with serve(app) as url:
            httpx.post(f"{url}/v1/messages", headers=A,
                       json={"model": "claude", "messages": [{"content": f"my key is {KEY}"}]})
            httpx.post(f"{url}/v1/messages", headers=A, json={"model": "claude", "stream": True, "messages": []})
            httpx.post(f"{url}/v1/chat/completions", headers=O, json={"model": "gpt-missing"})
            httpx.post(f"{url}/v1/chat/completions", headers=O, json={"model": "status-500"})
            httpx.post(f"{url}/v1/chat/completions", headers={"authorization": f"Bearer {KEY}x"}, json={})
            httpx.get(f"{url}/v1/models", headers={"x-api-key": KEY})
            logging.getLogger("httpx").info("request headers %s", {"authorization": f"Bearer {TOKEN}"})
            logging.getLogger("azure.identity").warning("client_secret=%s failed", other_secret)
            import time
            time.sleep(0.2)
    # the upstream really got the token (so it was in play), but no log line shows it
    assert foundry.requests and foundry.requests[0]["headers"]["authorization"] == f"Bearer {TOKEN}"
    text = caplog.text + "\n".join(r.getMessage() for r in caplog.records)
    for secret in (KEY, TOKEN, other_secret):
        assert secret not in text
    assert "****" in text


# --- 5. exposure warning ------------------------------------------------------------------------


def test_is_loopback():
    for h in ("127.0.0.1", "127.1.2.3", "::1", "[::1]", "localhost"):
        assert is_loopback(h), h
    for h in ("0.0.0.0", "192.168.1.5", "::", "example.com"):
        assert not is_loopback(h), h


def test_warns_when_bind_address_not_loopback(caplog, monkeypatch):
    import foundryproxy.app as app_mod

    monkeypatch.setattr(app_mod, "in_container", lambda: True)
    with caplog.at_level(logging.WARNING):
        assert warn_if_exposed(Settings(bind_address="127.0.0.1", listen_host="0.0.0.0")) == []
        (w,) = warn_if_exposed(Settings(bind_address="0.0.0.0"))
    assert "BIND_ADDRESS=0.0.0.0" in w and w in caplog.text


def test_warns_when_listening_openly_outside_docker(monkeypatch):
    import foundryproxy.app as app_mod

    monkeypatch.setattr(app_mod, "in_container", lambda: False)
    (w,) = warn_if_exposed(Settings(listen_host="0.0.0.0"))
    assert "LISTEN_HOST=0.0.0.0" in w
    assert warn_if_exposed(Settings()) == []

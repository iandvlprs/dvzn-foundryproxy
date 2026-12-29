"""Client API keys. Real HTTP between client, proxy and a fake Foundry."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from foundryproxy.__main__ import check
from foundryproxy.app import create_app
from foundryproxy.clientauth import ClientKeys, key_id, presented_key
from foundryproxy.config import ConfigError, ModelStore, Settings
from foundryproxy.proxy import ProxyConfig
from foundryproxy.tls import TLSSetup, create_upstream_client
from tests.helpers.upstream import FakeFoundry, serve

GOOD = "fp-good-key-0123456789"
OTHER = "fp-second-key-abcdefgh"
BAD = "fp-wrong-key-zzzzzzzz"


class FakeTokens:
    async def get_token(self, scope: str) -> str:
        return "ENTRA-TOKEN"

    def status(self) -> dict:
        return {"mode": "fake", "state": "ok"}

    async def aclose(self) -> None:
        pass


@pytest.fixture
def foundry():
    f = FakeFoundry()
    with serve(f.app) as url:
        f.url = url
        yield f


def _app(tmp_path, upstream: str, keys: ClientKeys | None = None, **settings_kw):
    models = tmp_path / "models.yaml"
    models.write_text(
        "models:\n"
        f"  - {{name: claude, family: anthropic, style: anthropic-foundry, url: \"{upstream}\", deployment: c}}\n"
        f"  - {{name: gpt, family: openai, style: azure-openai-v1, url: \"{upstream}\", deployment: g}}\n"
    )
    settings = Settings(models_file=models, **settings_kw)
    store = ModelStore(models)
    store.load_initial()
    client = create_upstream_client(settings, tls=TLSSetup.from_settings(settings), proxy=ProxyConfig.from_values())
    return create_app(settings, store=store, tokens=FakeTokens(), client=client, keys=keys, watch_models=False)


@pytest.fixture
def proxy_url(tmp_path, foundry):
    with serve(_app(tmp_path, foundry.url, proxy_api_keys=f"{GOOD},{OTHER}")) as url:
        yield url


def _anthropic(key: str | None, header: str = "x-api-key") -> dict:
    h = {"anthropic-version": "2023-06-01"}
    if key is not None:
        h[header] = key if header == "x-api-key" else f"Bearer {key}"
    return h


def _openai(key: str | None, header: str = "authorization") -> dict:
    if key is None:
        return {}
    return {header: key if header == "x-api-key" else f"Bearer {key}"}


# --- loading keys ------------------------------------------------------------------------------


def test_keys_from_env_and_file(tmp_path):
    f = tmp_path / "keys.txt"
    f.write_text("# team\nfp-b   # bob\n\nfp-a\n")
    keys = ClientKeys("fp-a, fp-c ,,", f)
    keys.load_initial()
    assert len(keys) == 3
    assert keys.is_valid("fp-a") and keys.is_valid("fp-b") and keys.is_valid("fp-c")
    assert not keys.is_valid("fp-") and not keys.is_valid("") and not keys.is_valid("fp-a ")


@pytest.mark.parametrize("env,file_text", [("", None), (" , ,", None), ("", "# only comments\n\n")])
def test_no_keys_refuses_to_start(tmp_path, env, file_text):
    f = None
    if file_text is not None:
        f = tmp_path / "keys.txt"
        f.write_text(file_text)
    with pytest.raises(ConfigError, match="No client API keys"):
        ClientKeys(env, f).load_initial()


def test_missing_keys_file_is_clear(tmp_path):
    with pytest.raises(ConfigError, match="PROXY_API_KEYS_FILE"):
        ClientKeys("", tmp_path / "nope").load_initial()


def test_check_fails_without_keys(tmp_path, caplog, monkeypatch):
    import foundryproxy.__main__ as main_mod

    monkeypatch.setattr(main_mod, "inject_truststore", lambda *a: None)  # don't patch ssl for the other tests
    models = tmp_path / "models.yaml"
    models.write_text("models:\n  - {name: m, family: openai, style: azure-openai-v1, url: \"https://x.example\", "
                      "deployment: d}\n")
    base = dict(models_file=models, auth_mode="managed_identity")
    with caplog.at_level(logging.ERROR):
        assert check(Settings(**base)) == 2
    assert "PROXY_API_KEYS" in caplog.text
    assert check(Settings(**base, proxy_api_keys=GOOD)) == 0


async def test_server_wont_start_without_keys(tmp_path):
    app = _app(tmp_path, "https://foundry.example")
    with pytest.raises(ConfigError, match="No client API keys"):
        async with app.router.lifespan_context(app):
            pass


def test_keys_file_reload(tmp_path, caplog):
    f = tmp_path / "keys.txt"
    f.write_text("fp-one\n")
    keys = ClientKeys("", f)
    keys.load_initial()
    assert not keys.check_for_change()
    f.write_text("fp-two\n")
    assert keys.check_for_change()
    assert keys.is_valid("fp-two") and not keys.is_valid("fp-one")
    # emptying the file is rejected: the proxy keeps the previous keys rather than locking everyone out
    f.write_text("# nobody\n")
    with caplog.at_level(logging.ERROR):
        assert not keys.check_for_change()
    assert keys.is_valid("fp-two")
    assert "keeping the previous keys" in caplog.text
    assert not keys.check_for_change()  # the same bad file isn't reported every poll
    f.unlink()
    assert not keys.check_for_change() and keys.is_valid("fp-two")


async def test_keys_file_watch(tmp_path):
    import asyncio

    f = tmp_path / "keys.txt"
    f.write_text("fp-one\n")
    keys = ClientKeys("", f)
    keys.load_initial()
    task = asyncio.create_task(keys.watch(interval=0.05))
    try:
        f.write_text("fp-new\n")
        for _ in range(100):
            if keys.is_valid("fp-new"):
                break
            await asyncio.sleep(0.02)
        assert keys.is_valid("fp-new")
    finally:
        task.cancel()


def test_reload_through_running_server(tmp_path, foundry):
    f = tmp_path / "keys.txt"
    f.write_text(f"{GOOD}\n")
    keys = ClientKeys("", f)
    keys.load_initial()
    with serve(_app(tmp_path, foundry.url, keys=keys)) as url:
        assert httpx.get(f"{url}/v1/models", headers=_openai(GOOD)).status_code == 200
        f.write_text(f"{OTHER}\n")
        keys.check_for_change()
        assert httpx.get(f"{url}/v1/models", headers=_openai(GOOD)).status_code == 401
        assert httpx.get(f"{url}/v1/models", headers=_openai(OTHER)).status_code == 200


# --- which header is read ----------------------------------------------------------------------


def test_presented_key_order():
    both = {"x-api-key": "X", "authorization": "Bearer B"}
    assert presented_key(both, "anthropic") == "X"
    assert presented_key(both, "openai") == "B"
    assert presented_key({"authorization": "Bearer B"}, "anthropic") == "B"
    assert presented_key({"x-api-key": "X"}, "openai") == "X"
    assert presented_key({"authorization": "bearer  B "}, "openai") == "B"
    assert presented_key({"authorization": "Basic abc"}, "openai") is None
    assert presented_key({"authorization": "Bearer "}, "openai") is None
    assert presented_key({"x-api-key": "  "}, "anthropic") is None


def test_key_id_is_short_and_not_the_key():
    kid = key_id(GOOD)
    assert kid.startswith("fp-g") and GOOD not in kid and len(kid) == 13
    assert key_id(GOOD) == kid and key_id(OTHER) != kid


# --- the 401s ----------------------------------------------------------------------------------


ROUTES = [
    ("anthropic", "POST", "/v1/messages", {"model": "claude", "messages": []}),
    ("anthropic", "POST", "/v1/messages/count_tokens", {"model": "claude", "messages": []}),
    ("openai", "POST", "/v1/chat/completions", {"model": "gpt", "messages": []}),
    ("openai", "POST", "/v1/responses", {"model": "gpt", "input": "hi"}),
    ("openai", "POST", "/v1/embeddings", {"model": "gpt", "input": "hi"}),
]


def _check_401(fam: str, r: httpx.Response, words: str) -> None:
    assert r.status_code == 401, r.text
    body = r.json()
    if fam == "anthropic":
        assert body == {"type": "error", "error": {"type": "authentication_error", "message": body["error"]["message"]}}
    else:
        assert body["error"]["code"] == "invalid_api_key"
        assert body["error"]["type"] == "invalid_request_error"
        assert set(body["error"]) == {"message", "type", "param", "code"}
    assert words in body["error"]["message"]


@pytest.mark.parametrize("fam,method,path,payload", ROUTES)
def test_missing_key_is_401(proxy_url, foundry, fam, method, path, payload):
    h = _anthropic(None) if fam == "anthropic" else _openai(None)
    r = httpx.request(method, f"{proxy_url}{path}", headers=h, json=payload)
    _check_401(fam, r, "No API key")
    assert foundry.requests == []


@pytest.mark.parametrize("header", ["x-api-key", "authorization"])
@pytest.mark.parametrize("fam,method,path,payload", ROUTES)
def test_invalid_key_is_401(proxy_url, foundry, fam, method, path, payload, header):
    h = _anthropic(BAD, header) if fam == "anthropic" else _openai(BAD, header)
    r = httpx.request(method, f"{proxy_url}{path}", headers=h, json=payload)
    _check_401(fam, r, "Invalid API key")
    assert foundry.requests == []


@pytest.mark.parametrize("key", [GOOD, OTHER])
@pytest.mark.parametrize("header", ["x-api-key", "authorization"])
@pytest.mark.parametrize("fam,method,path,payload", ROUTES)
def test_valid_key_and_never_sent_upstream(proxy_url, foundry, fam, method, path, payload, header, key):
    h = _anthropic(key, header) if fam == "anthropic" else _openai(key, header)
    r = httpx.request(method, f"{proxy_url}{path}", headers=h, json=payload)
    assert r.status_code == 200, r.text
    (up,) = foundry.requests
    assert up["headers"]["authorization"] == "Bearer ENTRA-TOKEN"
    assert "x-api-key" not in up["headers"]
    assert key not in json.dumps(up)


def test_wrong_header_value_does_not_win_over_valid_fallback(proxy_url):
    # The preferred header is checked first; a bad preferred key is rejected even with a good fallback,
    # so a client can never be "half" authenticated.
    h = {"x-api-key": BAD, "authorization": f"Bearer {GOOD}", "anthropic-version": "2023-06-01"}
    r = httpx.post(f"{proxy_url}/v1/messages", headers=h, json={"model": "claude", "messages": []})
    assert r.status_code == 401


@pytest.mark.parametrize("path", ["/readyz", "/v1/models", "/v1/models/gpt", "/v2/unknown"])
def test_other_routes_need_a_key(proxy_url, path):
    r = httpx.get(f"{proxy_url}{path}")
    _check_401("openai", r, "No API key")
    r = httpx.get(f"{proxy_url}{path}", headers={"x-api-key": BAD, "anthropic-version": "2023-06-01"})
    _check_401("anthropic", r, "Invalid API key")
    r = httpx.get(f"{proxy_url}{path}", headers=_openai(GOOD))
    assert r.status_code != 401


def test_only_healthz_is_open(proxy_url):
    assert httpx.get(f"{proxy_url}/healthz").status_code == 200
    assert httpx.get(f"{proxy_url}/healthz/").status_code == 401
    assert httpx.get(f"{proxy_url}/HEALTHZ").status_code == 401


def test_logs_show_key_id_never_the_key(tmp_path, foundry, caplog):
    with caplog.at_level(logging.DEBUG, logger="foundryproxy"):
        with serve(_app(tmp_path, foundry.url, proxy_api_keys=GOOD)) as url:
            httpx.post(f"{url}/v1/chat/completions", headers=_openai(GOOD), json={"model": "gpt", "messages": []})
            httpx.post(f"{url}/v1/chat/completions", headers=_openai(BAD), json={"model": "gpt", "messages": []})
    assert key_id(GOOD) in caplog.text
    assert key_id(BAD) in caplog.text
    assert GOOD not in caplog.text and BAD not in caplog.text


def test_example_placeholder_key_is_refused():
    from foundryproxy.clientauth import PLACEHOLDER_KEY

    with pytest.raises(ConfigError, match="placeholder"):
        ClientKeys(f"{PLACEHOLDER_KEY},fp-real-key").load_initial()

from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path

import pytest
import yaml

from foundryproxy.config import (
    DEFAULT_SCOPE,
    ConfigError,
    ModelStore,
    Settings,
    build_registry,
    expand_vars,
    load_models_file,
)

ROOT = Path(__file__).resolve().parent.parent

GOOD = {
    "endpoints": {
        "foundry-main": {"url": "https://res.services.ai.azure.com/"},
        "aoai-eu": {"url": "https://res.openai.azure.com", "scope": "https://example/.default"},
    },
    "models": [
        {
            "name": "claude-sonnet-4-5",
            "aliases": ["sonnet"],
            "family": "anthropic",
            "style": "anthropic-foundry",
            "endpoint": "foundry-main",
            "deployment": "claude-sonnet-4-5",
        },
        {"name": "gpt-4o", "family": "openai", "style": "azure-openai-v1", "endpoint": "aoai-eu", "deployment": "gpt-4o-prod"},
        {
            "name": "gpt-4o-legacy",
            "family": "openai",
            "style": "azure-openai-legacy",
            "endpoint": "aoai-eu",
            "deployment": "gpt-4o-prod",
            "api_version": "2024-10-21",
        },
    ],
    "default_model": {"anthropic": "sonnet", "openai": "gpt-4o"},
}


def _copy(d):
    return yaml.safe_load(yaml.safe_dump(d))


# --- Settings ---------------------------------------------------------------


def test_settings_defaults():
    s = Settings()
    assert s.port == 8080
    assert s.bind_address == "127.0.0.1"
    assert s.auth_mode == "azure_cli"
    assert s.models_file == Path.cwd() / "models.yaml"  # native default; the Docker image sets /config/models.yaml
    assert s.extra_ca_dir == Path.cwd() / "certs"
    assert (s.server_host, s.server_port) == ("127.0.0.1", 8080)
    assert s.no_proxy == "localhost,127.0.0.1"
    assert s.upstream_read_timeout == 600
    assert s.proxy_apply_to_build is True
    assert s.tls_insecure_skip_verify is False


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("PORT", "9090")
    monkeypatch.setenv("AUTH_MODE", "Service-Principal-Secret")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("https_proxy", "http://proxy:3128")  # lower case accepted
    monkeypatch.setenv("FOUNDRY_DEFAULT_ENDPOINT", "https://x.services.ai.azure.com/")
    s = Settings()
    assert s.port == 9090
    assert s.auth_mode == "service_principal_secret"
    assert s.log_level == "debug"
    assert s.https_proxy == "http://proxy:3128"
    assert s.foundry_default_endpoint == "https://x.services.ai.azure.com"


@pytest.mark.parametrize(
    "var,value",
    [("AUTH_MODE", "magic"), ("PORT", "0"), ("FOUNDRY_DEFAULT_ENDPOINT", "not-a-url"), ("LOG_LEVEL", "loud")],
)
def test_settings_rejects_bad_values(monkeypatch, var, value):
    monkeypatch.setenv(var, value)
    with pytest.raises(Exception):
        Settings()


def test_secret_file_variants(monkeypatch, tmp_path):
    (tmp_path / "sec").write_text("s3cret\n")
    (tmp_path / "pp").write_text("proxy-pass\n")
    monkeypatch.setenv("AZURE_CLIENT_SECRET_FILE", str(tmp_path / "sec"))
    monkeypatch.setenv("PROXY_PASSWORD_FILE", str(tmp_path / "pp"))
    s = Settings()
    assert s.azure_client_secret.get_secret_value() == "s3cret"
    assert s.proxy_password.get_secret_value() == "proxy-pass"
    assert "s3cret" not in repr(s)


def test_secret_file_missing_is_clear(monkeypatch, tmp_path):
    monkeypatch.setenv("PROXY_PASSWORD_FILE", str(tmp_path / "nope"))
    with pytest.raises(Exception, match="PROXY_PASSWORD_FILE"):
        Settings()


def test_client_api_keys(monkeypatch, tmp_path):
    f = tmp_path / "keys.txt"
    f.write_text("# team keys\nfp-b  # bob\n\nfp-c\nfp-a\n")
    monkeypatch.setenv("PROXY_API_KEYS", "fp-a, fp-a2 ,,")
    monkeypatch.setenv("PROXY_API_KEYS_FILE", str(f))
    from foundryproxy.clientauth import ClientKeys

    keys = ClientKeys.from_settings(Settings())
    assert [k.decode() for k in keys._keys] == ["fp-a", "fp-a2", "fp-b", "fp-c"]


# --- ${VAR} expansion -------------------------------------------------------------


def test_expand_vars():
    env = {"EP": "https://eu.example", "EMPTY": ""}
    data = {"a": "${EP}/x", "b": ["${MISSING:-fallback}", "$${EP}"], "c": 5, "d": "${EMPTY:-dflt}"}
    assert expand_vars(data, env) == {"a": "https://eu.example/x", "b": ["fallback", "${EP}"], "c": 5, "d": "dflt"}


def test_expand_vars_missing_is_error():
    with pytest.raises(ConfigError, match=r"\$\{NOPE\}"):
        expand_vars({"endpoints": {"x": {"url": "${NOPE}"}}}, {})


# --- registry ---------------------------------------------------------------


def test_registry_resolves_everything():
    reg = build_registry(_copy(GOOD))
    sonnet = reg.lookup("sonnet")
    assert sonnet.name == "claude-sonnet-4-5"
    assert sonnet.base_url == "https://res.services.ai.azure.com"
    assert sonnet.scope == DEFAULT_SCOPE
    gpt = reg.lookup("gpt-4o")
    assert gpt.scope == "https://example/.default"  # endpoint scope override
    assert reg.lookup("unknown") is None
    assert reg.lookup("unknown", family="openai").name == "gpt-4o"
    assert reg.lookup(None, family="anthropic").name == "claude-sonnet-4-5"
    assert reg.names("openai") == ["gpt-4o", "gpt-4o-legacy"]


def test_endpoint_resolution_order():
    raw = {
        "endpoints": {"named": {"url": "https://named.example"}},
        "models": [
            {"name": "a", "family": "openai", "style": "azure-openai-v1", "deployment": "d",
             "url": "https://literal.example", "endpoint": "named"},
            {"name": "b", "family": "openai", "style": "azure-openai-v1", "deployment": "d", "endpoint": "named"},
            {"name": "c", "family": "openai", "style": "azure-openai-v1", "deployment": "d",
             "endpoint": "https://inline.example/"},
            {"name": "d", "family": "openai", "style": "azure-openai-v1", "deployment": "d"},
        ],
    }
    reg = build_registry(raw, default_endpoint="https://default.example")
    assert [reg.lookup(n).base_url for n in "abcd"] == [
        "https://literal.example",
        "https://named.example",
        "https://inline.example",
        "https://default.example",
    ]


def test_placeholders_in_models_yaml():
    raw = {"endpoints": {"eu": {"url": "${FOUNDRY_EU}"}},
           "models": [{"name": "m", "family": "anthropic", "style": "anthropic-foundry", "endpoint": "eu", "deployment": "x"}]}
    reg = build_registry(raw, env={"FOUNDRY_EU": "https://eu.services.ai.azure.com"})
    assert reg.lookup("m").base_url == "https://eu.services.ai.azure.com"


@pytest.mark.parametrize(
    "mutate,message",
    [
        (lambda d: d["models"].append(dict(d["models"][1])), "used twice"),
        (lambda d: d["models"][1].update(aliases=["sonnet"]), "used twice"),
        (lambda d: d["models"][0].update(style="something"), "style"),
        (lambda d: d["models"][0].update(style="azure-openai-v1"), "cannot be used with family"),
        (lambda d: d["models"][2].pop("api_version"), "api_version is required"),
        (lambda d: d["models"][0].update(endpoint="nowhere"), "not a named endpoint"),
        (lambda d: d["models"][0].pop("endpoint"), "FOUNDRY_DEFAULT_ENDPOINT is empty"),
        (lambda d: d["default_model"].update(openai="ghost"), "not a defined model"),
        (lambda d: d["default_model"].update(openai="sonnet"), "is a anthropic model"),
        (lambda d: d["endpoints"]["aoai-eu"].update(url="ftp://x"), "not a valid http"),
        (lambda d: d["models"][0].update(colour="blue"), "colour"),
    ],
)
def test_validation_errors(mutate, message):
    raw = _copy(GOOD)
    mutate(raw)
    with pytest.raises(ConfigError, match=message):
        build_registry(raw)


def test_example_file_is_valid():
    reg = load_models_file(ROOT / "models.example.yaml", env={})
    assert reg.names()


def test_missing_and_bad_yaml(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_models_file(tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("models: [unclosed\n")
    with pytest.raises(ConfigError, match="not valid YAML"):
        load_models_file(bad)


# --- reload -----------------------------------------------------------------


def _write(path: Path, data) -> None:
    path.write_text(yaml.safe_dump(data))


def test_reload_keeps_last_good(tmp_path, caplog):
    p = tmp_path / "models.yaml"
    _write(p, GOOD)
    store = ModelStore(p)
    store.load_initial()
    assert store.check_for_change() is False  # unchanged

    broken = _copy(GOOD)
    broken["models"][0]["style"] = "nonsense"
    _write(p, broken)
    with caplog.at_level(logging.ERROR):
        assert store.check_for_change() is False
    assert "keeping previous config" in caplog.text
    assert store.registry.lookup("sonnet") is not None
    caplog.clear()
    assert store.check_for_change() is False  # same broken file: no repeated error
    assert caplog.text == ""

    fixed = _copy(GOOD)
    fixed["models"].append({"name": "new", "family": "openai", "style": "azure-openai-v1",
                            "endpoint": "aoai-eu", "deployment": "n"})
    _write(p, fixed)
    assert store.check_for_change() is True
    assert store.registry.lookup("new") is not None


def test_initial_load_invalid_is_fatal(tmp_path):
    p = tmp_path / "models.yaml"
    p.write_text("models: 5\n")
    with pytest.raises(ConfigError):
        ModelStore(p).load_initial()


async def test_watch_and_sighup(tmp_path):
    p = tmp_path / "models.yaml"
    _write(p, GOOD)
    store = ModelStore(p)
    store.load_initial()
    task = asyncio.create_task(store.watch(interval=0.05))
    try:
        updated = _copy(GOOD)
        updated["models"][1]["name"] = "gpt-4o-renamed"
        updated["default_model"]["openai"] = "gpt-4o-renamed"
        _write(p, updated)
        for _ in range(40):
            await asyncio.sleep(0.05)
            if store.registry.lookup("gpt-4o-renamed"):
                break
        assert store.registry.lookup("gpt-4o-renamed") is not None
    finally:
        task.cancel()

    # SIGHUP forces a reload even when the poller isn't running
    store.install_sighup()
    _write(p, GOOD)
    os.kill(os.getpid(), signal.SIGHUP)
    for _ in range(40):
        await asyncio.sleep(0.05)
        if store.registry.lookup("gpt-4o"):
            break
    assert store.registry.lookup("gpt-4o") is not None
    asyncio.get_running_loop().remove_signal_handler(signal.SIGHUP)

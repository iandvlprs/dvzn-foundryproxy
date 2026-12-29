from __future__ import annotations

import logging
import ssl
from urllib.parse import unquote, urlsplit

import httpx
import pytest

from foundryproxy.config import Settings
from foundryproxy.proxy import (
    NoProxyMatcher,
    ProxyConfig,
    ProxyConfigError,
    ProxyRoutingTransport,
    build_proxy_url,
    explain_proxy_error,
    mask_proxy_url,
)
from foundryproxy.tls import TLSSetup, create_upstream_client, log_network_summary

# --- URL building -------------------------------------------------------------


def test_empty_means_direct():
    assert build_proxy_url("", "HTTPS_PROXY") == ""
    cfg = ProxyConfig.from_values()
    assert not cfg.enabled
    assert cfg.proxy_for("https", "example.com") == ""


@pytest.mark.parametrize("user,pwd", [("jdoe", "s3cret"), ("DOMAIN\\j.doe@corp", "p@ss:w/rd#1%?& ")])
def test_credentials_are_url_encoded(user, pwd):
    url = build_proxy_url("http://proxy.corp.example:8080", "HTTPS_PROXY", user, pwd)
    parts = urlsplit(url)
    assert parts.hostname == "proxy.corp.example" and parts.port == 8080
    assert unquote(parts.username) == user
    assert unquote(parts.password) == pwd
    # httpx must parse it back to the same credentials
    proxy = httpx.Proxy(url)
    assert proxy.raw_auth == (user.encode(), pwd.encode())


def test_explicit_credentials_win_over_url():
    url = build_proxy_url("http://old:old@proxy:3128", "HTTPS_PROXY", "new", "pw")
    assert url == "http://new:pw@proxy:3128"


def test_credentials_in_url_are_kept():
    assert build_proxy_url("http://a%40b:c@proxy:3128/", "HTTPS_PROXY") == "http://a%40b:c@proxy:3128"


def test_ipv6_proxy():
    assert build_proxy_url("http://[fd00::1]:3128", "HTTPS_PROXY", "u", "p") == "http://u:p@[fd00::1]:3128"


@pytest.mark.parametrize(
    "raw,needle",
    [
        ("proxy.corp:8080", "has no scheme"),
        ("socks5://proxy:1080", "not supported"),
        ("http://:8080", "no host"),
        ("http://proxy:99999", "invalid port"),
        ("http://proxy:8080/path", "without a path"),
    ],
)
def test_malformed_urls_fail_fast(raw, needle):
    with pytest.raises(ProxyConfigError, match=needle) as exc:
        build_proxy_url(raw, "HTTPS_PROXY")
    assert "HTTPS_PROXY" in str(exc.value) or "scheme" in str(exc.value)


def test_password_without_username():
    with pytest.raises(ProxyConfigError, match="PROXY_USERNAME"):
        build_proxy_url("http://proxy:3128", "HTTPS_PROXY", "", "pw")


def test_masking():
    assert mask_proxy_url("http://jdoe:secret@proxy:8080") == "http://jdoe:****@proxy:8080"
    assert mask_proxy_url("http://jdoe@proxy:8080") == "http://jdoe@proxy:8080"
    assert mask_proxy_url("http://proxy:8080") == "http://proxy:8080"
    assert mask_proxy_url("http://u:p%40ss@word@proxy:1") == "http://u:****@proxy:1"
    assert mask_proxy_url("") == ""


# --- NO_PROXY -------------------------------------------------------------------


def test_loopback_always_added():
    cfg = ProxyConfig.from_values(https_proxy="http://p:1", no_proxy=".corp.example")
    assert cfg.no_proxy == [".corp.example", "localhost", "127.0.0.1"]
    assert cfg.added_loopback
    assert not ProxyConfig.from_values(no_proxy="localhost,127.0.0.1").added_loopback


@pytest.mark.parametrize(
    "host,port,expected",
    [
        ("localhost", 443, True),
        ("127.0.0.1", 8080, True),
        ("corp.example", 443, True),
        ("api.corp.example", 443, True),
        ("deep.api.corp.example", 443, True),
        ("notcorp.example", 443, False),
        ("internal.lan", 443, True),
        ("x.internal.lan", 443, True),
        ("10.1.2.3", 443, True),
        ("11.1.2.3", 443, False),
        ("special.example", 8443, True),
        ("special.example", 443, False),
        ("fd00::5", 443, True),
        ("login.microsoftonline.com", 443, False),
        ("CORP.EXAMPLE.", 443, True),
    ],
)
def test_no_proxy_matching(host, port, expected):
    m = NoProxyMatcher.from_string(".corp.example, *.internal.lan;10.0.0.0/8 special.example:8443,fd00::/8")
    assert m.matches(host, port) is expected


def test_no_proxy_star_and_bad_cidr(caplog):
    assert NoProxyMatcher.from_string("*").matches("anything.example", 443)
    with caplog.at_level(logging.WARNING):
        m = NoProxyMatcher.from_string("10.0.0.0/99")
    assert "not a valid CIDR" in caplog.text
    assert not m.matches("10.0.0.1", 443)


# --- environment export ------------------------------------------------------------


def test_env_both_cases_and_apply():
    cfg = ProxyConfig.from_values(http_proxy="http://p:3128", https_proxy="http://p:3128", username="u", password="pw")
    env = {"https_proxy": "stale", "unrelated": "x"}
    cfg.apply_to_environ(env)
    for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        assert env[k] == "http://u:pw@p:3128"
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1"
    assert env["unrelated"] == "x"

    ProxyConfig.from_values().apply_to_environ(env)  # direct: proxy vars removed
    assert "https_proxy" not in env and "HTTPS_PROXY" not in env
    assert env["NO_PROXY"] == "localhost,127.0.0.1"


def test_azure_identity_and_az_cli_see_proxy(monkeypatch):
    """azure-identity's requests transport and the `az` subprocess both read the process environment."""
    import os
    import subprocess
    import sys

    import requests.utils

    cfg = ProxyConfig.from_values(https_proxy="http://proxy.corp:3128", no_proxy=".corp.example")
    for k in list(cfg.env()):
        monkeypatch.delenv(k, raising=False)
    cfg.apply_to_environ()
    try:
        assert requests.utils.get_environ_proxies("https://login.microsoftonline.com/x")["https"] == "http://proxy.corp:3128"
        assert requests.utils.get_environ_proxies("https://vault.corp.example/x") == {}
        child = subprocess.run(
            [sys.executable, "-c", "import os;print(os.environ['https_proxy'], os.environ['NO_PROXY'])"],
            capture_output=True, text=True, check=True,
        )
        assert child.stdout.split() == ["http://proxy.corp:3128", ".corp.example,localhost,127.0.0.1"]
    finally:
        for k in cfg.env():
            os.environ.pop(k, None)


def test_settings_integration(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    monkeypatch.setenv("PROXY_USERNAME", "jdoe")
    monkeypatch.setenv("PROXY_PASSWORD", "pa:ss")
    monkeypatch.setenv("NO_PROXY", ".corp")
    cfg = ProxyConfig.from_settings(Settings())
    assert cfg.https_proxy == "http://jdoe:pa%3Ass@proxy:3128"
    assert cfg.http_proxy == ""
    assert cfg.proxy_for("https", "login.microsoftonline.com", 443) == cfg.https_proxy
    assert cfg.proxy_for("https", "x.corp", 443) == ""
    assert cfg.proxy_for("http", "example.com", 80) == ""  # no HTTP_PROXY set


def test_startup_log_masks_credentials(caplog):
    cfg = ProxyConfig.from_values(https_proxy="http://jdoe:topsecret@proxy:3128", no_proxy=".corp")
    with caplog.at_level(logging.INFO):
        log_network_summary(TLSSetup(ssl.create_default_context(), "test"), cfg)
    assert "topsecret" not in caplog.text
    assert "http://jdoe:****@proxy:3128" in caplog.text
    assert "added localhost,127.0.0.1" in caplog.text


# --- routing transport (unit) -------------------------------------------------------


def test_transport_route_decision():
    cfg = ProxyConfig.from_values(https_proxy="http://p:3128", no_proxy=".corp,10.0.0.0/8")
    t = ProxyRoutingTransport(cfg)
    assert t.route(httpx.URL("https://res.services.ai.azure.com/x")) == "https"
    assert t.route(httpx.URL("https://api.corp/x")) == "direct"
    assert t.route(httpx.URL("https://10.2.3.4/x")) == "direct"
    assert t.route(httpx.URL("http://plain.example/")) == "direct"  # no HTTP_PROXY


# --- integration: real CONNECT proxy in-process ------------------------------------


def _client(cfg: ProxyConfig, cafile) -> httpx.AsyncClient:
    ctx = ssl.create_default_context(cafile=str(cafile))
    settings = Settings()
    return create_upstream_client(settings, tls=TLSSetup(ctx, "test CA"), proxy=cfg)


async def test_through_proxy_without_auth(pki, origin, connect_proxy):
    cfg = ProxyConfig.from_values(https_proxy=f"http://127.0.0.1:{connect_proxy.port}")
    # The test origin is on loopback, which is always in NO_PROXY; clear it so the proxy is used.
    cfg.no_proxy = []
    async with _client(cfg, pki.root_pem) as client:
        r = await client.get(f"https://127.0.0.1:{origin}/")
    assert r.status_code == 200 and r.text == "hello from origin"
    assert connect_proxy.tunnels == [f"127.0.0.1:{origin}"]


async def test_through_proxy_with_basic_auth(pki, origin, auth_proxy):
    cfg = ProxyConfig.from_values(
        https_proxy=f"http://127.0.0.1:{auth_proxy.port}", username=auth_proxy.username, password=auth_proxy.password
    )
    cfg.no_proxy = []
    async with _client(cfg, pki.root_pem) as client:
        r = await client.get(f"https://127.0.0.1:{origin}/")
    assert r.status_code == 200
    assert auth_proxy.tunnels == [f"127.0.0.1:{origin}"]


async def test_proxy_407_gives_clear_error(pki, origin, auth_proxy):
    cfg = ProxyConfig.from_values(https_proxy=f"http://127.0.0.1:{auth_proxy.port}")
    cfg.no_proxy = []
    async with _client(cfg, pki.root_pem) as client:
        with pytest.raises(httpx.ProxyError) as exc:
            await client.get(f"https://127.0.0.1:{origin}/")
    advice = explain_proxy_error(exc.value)
    assert "PROXY_USERNAME" in advice and "407" in advice
    assert auth_proxy.rejected == 1 and auth_proxy.tunnels == []


async def test_wrong_password_also_407(pki, origin, auth_proxy):
    cfg = ProxyConfig.from_values(https_proxy=f"http://127.0.0.1:{auth_proxy.port}", username=auth_proxy.username, password="nope")
    cfg.no_proxy = []
    async with _client(cfg, pki.root_pem) as client:
        with pytest.raises(httpx.ProxyError, match="407"):
            await client.get(f"https://127.0.0.1:{origin}/")


async def test_no_proxy_bypasses_proxy(pki, origin, connect_proxy):
    cfg = ProxyConfig.from_values(https_proxy=f"http://127.0.0.1:{connect_proxy.port}")  # loopback auto-added
    async with _client(cfg, pki.root_pem) as client:
        r = await client.get(f"https://127.0.0.1:{origin}/")
    assert r.status_code == 200
    assert connect_proxy.tunnels == []  # went direct


async def test_unreachable_proxy_advice(pki, origin):
    cfg = ProxyConfig.from_values(https_proxy="http://127.0.0.1:1")
    cfg.no_proxy = []
    async with _client(cfg, pki.root_pem) as client:
        with pytest.raises(httpx.ProxyError) as exc:
            await client.get(f"https://127.0.0.1:{origin}/")
    advice = explain_proxy_error(exc.value)
    assert "Could not reach the proxy server" in advice and "127.0.0.1:1" in advice

from __future__ import annotations

import logging
import ssl

import httpx
import pytest

import foundryproxy.tls as tls_mod
from foundryproxy.config import Settings
from foundryproxy.proxy import ProxyConfig
from foundryproxy.tls import INSECURE_WARNING, TLSSetup, build_tls, create_upstream_client, inject_truststore


def test_default_uses_truststore():
    import truststore

    setup = build_tls()
    assert isinstance(setup.context, truststore.SSLContext)
    assert "truststore" in setup.source
    assert setup.context.verify_mode == ssl.CERT_REQUIRED
    assert not setup.insecure


def test_fallback_to_ssl_cert_file(monkeypatch, pki):
    def boom():
        raise ImportError("no truststore here")

    monkeypatch.setattr(tls_mod, "_truststore_context", boom)
    monkeypatch.setenv("SSL_CERT_FILE", str(pki.root_pem))
    setup = build_tls()
    assert isinstance(setup.context, ssl.SSLContext)
    assert str(pki.root_pem) in setup.source
    subjects = [dict(x[0] for x in c["subject"]).get("commonName") for c in setup.context.get_ca_certs()]
    assert pki.root_cn in subjects


@pytest.mark.skipif(not hasattr(ssl, "VERIFY_X509_STRICT"), reason="needs VERIFY_X509_STRICT")
@pytest.mark.parametrize("use_truststore", [True, False])
def test_relax_x509_strict(monkeypatch, use_truststore):
    if not use_truststore:
        monkeypatch.setattr(tls_mod, "_truststore_context", lambda: (_ for _ in ()).throw(ImportError()))
    strict = ssl.VERIFY_X509_STRICT
    # Simulate the Python 3.13+ default (flag on) so the test means the same on 3.12.
    real_create = ssl.create_default_context

    def create_strict(*a, **kw):
        ctx = real_create(*a, **kw)
        ctx.verify_flags |= strict
        return ctx

    monkeypatch.setattr(ssl, "create_default_context", create_strict)
    if use_truststore:
        import truststore

        real_ts = tls_mod._truststore_context

        def ts_strict():
            ctx = real_ts()
            ctx.verify_flags |= strict
            return ctx

        monkeypatch.setattr(tls_mod, "_truststore_context", ts_strict)
        assert isinstance(ts_strict(), truststore.SSLContext)

    off = build_tls(relax_x509_strict=False)
    assert off.context.verify_flags & strict
    on = build_tls(relax_x509_strict=True)
    assert not on.context.verify_flags & strict
    assert on.relaxed_strict and "VERIFY_X509_STRICT cleared" in on.describe()


def test_insecure_logs_loudly(caplog):
    with caplog.at_level(logging.WARNING):
        setup = build_tls(insecure_skip_verify=True)
    assert setup.insecure and setup.context.verify_mode == ssl.CERT_NONE
    assert INSECURE_WARNING in caplog.text
    assert "VERIFICATION DISABLED" in setup.describe()


def test_from_settings(monkeypatch):
    monkeypatch.setenv("TLS_INSECURE_SKIP_VERIFY", "true")
    assert TLSSetup.from_settings(Settings()).insecure
    monkeypatch.setenv("TLS_INSECURE_SKIP_VERIFY", "false")
    assert not TLSSetup.from_settings(Settings()).insecure


def test_inject_truststore_idempotent():
    assert inject_truststore() is True
    assert inject_truststore() is True


async def test_client_timeouts_and_no_trust_env(monkeypatch):
    monkeypatch.setenv("UPSTREAM_CONNECT_TIMEOUT", "3")
    monkeypatch.setenv("UPSTREAM_READ_TIMEOUT", "42")
    async with create_upstream_client(Settings(), proxy=ProxyConfig.from_values()) as client:
        assert client.timeout.connect == 3
        assert client.timeout.read == 42
        assert client.trust_env is False


async def test_verifies_with_corporate_ca(pki, origin):
    """With the right CA the request works; without it, it fails. That is the whole point of the TLS setup."""
    good = TLSSetup(ssl.create_default_context(cafile=str(pki.root_pem)), "test")
    async with create_upstream_client(Settings(), tls=good, proxy=ProxyConfig.from_values()) as client:
        assert (await client.get(f"https://127.0.0.1:{origin}/")).status_code == 200

    async with create_upstream_client(Settings(), tls=build_tls(), proxy=ProxyConfig.from_values()) as client:
        with pytest.raises(httpx.ConnectError, match="CERTIFICATE_VERIFY_FAILED"):
            await client.get(f"https://127.0.0.1:{origin}/")


async def test_insecure_warns_per_request(origin, caplog):
    setup = build_tls(insecure_skip_verify=True)
    async with create_upstream_client(Settings(), tls=setup, proxy=ProxyConfig.from_values()) as client:
        with caplog.at_level(logging.WARNING):
            caplog.clear()
            await client.get(f"https://127.0.0.1:{origin}/")
            await client.get(f"https://127.0.0.1:{origin}/")
    assert caplog.text.count("request to 127.0.0.1") == 2

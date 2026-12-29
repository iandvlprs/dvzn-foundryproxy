"""Python 3.13's VERIFY_X509_STRICT and TLS_RELAX_X509_STRICT, with a real handshake.

Many corporate interception CAs don't mark Basic Constraints as critical. Python 3.13+
rejects them by default; TLS_RELAX_X509_STRICT=true clears the flag. On 3.12 (the pinned
version) the flag is off, so both work. Run these under 3.13 with scripts/test-py313.sh.
"""

from __future__ import annotations

import ssl
import sys

import httpx
import pytest

import foundryproxy.tls as tls_mod
from foundryproxy.config import Settings
from foundryproxy.proxy import ProxyConfig
from foundryproxy.tls import build_tls, create_upstream_client
from tests.helpers.pki import make_pki
from tests.helpers.servers import https_origin

STRICT_BY_DEFAULT = sys.version_info >= (3, 13)


@pytest.fixture(scope="module")
def lax_pki(tmp_path_factory):
    return make_pki(tmp_path_factory.mktemp("laxpki"), root_cn="Lax Corp Root CA", ca_bc_critical=False)


@pytest.fixture
def lax_origin(lax_pki):
    with https_origin(lax_pki.chain_pem, lax_pki.leaf_key) as port:
        yield port


@pytest.fixture
def ca_file_only(monkeypatch, lax_pki):
    """Use the SSL_CERT_FILE path (the stdlib defaults, flags included) with the lax corporate root."""
    monkeypatch.setattr(tls_mod, "_truststore_context", lambda: (_ for _ in ()).throw(ImportError("test")))
    monkeypatch.setenv("SSL_CERT_FILE", str(lax_pki.root_pem))


async def _get(setup, port) -> int:
    async with create_upstream_client(Settings(), tls=setup, proxy=ProxyConfig.from_values()) as client:
        return (await client.get(f"https://127.0.0.1:{port}/")).status_code


async def test_relaxed_always_works(ca_file_only, lax_origin):
    setup = build_tls(relax_x509_strict=True)
    assert not setup.context.verify_flags & getattr(ssl, "VERIFY_X509_STRICT", 0)
    assert await _get(setup, lax_origin) == 200


async def test_default_matches_python_version(ca_file_only, lax_origin):
    setup = build_tls()
    if STRICT_BY_DEFAULT:
        with pytest.raises(httpx.ConnectError, match="(?i)basic constraints|CERTIFICATE_VERIFY_FAILED"):
            await _get(setup, lax_origin)
    else:
        assert await _get(setup, lax_origin) == 200


def test_running_python_version_is_reported():
    print(f"\nPython {sys.version.split()[0]}, strict by default: {STRICT_BY_DEFAULT}")

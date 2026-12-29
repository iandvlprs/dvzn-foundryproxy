"""The doctor's less common paths (bad input, broken networks, odd answers)."""

from __future__ import annotations

import asyncio
import datetime as dt
import socket
import ssl
import subprocess
import sys
import threading

import pytest

from foundryproxy import doctor
from foundryproxy.auth import AuthConfigError
from foundryproxy.config import Settings
from foundryproxy.doctor import Report
from foundryproxy.logging import install_redaction, redactor
from foundryproxy.proxy import ProxyConfig
from foundryproxy.tls import build_tls


@pytest.fixture(autouse=True)
def _redact():
    install_redaction()
    yield
    redactor.clear()


def _report() -> tuple[Report, list[str]]:
    out: list[str] = []
    return Report(out.append), out


class OneShotServer:
    """Accepts one connection, sends ``reply`` (maybe nothing) and closes."""

    def __init__(self, reply: bytes = b"") -> None:
        self.reply = reply
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                conn.recv(4096)
                if self.reply:
                    conn.sendall(self.reply)
            finally:
                conn.close()

    def close(self) -> None:
        self.sock.close()


@pytest.fixture
def server_factory():
    servers = []

    def make(reply: bytes = b"") -> OneShotServer:
        s = OneShotServer(reply)
        servers.append(s)
        return s

    yield make
    for s in servers:
        s.close()


# --- environment ---------------------------------------------------------------------------------


def test_unreadable_ca_file_and_no_corporate_cas(monkeypatch, tmp_path):
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    monkeypatch.setattr(doctor, "CERT_DIRS", ())
    r, out = _report()
    doctor.check_environment(r, Settings(extra_ca_dir=tmp_path / "none"), build_tls())
    text = "\n".join(out)
    assert "missing.pem can't be read" in text
    assert "no corporate CA files installed" in text


def test_python_version_other_than_312_warns(monkeypatch):
    monkeypatch.setattr(sys, "version_info", (3, 13, 0, "final", 0))
    r, out = _report()
    doctor.check_environment(r, Settings(), build_tls())
    assert "isn't the pinned 3.12" in "\n".join(out) and r.counts["WARN"] >= 1


def test_proxy_section_mentions_added_loopback():
    proxy = ProxyConfig.from_settings(Settings(https_proxy="http://proxy.corp:3128", no_proxy="internal.corp"))
    r, out = _report()
    doctor.check_proxy(r, proxy)
    text = "\n".join(out)
    if proxy.added_loopback:
        assert "were added automatically" in text
    assert "proxy.corp" in text


# --- tunnels, TLS and hints ----------------------------------------------------------------------


def test_proxy_that_hangs_up_without_answering(server_factory):
    s = server_factory(b"")
    sock, status, line = doctor.open_tunnel("example.com", 443, f"http://127.0.0.1:{s.port}", 3)
    assert sock is None and status == 0 and line == ""


def test_proxy_with_a_garbage_status_line(server_factory):
    s = server_factory(b"WHAT\r\n\r\n")
    sock, status, line = doctor.open_tunnel("example.com", 443, f"http://127.0.0.1:{s.port}", 3)
    assert sock is None and status == 0 and line == "WHAT"
    res = doctor.check_endpoint("example.com", 443, f"http://127.0.0.1:{s.port}", ssl.create_default_context(), 3)
    assert not res.tls_ok and "WHAT" in res.error


def test_ipv6_target_is_bracketed(server_factory):
    s = server_factory(b"HTTP/1.1 403 Forbidden\r\n\r\n")
    sock, status, _ = doctor.open_tunnel("::1", 443, f"http://127.0.0.1:{s.port}", 3)
    assert sock is None and status == 403


def test_server_that_drops_tls_and_chain_cannot_be_fetched(server_factory):
    s = server_factory(b"not tls at all\r\n")
    res = doctor.check_endpoint("127.0.0.1", s.port, "", ssl.create_default_context(), 3)
    assert not res.tls_ok and res.error.startswith("TLS failed")
    assert res.chain and "could not fetch the chain" in res.chain[0]


def test_tls_oserror_is_reported(server_factory):
    s = server_factory(b"")

    class BrokenCtx:
        def wrap_socket(self, sock, server_hostname=None):
            sock.close()
            raise ConnectionResetError("reset by peer")

    res = doctor.check_endpoint("127.0.0.1", s.port, "", BrokenCtx(), 3)
    assert res.error == "TLS failed: ConnectionResetError: reset by peer"


@pytest.mark.parametrize("error, expected", [
    ("certificate verify failed: Basic Constraints of CA cert not marked critical", "TLS_RELAX_X509_STRICT"),
    ("self-signed certificate in certificate chain", "fetch-corp-certs.sh"),
    ("Hostname mismatch, certificate is not valid for 'x'", "endpoint URL"),
    ("certificate has expired", "expired"),
    ("something else", ""),
])
def test_tls_hints(error, expected):
    hint = doctor.tls_hint(error)
    assert (expected in hint) if expected else hint == ""


def test_describe_cert_without_basic_constraints():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "leaf")]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "issuer")]))
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(now).not_valid_after(now + dt.timedelta(days=1))
            .sign(key, hashes.SHA256()))
    text = doctor._describe_der(cert.public_bytes(serialization.Encoding.DER))
    assert text.startswith("server: subject=CN=leaf")


# --- targets -------------------------------------------------------------------------------------


def test_targets_skip_urls_without_a_host_and_empty_list_warns():
    targets = doctor.endpoint_targets(Settings(), None, ["https://"])
    assert [t[0] for t in targets] == ["Entra login"]
    r, out = _report()
    doctor.check_endpoints(r, [], ProxyConfig.from_settings(Settings()), ssl.create_default_context(), 1)
    assert "no endpoints to check" in out[-1]


# --- sign-in settings, tokens, az ----------------------------------------------------------------


def test_shown_hides_secrets_and_shortens_ids():
    assert doctor._shown("AZURE_CLIENT_SECRET", "s3cret") == "set (hidden)"
    assert doctor._shown("AZURE_TENANT_ID", "12345678-abcd-ef00") == "1234…ef00"
    assert doctor._shown("AZURE_AUTHORITY_HOST", "login.example") == "login.example"


def test_jwt_claims_of_a_non_jwt_are_empty():
    assert doctor._jwt_claims("opaque-token") == {}


def test_token_timeout_is_a_failure():
    class Slow:
        closed = False

        async def get_token(self, scope):
            await asyncio.sleep(5)

        async def aclose(self):
            Slow.closed = True

    r, out = _report()
    doctor.check_tokens(r, Slow(), ["scope-a"], 0.05)
    assert r.failed and "no token after" in "\n".join(out) and Slow.closed


def test_az_account_missing_timeout_and_bad_json():
    r, out = _report()
    doctor.check_az_account(r, which=lambda _: None)
    assert "Azure CLI not installed" in "\n".join(out) and "Install the Azure CLI" in out[-1]

    def timeout(*a, **k):
        raise subprocess.TimeoutExpired("az", 1)

    r, out = _report()
    doctor.check_az_account(r, runner=timeout, which=lambda _: "/usr/bin/az", timeout=1)
    assert "no answer after 1s" in out[-1]

    junk = subprocess.CompletedProcess([], 0, stdout="not json", stderr="")
    r, out = _report()
    doctor.check_az_account(r, runner=lambda *a, **k: junk, which=lambda _: "/usr/bin/az")
    assert "unexpected output" in out[-1] and not r.failed


def test_scopes_from_models():
    from types import SimpleNamespace

    assert doctor._scopes(None) == [doctor.DEFAULT_SCOPE]
    store = SimpleNamespace(registry=SimpleNamespace(models=[SimpleNamespace(scope="a"), SimpleNamespace(scope="b"),
                                                             SimpleNamespace(scope="a")]))
    assert doctor._scopes(store) == ["a", "b"]


# --- run() ---------------------------------------------------------------------------------------


@pytest.fixture
def quiet_run(monkeypatch, tmp_path):
    models = tmp_path / "models.yaml"
    models.write_text("models: []\n")
    monkeypatch.setenv("MODELS_FILE", str(models))
    monkeypatch.setattr(doctor, "inject_truststore", lambda *a: True)
    monkeypatch.setattr(doctor, "check_endpoints", lambda *a, **k: None)


def test_run_with_invalid_settings(monkeypatch):
    monkeypatch.setenv("PORT", "not-a-number")
    out: list[str] = []
    assert doctor.run([], write=out.append) == 2
    assert "settings are invalid" in "\n".join(out)


def test_run_with_invalid_proxy(monkeypatch, quiet_run):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.corp:notaport")
    out: list[str] = []
    assert doctor.run([], write=out.append) == 2
    assert "proxy settings" in "\n".join(out)


def test_run_gets_tokens_and_checks_az(monkeypatch, quiet_run):
    calls = []

    class Ok:
        async def get_token(self, scope):
            return "opaque"

        async def aclose(self):
            pass

    monkeypatch.setenv("AUTH_MODE", "azure_cli")
    monkeypatch.setattr("foundryproxy.auth.build_token_provider", lambda s, validate=False: Ok())
    monkeypatch.setattr(doctor, "check_az_account", lambda r: calls.append("az"))
    monkeypatch.setattr(doctor, "check_auth_settings", lambda r, s: None)
    out: list[str] = []
    assert doctor.run([], write=out.append) == 0
    assert "token OK" in "\n".join(out) and calls == ["az"]


def test_run_when_sign_in_cannot_be_set_up(monkeypatch, quiet_run):
    def broken(s, validate=False):
        raise AuthConfigError("AZURE_CLIENT_ID is missing")

    monkeypatch.setenv("AUTH_MODE", "managed_identity")
    monkeypatch.setattr("foundryproxy.auth.build_token_provider", broken)
    out: list[str] = []
    assert doctor.run([], write=out.append) == 1
    assert "can't set up sign-in" in "\n".join(out)


def test_main_calls_run(monkeypatch):
    monkeypatch.setattr(doctor, "run", lambda: 7)
    assert doctor.main() == 7

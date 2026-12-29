"""foundryproxy-doctor."""

from __future__ import annotations

import json
import ssl
import subprocess

import pytest

from foundryproxy import doctor
from foundryproxy.auth import AuthError, AuthPending
from foundryproxy.config import Settings
from foundryproxy.doctor import (
    Report,
    check_auth_settings,
    check_az_account,
    check_endpoint,
    check_environment,
    check_tokens,
    endpoint_targets,
    report_endpoint,
    run,
)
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


def _ctx(pki=None) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if pki is not None:
        ctx.load_verify_locations(cafile=str(pki.root_pem))
    return ctx


# --- 1. environment ------------------------------------------------------------------------------


def test_environment_versions_and_ca_source(monkeypatch, tmp_path, pki):
    monkeypatch.setenv("SSL_CERT_FILE", str(pki.root_pem))
    certs = tmp_path / "certs"
    certs.mkdir()
    (certs / "corp-root.crt").write_bytes(pki.root_pem.read_bytes())
    monkeypatch.setattr(doctor, "CERT_DIRS", (str(certs),))
    r, out = _report()
    check_environment(r, Settings(extra_ca_dir=certs), build_tls())
    text = "\n".join(out)
    assert "Python 3.12" in text and "OpenSSL" in text
    assert "TLS trust:" in text
    assert f"SSL_CERT_FILE={pki.root_pem} (1 certificates)" in text
    assert "corp-root.crt" in text


def test_insecure_mode_is_a_failure():
    r, out = _report()
    check_environment(r, Settings(), build_tls(insecure_skip_verify=True))
    assert r.failed and "VERIFICATION DISABLED" in "\n".join(out)


# --- 2./3. proxy, CONNECT, TLS -------------------------------------------------------------------


def test_direct_tls_ok(pki, origin):
    res = check_endpoint("localhost", origin, "", _ctx(pki), 5)
    assert res.tls_ok and res.route == "direct" and res.connect_status is None
    r, out = _report()
    report_endpoint(r, "model x:", res)
    assert not r.failed and "TLS OK" in out[0]


def test_through_proxy_connect_200(pki, origin, connect_proxy):
    res = check_endpoint("localhost", origin, f"http://127.0.0.1:{connect_proxy.port}", _ctx(pki), 5)
    assert res.connect_status == 200 and res.tls_ok
    r, out = _report()
    report_endpoint(r, "model x:", res)
    assert "CONNECT 200, TLS OK" in out[0]
    assert connect_proxy.tunnels == [f"localhost:{origin}"]


def test_proxy_407_hint_and_password_masked(pki, origin, auth_proxy):
    url = f"http://j.doe%40corp:wrong-pass-123@127.0.0.1:{auth_proxy.port}"
    redactor.add_secret("wrong-pass-123")
    res = check_endpoint("localhost", origin, url, _ctx(pki), 5)
    assert res.connect_status == 407 and not res.tls_ok
    r, out = _report()
    report_endpoint(r, "model x:", res)
    text = "\n".join(out)
    assert r.failed and "CONNECT 407" in text and "PROXY_USERNAME" in text
    assert "wrong-pass-123" not in text and "****" in text


def test_proxy_with_right_login(pki, origin, auth_proxy):
    url = f"http://j.doe%40corp:p%40ss%3Aw%2Frd%231@127.0.0.1:{auth_proxy.port}"
    res = check_endpoint("localhost", origin, url, _ctx(pki), 5)
    assert res.connect_status == 200 and res.tls_ok


def test_unreachable_proxy(pki, origin):
    import socket

    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    res = check_endpoint("localhost", origin, f"http://127.0.0.1:{port}", _ctx(pki), 2)
    r, out = _report()
    report_endpoint(r, "model x:", res)
    assert r.failed and "Can't reach the proxy server" in "\n".join(out)


@pytest.mark.parametrize("via_proxy", [False, True])
def test_untrusted_ca_shows_chain_and_hint(pki, origin, connect_proxy, via_proxy):
    proxy_url = f"http://127.0.0.1:{connect_proxy.port}" if via_proxy else ""
    res = check_endpoint("localhost", origin, proxy_url, _ctx(None), 5)  # corporate root NOT trusted
    assert not res.tls_ok
    r, out = _report()
    report_endpoint(r, "model x:", res)
    text = "\n".join(out)
    assert r.failed and "TLS failed" in text
    assert "fetch-corp-certs.sh" in text
    assert "certificates presented:" in text
    assert pki.inter_cn in text and "CN=localhost" in text


def test_targets_dedupe_and_login_host(tmp_path):
    models = tmp_path / "m.yaml"
    models.write_text(
        "models:\n"
        "  - {name: a, family: openai, style: azure-openai-v1, url: \"https://x.example\", deployment: d}\n"
        "  - {name: b, family: openai, style: azure-openai-v1, url: \"https://x.example/openai/v1\", deployment: e}\n"
    )
    from foundryproxy.config import ModelStore

    store = ModelStore(models)
    store.load_initial()
    t = endpoint_targets(Settings(foundry_default_endpoint="https://y.example:8443"), store, ["https://z.example"])
    assert [(h, p) for _, h, p in t] == [("x.example", 443), ("y.example", 8443), ("z.example", 443),
                                         ("login.microsoftonline.com", 443)]
    t = endpoint_targets(Settings(azure_authority_host="login.microsoftonline.us"), None)
    assert t[-1][1] == "login.microsoftonline.us"


def test_route_follows_no_proxy():
    cfg = ProxyConfig.from_values(https_proxy="http://proxy.example:8080", no_proxy=".corp.example")
    assert cfg.proxy_for("https", "foundry.corp.example", 443) == ""
    assert cfg.proxy_for("https", "login.microsoftonline.com", 443).startswith("http://proxy.example")


# --- 4. sign-in settings -------------------------------------------------------------------------


def test_auth_settings_present_and_masked():
    s = Settings(auth_mode="service_principal_secret", azure_tenant_id="11112222-3333-4444-5555-666677778888",
                 azure_client_id="aaaabbbb-cccc-dddd-eeee-ffff00001111", azure_client_secret="super-secret-value")
    r, out = _report()
    check_auth_settings(r, s, which=lambda _: None)
    text = "\n".join(out)
    assert not r.failed
    assert "AZURE_CLIENT_SECRET is set (value hidden)" in text and "super-secret-value" not in text
    assert "1111…8888" in text and "11112222-3333" not in text


def test_auth_settings_missing():
    r, out = _report()
    check_auth_settings(r, Settings(auth_mode="service_principal_cert"), which=lambda _: None)
    text = "\n".join(out)
    assert r.failed
    assert "AZURE_TENANT_ID: missing (required)" in text
    assert "AZURE_CLIENT_CERTIFICATE_PATH: missing (required)" in text
    assert "the proxy would refuse these settings" in text


def test_azure_cli_without_az():
    r, out = _report()
    check_auth_settings(r, Settings(auth_mode="azure_cli"), which=lambda _: None)
    assert r.failed and "Azure CLI: not installed" in "\n".join(out)


# --- 5. tokens and az account show ---------------------------------------------------------------


def _jwt(claims: dict) -> str:
    import base64

    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'none'})}.{enc(claims)}.c2lnbmF0dXJl"


class Tokens:
    def __init__(self, results: dict):
        self.results = results
        self.closed = False

    async def get_token(self, scope):
        v = self.results[scope]
        if isinstance(v, Exception):
            raise v
        return v

    async def aclose(self):
        self.closed = True


def test_tokens_per_scope():
    import time

    token = _jwt({"upn": "user@corp.example", "aud": "https://cognitiveservices.azure.com", "exp": int(time.time()) + 3600})
    p = Tokens({
        "scope-ok": token,
        "scope-bad": AuthError("Could not sign in", mode="azure_cli", hint="Run `az login`."),
        "scope-pending": AuthPending(mode="device_code", verification_uri="https://microsoft.com/devicelogin",
                                     user_code="ABCD1234"),
    })
    r, out = _report()
    check_tokens(r, p, ["scope-ok", "scope-bad", "scope-pending"], 5)
    text = "\n".join(out)
    assert "scope-ok: token OK" in text and "upn=user@corp.example" in text and "valid for 59 min" in text
    assert token not in text
    assert "scope-bad: Could not sign in" in text and "az login" in text
    assert "scope-pending: sign-in needed" in text and "ABCD1234" in text
    assert r.counts["FAIL"] == 1 and r.counts["WARN"] == 1 and p.closed


def test_az_account_show_ok_and_failing():
    ok = subprocess.CompletedProcess([], 0, stdout=json.dumps(
        {"user": {"name": "user@corp.example", "type": "user"}, "tenantId": "t-1", "name": "Work sub"}), stderr="")
    r, out = _report()
    check_az_account(r, runner=lambda *a, **k: ok, which=lambda _: "/usr/bin/az")
    assert not r.failed and "user user@corp.example" in out[0] and "Work sub" in out[1]

    bad = subprocess.CompletedProcess([], 1, stdout="", stderr="ERROR: Please run 'az login' to setup account.")
    r, out = _report()
    check_az_account(r, runner=lambda *a, **k: bad, which=lambda _: "/usr/bin/az")
    assert r.failed and "az login" in "\n".join(out)


# --- end to end ----------------------------------------------------------------------------------


def test_run_end_to_end(monkeypatch, tmp_path, pki, origin):
    models = tmp_path / "models.yaml"
    models.write_text("models:\n  - {name: m, family: openai, style: azure-openai-v1, "
                      f"url: \"https://localhost:{origin}\", deployment: d}}\n")
    monkeypatch.setenv("MODELS_FILE", str(models))
    monkeypatch.setenv("AUTH_MODE", "managed_identity")
    monkeypatch.setenv("AZURE_AUTHORITY_HOST", f"https://localhost:{origin}")
    monkeypatch.setenv("PROXY_API_KEYS", "fp-doctor-key")
    monkeypatch.setattr(doctor, "inject_truststore", lambda *a: True)
    monkeypatch.setattr(doctor.TLSSetup, "from_settings",
                        classmethod(lambda cls, s: doctor.TLSSetup(_ctx(pki), "test CA")))
    out: list[str] = []
    code = run(["--no-token", "--timeout", "3"], write=out.append)
    text = "\n".join(out)
    assert code == 0, text
    assert f"model m: localhost:{origin} via direct: TLS OK" in text
    assert "all checks passed" in text
    assert "fp-doctor-key" not in text


def test_run_bad_models_file_fails(monkeypatch, tmp_path):
    bad = tmp_path / "models.yaml"
    bad.write_text("models: [oops")
    monkeypatch.setenv("MODELS_FILE", str(bad))
    monkeypatch.setenv("AUTH_MODE", "managed_identity")
    monkeypatch.setattr(doctor, "inject_truststore", lambda *a: True)
    monkeypatch.setattr(doctor, "check_endpoints", lambda *a, **k: None)
    out: list[str] = []
    assert run(["--no-token"], write=out.append) == 1
    assert "problems found" in out[-1]

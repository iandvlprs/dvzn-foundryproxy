from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import foundryproxy.auth as auth
from foundryproxy.auth import (
    AuthConfigError,
    AuthError,
    AuthPending,
    AutoTokenProvider,
    CredentialTokenProvider,
    DeviceCodeTokenProvider,
    build_token_provider,
    link_msal_cache,
    validate_auth_settings,
)
from foundryproxy.config import Settings
from foundryproxy.errors import error_body

SCOPE = "https://cognitiveservices.azure.com/.default"


class FakeCredential:
    def __init__(self, lifetime: float = 3600, fail: Exception | None = None, delay: float = 0.0) -> None:
        self.calls: list[str] = []
        self.lifetime = lifetime
        self.fail = fail
        self.delay = delay
        self.threads: set[str] = set()

    def get_token(self, *scopes, **kw):
        self.threads.add(threading.current_thread().name)
        if self.delay:
            time.sleep(self.delay)
        self.calls.append(scopes[0])
        if self.fail:
            raise self.fail
        return SimpleNamespace(token=f"tok-{len(self.calls)}-{scopes[0]}", expires_on=int(time.time() + self.lifetime))


def rsa_cert(path: Path) -> Path:
    """Service principal certificates must use RSA (RS256), like a real one from Entra."""
    import datetime as dt

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "foundryproxy-test-sp")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now).not_valid_after(now + dt.timedelta(days=1)).sign(key, hashes.SHA256()))
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    return path


def settings(**env) -> Settings:
    return Settings(**{k.lower(): v for k, v in env.items()})


# --- token cache --------------------------------------------------------------------


async def test_cache_per_scope_and_reuse():
    cred = FakeCredential()
    p = CredentialTokenProvider("azure_cli", cred)
    a = await p.get_token(SCOPE)
    assert await p.get_token(SCOPE) == a
    b = await p.get_token("https://other/.default")
    assert a != b
    assert cred.calls == [SCOPE, "https://other/.default"]
    assert p.status()["state"] == "ok"


async def test_refresh_five_minutes_before_expiry():
    cred = FakeCredential(lifetime=200)  # inside the 300 s margin: never "fresh"
    p = CredentialTokenProvider("azure_cli", cred)
    await p.get_token(SCOPE)
    await p.get_token(SCOPE)
    assert len(cred.calls) == 2
    cred.lifetime = 3600
    await p.get_token(SCOPE)
    await p.get_token(SCOPE)
    assert len(cred.calls) == 3


async def test_concurrent_requests_fetch_once_in_a_thread():
    cred = FakeCredential(delay=0.2)
    p = CredentialTokenProvider("azure_cli", cred)
    ticks = 0

    async def ticker():
        nonlocal ticks
        for _ in range(10):
            await asyncio.sleep(0.01)
            ticks += 1

    results = await asyncio.gather(*(p.get_token(SCOPE) for _ in range(20)), ticker())
    assert len(set(results[:20])) == 1
    assert len(cred.calls) == 1
    assert ticks == 10  # the event loop kept running while the credential blocked
    assert threading.main_thread().name not in cred.threads


# --- errors and hints -------------------------------------------------------------


@pytest.mark.parametrize(
    "mode,needle",
    [
        ("azure_cli", "az login"),
        ("service_principal_secret", "AZURE_CLIENT_SECRET"),
        ("service_principal_cert", "AZURE_CLIENT_CERTIFICATE_PATH"),
        ("managed_identity", "inside Azure"),
    ],
)
async def test_failure_is_503_with_mode_hint(mode, needle):
    p = CredentialTokenProvider(mode, FakeCredential(fail=RuntimeError("AADSTS7000215: Invalid client secret")))
    with pytest.raises(AuthError) as exc:
        await p.get_token(SCOPE)
    err = exc.value
    assert err.status_code == 503
    assert needle in err.message and "AADSTS7000215" in err.message
    assert p.status() == {"mode": mode, "state": "error", "detail": "AADSTS7000215: Invalid client secret"}
    assert error_body("anthropic", err.message)["error"]["type"] == "api_error"
    assert error_body("openai", err.message)["error"]["message"] == err.message


# --- auto chain ------------------------------------------------------------------------


async def test_auto_chain_order_and_stickiness(caplog):
    sp = CredentialTokenProvider("service_principal_secret", FakeCredential(fail=RuntimeError("bad secret")))
    mi = CredentialTokenProvider("managed_identity", FakeCredential(fail=RuntimeError("no IMDS")))
    cli = CredentialTokenProvider("azure_cli", FakeCredential())
    auto = AutoTokenProvider([sp, mi, cli])
    with caplog.at_level(logging.INFO):
        await auto.get_token(SCOPE)
    assert "auto: signed in with azure_cli" in caplog.text
    assert auto.status()["active"] == "azure_cli"
    assert len(sp.credential.calls) == len(mi.credential.calls) == 1

    # next scope: the working one is tried first
    await auto.get_token("https://other/.default")
    assert len(sp.credential.calls) == 1 and len(cli.credential.calls) == 2

    # if it stops working, the chain falls back in order
    cli.credential.fail = RuntimeError("logged out")
    sp.credential.fail = None
    with caplog.at_level(logging.INFO):
        await auto.get_token("https://third/.default")
    assert "auto: signed in with service_principal_secret" in caplog.text


async def test_auto_all_fail_lists_everything():
    auto = AutoTokenProvider([
        CredentialTokenProvider("managed_identity", FakeCredential(fail=RuntimeError("no IMDS"))),
        CredentialTokenProvider("azure_cli", FakeCredential(fail=RuntimeError("Please run 'az login'"))),
    ])
    with pytest.raises(AuthError) as exc:
        await auto.get_token(SCOPE)
    assert "managed_identity: no IMDS" in exc.value.message
    assert "azure_cli: Please run 'az login'" in exc.value.message
    assert exc.value.status_code == 503


# --- device code ------------------------------------------------------------------------


class FakeDeviceCredential(FakeCredential):
    """Mimics DeviceCodeCredential: authenticate() prompts, then waits for the 'user'."""

    instances: list["FakeDeviceCredential"] = []

    def __init__(self, prompt_callback=None, authentication_record=None, **kw):
        super().__init__()
        self.prompt_callback = prompt_callback
        self.record = authentication_record
        self.user_done = threading.Event()
        self.auth_calls = 0
        self.fail_auth: Exception | None = None
        FakeDeviceCredential.instances.append(self)

    def authenticate(self, scopes):
        self.auth_calls += 1
        self.prompt_callback("https://microsoft.com/devicelogin", f"CODE{self.auth_calls}",
                             datetime.now(timezone.utc) + timedelta(minutes=15))
        if not self.user_done.wait(10):
            raise RuntimeError("device code expired")
        if self.fail_auth:
            raise self.fail_auth
        return SimpleNamespace(serialize=lambda: json.dumps({"username": "user@example.com"}), username="user@example.com")


async def test_device_code_single_flight_pending_and_persist(tmp_path, caplog):
    FakeDeviceCredential.instances.clear()
    p = DeviceCodeTokenProvider(FakeDeviceCredential, tmp_path / "cache", wait_timeout=0.3)
    cred = FakeDeviceCredential.instances[-1]
    assert p.status()["state"] == "unknown"

    with caplog.at_level(logging.WARNING):
        results = await asyncio.gather(*(p.get_token(SCOPE) for _ in range(5)), return_exceptions=True)
    # nobody signed in yet: every caller gets the same code after the wait, and only one flow ran
    assert all(isinstance(r, AuthPending) for r in results)
    assert {r.user_code for r in results} == {"CODE1"}
    assert "https://microsoft.com/devicelogin" in results[0].message and "CODE1" in results[0].message
    assert results[0].status_code == 503
    assert cred.auth_calls == 1
    assert "SIGN-IN NEEDED" in caplog.text and "CODE1" in caplog.text
    st = p.status()
    assert st["state"] == "auth_pending" and st["user_code"] == "CODE1"

    # a later request still waits on the same flow (no second code)
    later = asyncio.ensure_future(p.get_token(SCOPE))
    await asyncio.sleep(0.05)
    cred.user_done.set()  # the user enters the code
    token = await later
    assert token.startswith("tok-")
    assert cred.auth_calls == 1
    assert p.status()["state"] == "ok"
    saved = (tmp_path / "cache" / "auth-record.json")
    assert json.loads(saved.read_text())["username"] == "user@example.com"
    assert oct(saved.stat().st_mode & 0o777) == "0o600"


async def test_device_code_restart_uses_saved_record(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "auth-record.json").write_text("{}")
    import azure.identity

    monkeypatch.setattr(azure.identity.AuthenticationRecord, "deserialize", classmethod(lambda cls, s: "RECORD"))
    FakeDeviceCredential.instances.clear()
    p = DeviceCodeTokenProvider(FakeDeviceCredential, cache, wait_timeout=1)
    cred = FakeDeviceCredential.instances[-1]
    assert cred.record == "RECORD"
    assert await p.get_token(SCOPE)
    assert cred.auth_calls == 0  # silent: no new device code


async def test_device_code_failure_then_new_code(tmp_path):
    FakeDeviceCredential.instances.clear()
    p = DeviceCodeTokenProvider(FakeDeviceCredential, tmp_path / "c", wait_timeout=2)
    cred = FakeDeviceCredential.instances[-1]
    cred.fail_auth = RuntimeError("AADSTS50126: user declined")
    cred.user_done.set()
    with pytest.raises(AuthError) as exc:
        await p.get_token(SCOPE)
    assert "AADSTS50126" in exc.value.message and "Retry the request to get a new code" in exc.value.message
    cred.fail_auth = None
    assert await p.get_token(SCOPE)
    assert cred.auth_calls == 2


def test_link_msal_cache(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    target = link_msal_cache(tmp_path / "data" / "msal", home=home)
    assert (home / ".IdentityService").is_symlink()
    assert (home / ".IdentityService").resolve() == target.resolve()
    # idempotent, and re-points a stale link
    link_msal_cache(tmp_path / "data" / "msal", home=home)
    link_msal_cache(tmp_path / "other", home=home)
    assert (home / ".IdentityService").resolve() == (tmp_path / "other").resolve()


# --- validation ------------------------------------------------------------------------------


def test_default_mode_is_azure_cli():
    assert Settings().auth_mode == "azure_cli"


def test_validate_azure_cli_needs_az():
    validate_auth_settings(settings(), which=lambda name: "/usr/bin/az")
    with pytest.raises(AuthConfigError, match="Azure CLI"):
        validate_auth_settings(settings(), which=lambda name: None)


@pytest.mark.parametrize(
    "env,missing",
    [
        ({"AUTH_MODE": "service_principal_secret"}, ["AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET"]),
        ({"AUTH_MODE": "service_principal_secret", "AZURE_TENANT_ID": "t", "AZURE_CLIENT_ID": "c"}, ["AZURE_CLIENT_SECRET"]),
        ({"AUTH_MODE": "service_principal_cert", "AZURE_TENANT_ID": "t", "AZURE_CLIENT_ID": "c"}, ["AZURE_CLIENT_CERTIFICATE_PATH"]),
        ({"AUTH_MODE": "service_principal_cert", "AZURE_TENANT_ID": "t", "AZURE_CLIENT_ID": "c",
          "AZURE_CLIENT_CERTIFICATE_PATH": "/nope.pem"}, ["no file at /nope.pem"]),
        ({"AUTH_MODE": "auto", "AZURE_CLIENT_SECRET": "s3cret-value"}, ["AZURE_TENANT_ID", "AZURE_CLIENT_ID"]),
    ],
)
def test_validation_names_missing_variables(env, missing):
    with pytest.raises(AuthConfigError) as exc:
        validate_auth_settings(settings(**env), which=lambda n: "/usr/bin/az")
    for m in missing:
        assert m in str(exc.value)
    assert "s3cret-value" not in str(exc.value)


def test_validation_passes_for_complete_settings(tmp_path):
    cert = tmp_path / "sp.pem"
    cert.write_text("x")
    ok = [
        {"AUTH_MODE": "service_principal_secret", "AZURE_TENANT_ID": "t", "AZURE_CLIENT_ID": "c", "AZURE_CLIENT_SECRET": "s"},
        {"AUTH_MODE": "service_principal_cert", "AZURE_TENANT_ID": "t", "AZURE_CLIENT_ID": "c",
         "AZURE_CLIENT_CERTIFICATE_PATH": str(cert)},
        {"AUTH_MODE": "managed_identity"},
        {"AUTH_MODE": "auto"},
        {"AUTH_MODE": "device_code", "AUTH_CACHE_DIR": str(tmp_path / "msal")},
    ]
    for env in ok:
        validate_auth_settings(settings(**env), which=lambda n: None)


def test_secret_from_file(tmp_path, monkeypatch):
    f = tmp_path / "secret"
    f.write_text("from-file\n")
    monkeypatch.setenv("AUTH_MODE", "service_principal_secret")
    monkeypatch.setenv("AZURE_TENANT_ID", "t")
    monkeypatch.setenv("AZURE_CLIENT_ID", "c")
    monkeypatch.setenv("AZURE_CLIENT_SECRET_FILE", str(f))
    s = Settings()
    validate_auth_settings(s)
    p = build_token_provider(s)
    assert p.mode == "service_principal_secret"
    assert s.azure_client_secret.get_secret_value() == "from-file"


# --- construction per mode (real azure-identity classes, no network) --------------------------


def test_build_each_mode(tmp_path, monkeypatch, pki):
    from azure.identity import (
        AzureCliCredential,
        CertificateCredential,
        ClientSecretCredential,
        DeviceCodeCredential,
        ManagedIdentityCredential,
    )

    monkeypatch.setattr(auth.shutil, "which", lambda n: "/usr/bin/az")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    cert = rsa_cert(tmp_path / "sp.pem")
    base = {"AZURE_TENANT_ID": "00000000-0000-0000-0000-000000000001", "AZURE_CLIENT_ID": "app-id"}

    cases = {
        "azure_cli": ({}, AzureCliCredential),
        "service_principal_secret": ({"AZURE_CLIENT_SECRET": "s"}, ClientSecretCredential),
        "service_principal_cert": ({"AZURE_CLIENT_CERTIFICATE_PATH": str(cert)}, CertificateCredential),
        "managed_identity": ({}, ManagedIdentityCredential),
        "device_code": ({"AUTH_CACHE_DIR": str(tmp_path / "msal")}, DeviceCodeCredential),
    }
    for mode, (extra, cls) in cases.items():
        p = build_token_provider(settings(AUTH_MODE=mode, **base, **extra))
        assert p.mode == mode
        assert isinstance(p.credential, cls), mode
    assert (tmp_path / "home" / ".IdentityService").is_symlink()

    auto_p = build_token_provider(settings(AUTH_MODE="auto", AZURE_CLIENT_SECRET="s", **base))
    assert [c.mode for c in auto_p.chain] == ["service_principal_secret", "managed_identity", "azure_cli"]
    auto_cert = build_token_provider(settings(AUTH_MODE="auto", AZURE_CLIENT_CERTIFICATE_PATH=str(cert), **base))
    assert auto_cert.chain[0].mode == "service_principal_cert"
    auto_plain = build_token_provider(settings(AUTH_MODE="auto"))
    assert [c.mode for c in auto_plain.chain] == ["managed_identity", "azure_cli"]


def test_authority_host_everywhere(tmp_path, monkeypatch, pki):
    monkeypatch.setattr(auth.shutil, "which", lambda n: "/usr/bin/az")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("AZURE_AUTHORITY_HOST", raising=False)
    cert = rsa_cert(tmp_path / "sp.pem")
    host = "https://login.microsoftonline.us"
    base = {"AZURE_TENANT_ID": "t", "AZURE_CLIENT_ID": "c", "AZURE_AUTHORITY_HOST": host}
    for mode, extra in {
        "service_principal_secret": {"AZURE_CLIENT_SECRET": "s"},
        "service_principal_cert": {"AZURE_CLIENT_CERTIFICATE_PATH": str(cert)},
        "device_code": {"AUTH_CACHE_DIR": str(tmp_path / "m")},
    }.items():
        p = build_token_provider(settings(AUTH_MODE=mode, **base, **extra))
        cred = p.credential
        assert host.split("//")[1] in str(getattr(cred, "_authority", "")), mode
    import os

    assert os.environ["AZURE_AUTHORITY_HOST"] == host  # picked up by modes without an authority argument
    monkeypatch.delenv("AZURE_AUTHORITY_HOST", raising=False)


async def test_service_principal_token_request_goes_through_proxy_and_ca(tmp_path, pki, origin, auth_proxy, monkeypatch):
    """The Entra token request uses the same proxy and CA handling as Foundry traffic."""
    from foundryproxy.proxy import ProxyConfig

    cfg = ProxyConfig.from_values(
        https_proxy=f"http://127.0.0.1:{auth_proxy.port}", username=auth_proxy.username, password=auth_proxy.password
    )
    for k, v in cfg.env().items():
        monkeypatch.setenv(k, v)
    # the test "login server" is on loopback, which NO_PROXY normally skips
    monkeypatch.setenv("NO_PROXY", "")
    monkeypatch.setenv("no_proxy", "")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(pki.root_pem))

    from azure.identity import ClientSecretCredential

    cred = ClientSecretCredential(
        "tenant", "client", "secret", authority=f"https://127.0.0.1:{origin}", disable_instance_discovery=True
    )
    p = CredentialTokenProvider("service_principal_secret", cred)
    with pytest.raises(AuthError) as exc:
        await p.get_token(SCOPE)
    # The fake login server isn't a real Entra endpoint, so the sign-in itself fails, but only
    # after the request went through the proxy (with its login) and TLS was trusted via the CA.
    assert auth_proxy.tunnels and auth_proxy.tunnels[0] == f"127.0.0.1:{origin}"
    assert "CERTIFICATE_VERIFY_FAILED" not in exc.value.message
    assert "407" not in exc.value.message

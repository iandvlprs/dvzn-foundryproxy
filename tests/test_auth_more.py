"""The sign-in code's remaining paths."""

from __future__ import annotations

import asyncio
import json
import logging
import os

import pytest

from foundryproxy.auth import (
    AuthConfigError,
    AuthError,
    AutoTokenProvider,
    CredentialTokenProvider,
    DeviceCodeTokenProvider,
    TokenProvider,
    build_token_provider,
    describe_status,
    link_msal_cache,
    validate_auth_settings,
)
from foundryproxy.config import Settings
from tests.test_auth import SCOPE, FakeCredential, FakeDeviceCredential


async def test_base_provider_defaults():
    p = TokenProvider()
    assert p.hint_for(RuntimeError()) == ""
    assert await p.aclose() is None
    assert p.status() == {"mode": "base", "state": "unknown"}
    assert json.loads(describe_status(p)) == {"mode": "base", "state": "unknown"}


async def test_auto_status_names_active_mode_and_closes_all():
    closed = []

    class P(CredentialTokenProvider):
        async def aclose(self):
            closed.append(self.mode)

    chain = [P("managed_identity", FakeCredential(fail=RuntimeError("no imds"))), P("azure_cli", FakeCredential())]
    auto = AutoTokenProvider(chain)
    await auto.get_token(SCOPE)
    st = auto.status()
    assert st["state"] == "ok" and st["active"] == "azure_cli"
    await auto.aclose()
    assert closed == ["managed_identity", "azure_cli"]


async def test_device_code_ignores_unreadable_record(tmp_path, caplog):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "auth-record.json").write_text("not json at all")
    with caplog.at_level(logging.WARNING):
        p = DeviceCodeTokenProvider(FakeDeviceCredential, cache, wait_timeout=1)
    assert not p.signed_in and "ignoring unreadable sign-in record" in caplog.text


def test_device_code_record_save_failure_is_a_warning(tmp_path, caplog):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    p = DeviceCodeTokenProvider(FakeDeviceCredential, blocker / "cache", wait_timeout=1)  # can't mkdir under a file
    rec = type("R", (), {"serialize": lambda self: "{}"})()
    with caplog.at_level(logging.WARNING):
        p._save_record(rec)
    assert "could not save the sign-in record" in caplog.text


async def test_device_code_timeout_before_prompt(tmp_path):
    class Slow(FakeDeviceCredential):
        def authenticate(self, scopes):
            import time

            time.sleep(0.5)  # no prompt yet
            raise RuntimeError("gave up")

    p = DeviceCodeTokenProvider(Slow, tmp_path / "c", wait_timeout=0.05)
    with pytest.raises(AuthError) as exc:
        await p.get_token(SCOPE)
    assert "timed out waiting for the sign-in to start" in exc.value.message
    await asyncio.sleep(0.6)  # let the background flow finish


async def test_device_code_already_signed_in_skips_flow(tmp_path):
    p = DeviceCodeTokenProvider(FakeDeviceCredential, tmp_path / "c", wait_timeout=1)
    p.signed_in = True
    assert (await p.get_token(SCOPE)).startswith("tok-")
    assert FakeDeviceCredential.instances[-1].auth_calls == 0


def test_validate_cert_not_readable(tmp_path):
    cert = tmp_path / "sp.pem"
    cert.write_text("x")
    cert.chmod(0)
    s = Settings(auth_mode="service_principal_cert", azure_tenant_id="t", azure_client_id="c",
                 azure_client_certificate_path=str(cert))
    if os.geteuid() == 0:
        pytest.skip("root can read anything")
    with pytest.raises(AuthConfigError, match="not readable"):
        validate_auth_settings(s, which=lambda _: None)


def test_validate_cert_missing_file(tmp_path):
    s = Settings(auth_mode="service_principal_cert", azure_tenant_id="t", azure_client_id="c",
                 azure_client_certificate_path=str(tmp_path / "nope.pem"))
    with pytest.raises(AuthConfigError, match="no file at"):
        validate_auth_settings(s, which=lambda _: None)


def test_validate_auto_with_partial_service_principal():
    s = Settings(auth_mode="auto", azure_client_secret="s")
    with pytest.raises(AuthConfigError) as exc:
        validate_auth_settings(s, which=lambda _: None)
    assert "AZURE_TENANT_ID" in str(exc.value) and "AZURE_CLIENT_ID" in str(exc.value)


def test_validate_device_code_cache_dir_problems(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(AuthConfigError, match="cannot create"):
        validate_auth_settings(Settings(auth_mode="device_code", auth_cache_dir=blocker / "sub"), which=lambda _: None)
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    if os.geteuid() != 0:
        with pytest.raises(AuthConfigError, match="not writable"):
            validate_auth_settings(Settings(auth_mode="device_code", auth_cache_dir=ro), which=lambda _: None)


def test_link_msal_cache_relinks_and_respects_existing_folder(tmp_path, caplog):
    home = tmp_path / "home"
    home.mkdir()
    a, b = tmp_path / "a", tmp_path / "b"
    link_msal_cache(a, home=home)
    assert os.readlink(home / ".IdentityService") == str(a)
    link_msal_cache(b, home=home)  # points somewhere else now: relinked
    assert os.readlink(home / ".IdentityService") == str(b)
    home2 = tmp_path / "home2"
    (home2 / ".IdentityService").mkdir(parents=True)
    with caplog.at_level(logging.WARNING):
        assert link_msal_cache(a, home=home2) == home2 / ".IdentityService"
    assert "already exists as a folder" in caplog.text


def test_azure_cli_with_authority_host_logs_a_note(caplog, monkeypatch):
    import foundryproxy.auth as auth_mod

    monkeypatch.setattr(auth_mod.shutil, "which", lambda _: "/usr/bin/az")
    with caplog.at_level(logging.INFO):
        build_token_provider(Settings(auth_mode="azure_cli", azure_authority_host="login.microsoftonline.us"))
    assert "az cloud set" in caplog.text

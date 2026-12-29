"""Entra ID sign-in for calls to Foundry.

Every upstream call carries ``Authorization: Bearer <Entra token>``. How the
token is obtained is chosen with ``AUTH_MODE``:

=========================  ==========================  ===========================
AUTH_MODE                  azure-identity credential   typical use
=========================  ==========================  ===========================
azure_cli (default)        AzureCliCredential          laptop, ``az login``
device_code                DeviceCodeCredential        headless box, user identity
service_principal_secret   ClientSecretCredential      robot account + secret
service_principal_cert     CertificateCredential       robot account + certificate
managed_identity           ManagedIdentityCredential   running inside Azure
auto                       SP -> managed identity -> CLI, first that works
=========================  ==========================  ===========================

azure-identity credentials are synchronous, so every call runs in a worker
thread (:func:`asyncio.to_thread`) and never blocks the event loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Protocol

from .errors import ProxyHTTPError
from .hostenv import az_install_hint, az_login_hint

if TYPE_CHECKING:
    from .config import Settings

log = logging.getLogger("foundryproxy.auth")

REFRESH_MARGIN_SECONDS = 300  # refresh a token about 5 minutes before it expires
DEVICE_CODE_CACHE_NAME = "foundryproxy"
AUTH_RECORD_FILE = "auth-record.json"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class AuthConfigError(Exception):
    """Missing or invalid sign-in settings, found at startup. Never contains secret values."""


class AuthError(ProxyHTTPError):
    """A token couldn't be obtained. Returned to clients as 503 with a hint for the mode."""

    status_code = 503
    error_type = "api_error"

    def __init__(self, message: str, *, mode: str, hint: str) -> None:
        super().__init__(f"Could not sign in to Azure ({mode}): {message} {hint}".strip())
        self.mode = mode
        self.hint = hint
        self.detail = message


class AuthPending(AuthError):
    """A device-code sign-in is waiting for the user."""

    def __init__(self, *, mode: str, verification_uri: str, user_code: str) -> None:
        hint = f"Open {verification_uri} and enter the code {user_code} to finish signing in, then retry."
        super().__init__("sign-in is waiting for you.", mode=mode, hint=hint)
        self.verification_uri = verification_uri
        self.user_code = user_code


# ---------------------------------------------------------------------------
# Credential protocol (anything with azure-identity's sync get_token)
# ---------------------------------------------------------------------------


class _Token(Protocol):
    token: str
    expires_on: int


class SyncCredential(Protocol):
    def get_token(self, *scopes: str, **kwargs: Any) -> _Token: ...


@dataclass
class CachedToken:
    token: str
    expires_on: float

    def fresh(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        return self.expires_on - now > REFRESH_MARGIN_SECONDS


# ---------------------------------------------------------------------------
# Token providers
# ---------------------------------------------------------------------------


class TokenProvider:
    """Base provider: per-scope cache, one refresh at a time per scope, errors with hints.

    Subclasses provide :meth:`_fetch` (blocking, runs in a thread) and :meth:`hint_for`.
    """

    mode = "base"

    def __init__(self) -> None:
        self._cache: dict[str, CachedToken] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_error: str | None = None
        self.description = self.mode

    # -- public API ---------------------------------------------------------

    async def get_token(self, scope: str) -> str:
        cached = self._cache.get(scope)
        if cached and cached.fresh():
            return cached.token
        lock = self._locks.setdefault(scope, asyncio.Lock())
        async with lock:
            cached = self._cache.get(scope)  # another request may have refreshed it meanwhile
            if cached and cached.fresh():
                return cached.token
            token = await self._acquire(scope)
            self._cache[scope] = token
            self._last_error = None
            return token.token

    def status(self) -> dict[str, Any]:
        """For /readyz and the doctor: ok / error / unknown, never secrets."""
        if self._last_error:
            return {"mode": self.mode, "state": "error", "detail": self._last_error}
        if any(t.fresh() for t in self._cache.values()):
            return {"mode": self.mode, "state": "ok"}
        return {"mode": self.mode, "state": "unknown"}

    async def aclose(self) -> None:
        return None

    # -- for subclasses -----------------------------------------------------

    async def _acquire(self, scope: str) -> CachedToken:
        try:
            raw = await asyncio.to_thread(self._fetch, scope)
        except AuthError as exc:
            self._last_error = exc.message
            raise
        except Exception as exc:
            msg = _short(exc)
            self._last_error = msg
            log.error("sign-in failed (%s): %s", self.mode, msg)
            raise AuthError(msg, mode=self.mode, hint=self.hint_for(exc)) from exc
        return CachedToken(raw.token, float(raw.expires_on))

    def _fetch(self, scope: str) -> _Token:  # pragma: no cover - abstract
        raise NotImplementedError

    def hint_for(self, exc: BaseException) -> str:
        return ""


class CredentialTokenProvider(TokenProvider):
    """A provider around one azure-identity credential."""

    HINTS: dict[str, str] = {
        "azure_cli": az_login_hint() + " Check that `az account show` lists the right tenant.",
        "service_principal_secret": (
            "Check AZURE_CLIENT_SECRET (or AZURE_CLIENT_SECRET_FILE), AZURE_CLIENT_ID and AZURE_TENANT_ID, "
            "and that the service principal has the Cognitive Services User role on the Foundry resource."
        ),
        "service_principal_cert": (
            "Check the certificate in AZURE_CLIENT_CERTIFICATE_PATH (and its password), AZURE_CLIENT_ID and "
            "AZURE_TENANT_ID, and that the service principal has the Cognitive Services User role."
        ),
        "managed_identity": (
            "No managed identity answered. This only works when running inside Azure (VM, ACI, AKS) with an "
            "identity assigned; set AZURE_CLIENT_ID for a user-assigned identity."
        ),
    }

    def __init__(self, mode: str, credential: SyncCredential, description: str | None = None) -> None:
        self.mode = mode
        super().__init__()
        self.credential = credential
        self.description = description or type(credential).__name__

    def _fetch(self, scope: str) -> _Token:
        return self.credential.get_token(scope)

    def hint_for(self, exc: BaseException) -> str:
        return self.HINTS.get(self.mode, "")

    async def aclose(self) -> None:
        close = getattr(self.credential, "close", None)
        if close:
            await asyncio.to_thread(close)


class AutoTokenProvider(TokenProvider):
    """Tries service principal (if configured), then managed identity, then Azure CLI.

    The first one that works is remembered and tried first next time. Which one
    succeeded is logged whenever it changes.
    """

    mode = "auto"

    def __init__(self, chain: list[CredentialTokenProvider]) -> None:
        super().__init__()
        self.chain = chain
        self.active: CredentialTokenProvider | None = None
        self.description = " -> ".join(p.mode for p in chain)

    def _fetch(self, scope: str) -> _Token:
        order = list(self.chain)
        if self.active in order:
            order.remove(self.active)
            order.insert(0, self.active)
        failures: list[str] = []
        for provider in order:
            try:
                tok = provider._fetch(scope)
            except Exception as exc:
                failures.append(f"{provider.mode}: {_short(exc)}")
                log.debug("auto: %s failed: %s", provider.mode, exc)
                continue
            if self.active is not provider:
                log.info("auto: signed in with %s (%s)", provider.mode, provider.description)
                self.active = provider
            return tok
        raise AuthError(
            "no sign-in method worked. " + "; ".join(failures),
            mode=self.mode,
            hint="Set up one of them: `az login`, or AZURE_TENANT_ID/AZURE_CLIENT_ID with a client "
            "secret or certificate, or run inside Azure with a managed identity.",
        )

    def status(self) -> dict[str, Any]:
        st = super().status()
        if self.active:
            st["active"] = self.active.mode
        return st

    async def aclose(self) -> None:
        for p in self.chain:
            await p.aclose()


class DeviceCodeTokenProvider(CredentialTokenProvider):
    """Device-code sign-in run by the proxy itself, for machines without a browser.

    * The URL and code are logged at WARNING and shown by ``/readyz`` (``auth_pending``).
    * Only one sign-in runs at a time. Other requests wait up to
      ``AUTH_DEVICE_CODE_TIMEOUT`` for it, then get a 503 that repeats the URL and code.
    * The refresh token sits in an MSAL cache under ``AUTH_CACHE_DIR`` and the
      account record next to it, so a restart signs in silently.
    """

    mode = "device_code"

    def __init__(
        self,
        credential_factory: Callable[..., SyncCredential],
        cache_dir: Path,
        wait_timeout: float,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.wait_timeout = wait_timeout
        self.pending: dict[str, Any] | None = None
        self._signin: asyncio.Future[Any] | None = None
        self._factory = credential_factory
        record = self._load_record()
        credential = credential_factory(prompt_callback=self._on_prompt, authentication_record=record)
        super().__init__("device_code", credential, "DeviceCodeCredential")
        self.signed_in = record is not None

    # -- record persistence ---------------------------------------------------

    @property
    def record_path(self) -> Path:
        return self.cache_dir / AUTH_RECORD_FILE

    def _load_record(self) -> Any | None:
        try:
            text = self.record_path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            from azure.identity import AuthenticationRecord

            return AuthenticationRecord.deserialize(text)
        except Exception as exc:
            log.warning("ignoring unreadable sign-in record %s: %s", self.record_path, exc)
            return None

    def _save_record(self, record: Any) -> None:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.record_path.with_suffix(".tmp")
            tmp.write_text(record.serialize(), encoding="utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(self.record_path)
        except OSError as exc:
            log.warning("could not save the sign-in record to %s (%s); you may need to sign in again after a restart",
                        self.record_path, exc.strerror)

    # -- device code prompt ---------------------------------------------------

    def _on_prompt(self, verification_uri: str, user_code: str, expires_on: datetime) -> None:
        self.pending = {
            "verification_uri": verification_uri,
            "user_code": user_code,
            "expires_on": expires_on.isoformat() if isinstance(expires_on, datetime) else str(expires_on),
        }
        log.warning(
            "SIGN-IN NEEDED: open %s and enter the code %s (valid until %s)",
            verification_uri, user_code, self.pending["expires_on"],
        )

    # -- token flow -------------------------------------------------------------

    def _authenticate(self, scope: str) -> None:
        """Blocking: runs the device code flow (prompt -> user signs in) and saves the record."""
        record = self.credential.authenticate(scopes=[scope])  # type: ignore[attr-defined]
        self._save_record(record)
        self.signed_in = True
        self.pending = None
        log.info("device code sign-in complete for %s", getattr(record, "username", None) or "user")

    async def _ensure_signed_in(self, scope: str) -> None:
        if self.signed_in:
            return
        if self._signin is None or self._signin.done():
            # Exactly one sign-in at a time; everyone else waits for this one.
            self._signin = asyncio.ensure_future(asyncio.to_thread(self._authenticate, scope))
        signin = self._signin
        try:
            await asyncio.wait_for(asyncio.shield(signin), timeout=self.wait_timeout)
        except asyncio.TimeoutError:
            # The sign-in keeps running in the background; tell this caller what to do.
            if self.pending:
                raise AuthPending(mode=self.mode, **_pending_args(self.pending)) from None
            raise AuthError("timed out waiting for the sign-in to start", mode=self.mode,
                            hint=self.hint_for(None)) from None
        except AuthError:
            raise
        except Exception as exc:
            self.pending = None
            msg = _short(exc)
            self._last_error = msg
            log.error("device code sign-in failed: %s", msg)
            raise AuthError(msg, mode=self.mode, hint=self.hint_for(exc)) from exc

    async def get_token(self, scope: str) -> str:
        await self._ensure_signed_in(scope)
        return await super().get_token(scope)

    def hint_for(self, exc: BaseException | None) -> str:
        if self.pending:
            return f"Open {self.pending['verification_uri']} and enter the code {self.pending['user_code']}."
        return (
            "The device code sign-in failed or expired. Retry the request to get a new code. If your company "
            "blocks the default app, set AZURE_CLIENT_ID to an approved public client app."
        )

    def status(self) -> dict[str, Any]:
        if self.pending and not self.signed_in:
            return {"mode": self.mode, "state": "auth_pending", **self.pending}
        return super().status()


def _pending_args(p: dict[str, Any]) -> dict[str, str]:
    return {"verification_uri": p["verification_uri"], "user_code": p["user_code"]}


def _short(exc: BaseException) -> str:
    text = " ".join(str(exc).split())
    return text[:400] + ("..." if len(text) > 400 else "") if text else type(exc).__name__


# ---------------------------------------------------------------------------
# Validation and construction
# ---------------------------------------------------------------------------


def _set(value: Any) -> bool:
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    return bool(str(value).strip()) if value is not None else False


def sp_mode_available(settings: "Settings") -> str | None:
    """Which service principal flavour the settings describe, if any."""
    if _set(settings.azure_client_certificate_path):
        return "service_principal_cert"
    if _set(settings.azure_client_secret):
        return "service_principal_secret"
    return None


def validate_auth_settings(settings: "Settings", which: Callable[[str], str | None] | None = None) -> None:
    """Fail fast with a clear message. Messages name variables, never their values."""
    which = which or shutil.which
    mode = settings.auth_mode
    problems: list[str] = []

    def need(var: str, value: Any, why: str) -> None:
        if not _set(value):
            problems.append(f"{var} is required for AUTH_MODE={mode} ({why})")

    if mode in ("service_principal_secret", "service_principal_cert"):
        need("AZURE_TENANT_ID", settings.azure_tenant_id, "your company's directory (tenant) ID")
        need("AZURE_CLIENT_ID", settings.azure_client_id, "the service principal's application (client) ID")
    if mode == "service_principal_secret":
        need("AZURE_CLIENT_SECRET", settings.azure_client_secret, "or set AZURE_CLIENT_SECRET_FILE")
    if mode == "service_principal_cert":
        path = settings.azure_client_certificate_path
        if not _set(path):
            problems.append("AZURE_CLIENT_CERTIFICATE_PATH is required for AUTH_MODE=service_principal_cert")
        elif not Path(path).is_file():
            problems.append(f"AZURE_CLIENT_CERTIFICATE_PATH: no file at {path} (mount it from ./secrets/)")
        elif not os.access(path, os.R_OK):
            problems.append(f"AZURE_CLIENT_CERTIFICATE_PATH: {path} is not readable by the proxy user")
    if mode == "azure_cli" and which("az") is None:
        problems.append("AUTH_MODE=azure_cli needs the Azure CLI (`az`), which isn't installed here. " + az_install_hint())
    if mode == "auto":
        partial = _set(settings.azure_client_secret) or _set(settings.azure_client_certificate_path)
        if partial:
            need("AZURE_TENANT_ID", settings.azure_tenant_id, "a client secret/certificate is set")
            need("AZURE_CLIENT_ID", settings.azure_client_id, "a client secret/certificate is set")
    if mode == "device_code":
        try:
            Path(settings.auth_cache_dir).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            problems.append(f"AUTH_CACHE_DIR: cannot create {settings.auth_cache_dir} ({exc.strerror})")
        else:
            if not os.access(settings.auth_cache_dir, os.W_OK):
                problems.append(f"AUTH_CACHE_DIR: {settings.auth_cache_dir} is not writable by the proxy user")

    if problems:
        raise AuthConfigError("Azure sign-in settings are incomplete:\n" + "\n".join(f"  - {p}" for p in problems))


def _authority_kwargs(settings: "Settings") -> dict[str, Any]:
    host = settings.azure_authority_host.strip()
    return {"authority": host} if host else {}


def link_msal_cache(cache_dir: Path, home: Path | None = None) -> Path:
    """azure-identity keeps its persistent cache in ~/.IdentityService. Point that at AUTH_CACHE_DIR."""
    home = Path.home() if home is None else home
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    link = home / ".IdentityService"
    if link.is_symlink():
        if Path(os.readlink(link)) != cache_dir:
            link.unlink()
            link.symlink_to(cache_dir, target_is_directory=True)
    elif link.exists():
        log.warning("%s already exists as a folder; the device-code cache will live there, not in %s", link, cache_dir)
        return link
    else:
        link.symlink_to(cache_dir, target_is_directory=True)
    return cache_dir


def _cli(settings: "Settings") -> CredentialTokenProvider:
    from azure.identity import AzureCliCredential

    if settings.azure_authority_host:
        log.info("AZURE_AUTHORITY_HOST is set: for azure_cli the cloud comes from `az cloud set`, not this variable")
    return CredentialTokenProvider(
        "azure_cli", AzureCliCredential(tenant_id=settings.azure_tenant_id or "", process_timeout=30)
    )


def _sp_secret(settings: "Settings") -> CredentialTokenProvider:
    from azure.identity import ClientSecretCredential

    cred = ClientSecretCredential(
        settings.azure_tenant_id, settings.azure_client_id, settings.azure_client_secret.get_secret_value(),
        **_authority_kwargs(settings),
    )
    return CredentialTokenProvider("service_principal_secret", cred, "ClientSecretCredential")


def _sp_cert(settings: "Settings") -> CredentialTokenProvider:
    from azure.identity import CertificateCredential

    password = settings.azure_client_certificate_password.get_secret_value() or None
    cred = CertificateCredential(
        settings.azure_tenant_id, settings.azure_client_id,
        certificate_path=settings.azure_client_certificate_path, password=password,
        **_authority_kwargs(settings),
    )
    return CredentialTokenProvider("service_principal_cert", cred, "CertificateCredential")


def _mi(settings: "Settings") -> CredentialTokenProvider:
    from azure.identity import ManagedIdentityCredential

    cred = ManagedIdentityCredential(client_id=settings.azure_client_id or None)
    return CredentialTokenProvider("managed_identity", cred, "ManagedIdentityCredential")


def _device(settings: "Settings") -> DeviceCodeTokenProvider:
    from azure.identity import DeviceCodeCredential, TokenCachePersistenceOptions

    link_msal_cache(settings.auth_cache_dir)
    kwargs: dict[str, Any] = {
        "timeout": int(settings.auth_device_code_timeout),
        "cache_persistence_options": TokenCachePersistenceOptions(
            name=DEVICE_CODE_CACHE_NAME, allow_unencrypted_storage=True  # no keyring on a headless box
        ),
        **_authority_kwargs(settings),
    }
    if settings.azure_tenant_id:
        kwargs["tenant_id"] = settings.azure_tenant_id
    if settings.azure_client_id:
        kwargs["client_id"] = settings.azure_client_id

    def factory(**extra: Any) -> Any:
        return DeviceCodeCredential(**kwargs, **extra)

    return DeviceCodeTokenProvider(factory, settings.auth_cache_dir, settings.auth_device_code_timeout)


def build_token_provider(settings: "Settings", *, validate: bool = True) -> TokenProvider:
    """Create the provider for ``AUTH_MODE``. Raises AuthConfigError on bad settings."""
    if validate:
        validate_auth_settings(settings)
    if settings.azure_authority_host:
        os.environ.setdefault("AZURE_AUTHORITY_HOST", settings.azure_authority_host)
    mode = settings.auth_mode
    if mode == "azure_cli":
        provider: TokenProvider = _cli(settings)
    elif mode == "device_code":
        provider = _device(settings)
    elif mode == "service_principal_secret":
        provider = _sp_secret(settings)
    elif mode == "service_principal_cert":
        provider = _sp_cert(settings)
    elif mode == "managed_identity":
        provider = _mi(settings)
    elif mode == "auto":
        chain: list[CredentialTokenProvider] = []
        sp = sp_mode_available(settings)
        if sp == "service_principal_cert":
            chain.append(_sp_cert(settings))
        elif sp == "service_principal_secret":
            chain.append(_sp_secret(settings))
        chain.append(_mi(settings))
        if shutil.which("az"):
            chain.append(_cli(settings))
        provider = AutoTokenProvider(chain)
    else:  # pragma: no cover - Settings already restricts the value
        raise AuthConfigError(f"unknown AUTH_MODE {mode!r}")
    log.info("Azure sign-in: AUTH_MODE=%s (%s)", mode, provider.description)
    return provider


def describe_status(provider: TokenProvider) -> str:
    return json.dumps(provider.status(), sort_keys=True)

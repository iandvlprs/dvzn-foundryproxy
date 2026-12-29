"""Configuration: environment settings (.env) and the model map (models.yaml).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .hostenv import default_cache_dir

log = logging.getLogger("foundryproxy.config")

DEFAULT_SCOPE = "https://cognitiveservices.azure.com/.default"
LISTEN_PORT = 8080  # inside the Docker image (LISTEN_PORT); PORT in .env is the host side there
RELOAD_POLL_SECONDS = 2.0

AuthMode = Literal[
    "azure_cli",
    "device_code",
    "service_principal_secret",
    "service_principal_cert",
    "managed_identity",
    "auto",
]
Family = Literal["anthropic", "openai"]
Style = Literal["anthropic-foundry", "azure-openai-v1", "azure-openai-legacy"]

STYLE_FAMILY: dict[str, str] = {
    "anthropic-foundry": "anthropic",
    "azure-openai-v1": "openai",
    "azure-openai-legacy": "openai",
}


class ConfigError(Exception):
    """A configuration problem the user must fix. The message says how."""


# Settings that hold a file or folder path: "~" is expanded and relative paths are taken from CONFIG_DIR.
PATH_FIELDS = (
    "models_file", "auth_cache_dir", "extra_ca_dir", "azure_client_secret_file", "azure_client_certificate_path",
    "azure_client_certificate_password_file", "proxy_password_file", "proxy_api_keys_file",
)
_WINDOWS_ABS = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def is_absolute_path(path: str) -> bool:
    """Absolute on any system: ``/x``, ``C:\\x``, ``C:/x`` or ``\\\\server\\share``."""
    return os.path.isabs(path) or bool(_WINDOWS_ABS.match(path))


def resolve_path(path: str, base: Path) -> str:
    """Expand ``~`` and make a relative path absolute, taken from ``base``."""
    path = os.path.expanduser(path.strip())
    if is_absolute_path(path):
        return path
    return str(Path(base) / path)


# ---------------------------------------------------------------------------
# Environment settings (.env)
# ---------------------------------------------------------------------------


def _read_secret_file(path: str, var: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(f"{var}: cannot read file {path!r}: {exc.strerror}") from None


class Settings(BaseSettings):
    """Every setting, read from the environment.

    Variable names are the upper-case field names (``port`` <- ``PORT``).
    ``*_FILE`` variants are read in the validator below.
    """

    model_config = SettingsConfigDict(env_file=None, case_sensitive=False, extra="ignore")

    # Network and port. In Docker, PORT/BIND_ADDRESS are the host side and the image sets
    # LISTEN_HOST=0.0.0.0 and LISTEN_PORT=8080. Run natively, the server listens on BIND_ADDRESS:PORT.
    port: int = Field(8080, ge=1, le=65535)
    bind_address: str = "127.0.0.1"
    listen_host: str = ""
    listen_port: int | None = Field(None, ge=1, le=65535)

    # Relative paths below are taken from this folder. Natively it is the folder the .env file is in
    # (set by the .env loader); the Docker image sets "/", so "secrets/x" means /secrets/x there.
    config_dir: Path | None = None

    # Logging
    log_level: Literal["debug", "info", "warning", "error"] = "info"
    log_bodies: bool = False

    # Models / endpoints
    models_file: Path = Path("models.yaml")  # the Docker image sets /config/models.yaml
    foundry_default_endpoint: str = ""

    # Entra authentication
    auth_mode: AuthMode = "azure_cli"
    azure_tenant_id: str = ""
    azure_client_id: str = ""
    azure_client_secret: SecretStr = SecretStr("")
    azure_client_secret_file: str = ""
    azure_client_certificate_path: str = ""
    azure_client_certificate_password: SecretStr = SecretStr("")
    azure_client_certificate_password_file: str = ""
    azure_authority_host: str = ""
    auth_device_code_timeout: float = Field(300, gt=0)
    auth_cache_dir: Path = Field(default_factory=default_cache_dir)  # device-code token cache; image: /data/msal-cache

    # Upstream timeouts
    upstream_connect_timeout: float = Field(10, gt=0)
    upstream_read_timeout: float = Field(600, gt=0)

    # Outbound proxy. Both upper- and lower-case env names are accepted.
    http_proxy: str = ""
    https_proxy: str = ""
    no_proxy: str = "localhost,127.0.0.1"
    proxy_username: str = ""
    proxy_password: SecretStr = SecretStr("")
    proxy_password_file: str = ""
    proxy_apply_to_build: bool = True

    # Certificates / TLS
    extra_ca_dir: Path = Path("certs")  # the Docker image sets /certs
    tls_relax_x509_strict: bool = False
    tls_insecure_skip_verify: bool = False

    # Inbound client keys - enforced at server start
    proxy_api_keys: SecretStr = SecretStr("")
    proxy_api_keys_file: str = ""

    @field_validator("log_level", mode="before")
    @classmethod
    def _lower_level(cls, v: Any) -> Any:
        return v.lower() if isinstance(v, str) else v

    @field_validator("auth_mode", mode="before")
    @classmethod
    def _norm_mode(cls, v: Any) -> Any:
        return v.strip().lower().replace("-", "_") if isinstance(v, str) else v

    @field_validator("foundry_default_endpoint", mode="after")
    @classmethod
    def _check_default_endpoint(cls, v: str) -> str:
        v = v.strip()
        if v:
            _require_http_url(v, "FOUNDRY_DEFAULT_ENDPOINT")
        return v.rstrip("/")

    @property
    def server_host(self) -> str:
        """Where the server listens: LISTEN_HOST when set (the Docker image sets it), else BIND_ADDRESS."""
        return self.listen_host.strip() or self.bind_address

    @property
    def server_port(self) -> int:
        """LISTEN_PORT when set (the Docker image sets 8080), else PORT."""
        return self.listen_port or self.port

    @model_validator(mode="after")
    def _resolve_paths(self) -> "Settings":
        base = self.config_dir or Path.cwd()
        for name in PATH_FIELDS:
            value = getattr(self, name)
            if value in ("", None):
                continue
            resolved = resolve_path(str(value), base)
            setattr(self, name, Path(resolved) if isinstance(value, Path) else resolved)
        return self

    @model_validator(mode="after")
    def _read_files(self) -> "Settings":
        pairs = [
            ("azure_client_secret", "azure_client_secret_file", "AZURE_CLIENT_SECRET_FILE"),
            (
                "azure_client_certificate_password",
                "azure_client_certificate_password_file",
                "AZURE_CLIENT_CERTIFICATE_PASSWORD_FILE",
            ),
            ("proxy_password", "proxy_password_file", "PROXY_PASSWORD_FILE"),
        ]
        for value_field, file_field, var in pairs:
            path = getattr(self, file_field)
            if path and not getattr(self, value_field).get_secret_value():
                setattr(self, value_field, SecretStr(_read_secret_file(path, var)))
        return self


def _require_http_url(value: str, where: str) -> None:
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{where}: {value!r} is not a valid http(s) URL (example: https://my-resource.services.ai.azure.com)")


# ---------------------------------------------------------------------------
# ${VAR} expansion
# ---------------------------------------------------------------------------

_VAR_RE = re.compile(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-(.*?))?\}")


def expand_vars(value: Any, env: dict[str, str] | None = None, path: str = "") -> Any:
    """Recursively replace ``${VAR}`` / ``${VAR:-default}`` in strings. ``$$`` is a literal ``$``."""
    env = os.environ if env is None else env
    if isinstance(value, str):

        def sub(m: re.Match[str]) -> str:
            if m.group(0) == "$$":
                return "$"
            name, default = m.group(1), m.group(2)
            if env.get(name):
                return env[name]
            if default is not None:
                return default
            raise ConfigError(f"{path or 'models.yaml'}: environment variable ${{{name}}} is not set (use ${{{name}:-default}} to give a fallback)")

        return _VAR_RE.sub(sub, value)
    if isinstance(value, dict):
        return {k: expand_vars(v, env, f"{path}.{k}" if path else str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_vars(v, env, f"{path}[{i}]") for i, v in enumerate(value)]
    return value


# ---------------------------------------------------------------------------
# models.yaml schema
# ---------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DefaultsCfg(_Strict):
    scope: str = DEFAULT_SCOPE


class EndpointCfg(_Strict):
    url: str
    scope: str | None = None

    @field_validator("url")
    @classmethod
    def _url(cls, v: str) -> str:
        _require_http_url(v, "endpoint url")
        return v.rstrip("/")


class ModelCfg(_Strict):
    name: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)
    family: Family
    style: Style
    endpoint: str | None = None  # named endpoint OR literal URL
    url: str | None = None  # literal URL, highest priority
    deployment: str = Field(min_length=1)
    api_version: str | None = None
    scope: str | None = None

    @model_validator(mode="after")
    def _check(self) -> "ModelCfg":
        if STYLE_FAMILY[self.style] != self.family:
            raise ValueError(f"style {self.style!r} cannot be used with family {self.family!r}")
        if self.style == "azure-openai-legacy" and not self.api_version:
            raise ValueError("api_version is required when style is 'azure-openai-legacy' (example: 2024-10-21)")
        if self.url:
            _require_http_url(self.url, f"model {self.name!r} url")
        return self


class DefaultModelCfg(_Strict):
    anthropic: str | None = None
    openai: str | None = None


class ModelsFile(_Strict):
    defaults: DefaultsCfg = Field(default_factory=DefaultsCfg)
    endpoints: dict[str, EndpointCfg] = Field(default_factory=dict)
    models: list[ModelCfg] = Field(default_factory=list)
    default_model: DefaultModelCfg = Field(default_factory=DefaultModelCfg)


# ---------------------------------------------------------------------------
# Resolved registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedModel:
    name: str
    aliases: tuple[str, ...]
    family: str
    style: str
    base_url: str
    deployment: str
    api_version: str | None
    scope: str


@dataclass
class ModelRegistry:
    models: list[ResolvedModel]
    default_model: dict[str, str] = field(default_factory=dict)
    _index: dict[str, ResolvedModel] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        for m in self.models:
            for key in (m.name, *m.aliases):
                self._index[key] = m

    def find(self, name: str | None) -> ResolvedModel | None:
        """Exact name or alias, no fallback."""
        return self._index.get(name) if name else None

    def default_for(self, family: str) -> ResolvedModel | None:
        target = self.default_model.get(family)
        return self._index.get(target) if target else None

    def lookup(self, name: str | None, family: str | None = None) -> ResolvedModel | None:
        """Find a model by name or alias; fall back to the family's default_model."""
        if name and name in self._index:
            return self._index[name]
        if family and family in self.default_model:
            return self._index[self.default_model[family]]
        return None

    def names(self, family: str | None = None) -> list[str]:
        return [m.name for m in self.models if family is None or m.family == family]


def _looks_like_url(s: str) -> bool:
    return s.startswith(("http://", "https://"))


def build_registry(raw: Any, default_endpoint: str = "", env: dict[str, str] | None = None) -> ModelRegistry:
    """Validate parsed YAML and resolve every model to a concrete URL and scope."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError("models.yaml: the top level must be a mapping (defaults/endpoints/models/default_model)")
    raw = expand_vars(raw, env)
    try:
        cfg = ModelsFile.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"models.yaml is invalid:\n{_format_validation(exc)}") from None

    errors: list[str] = []
    seen: dict[str, str] = {}
    resolved: list[ResolvedModel] = []
    for m in cfg.models:
        for key in (m.name, *m.aliases):
            if key in seen:
                errors.append(f"model name/alias {key!r} is used twice (by {seen[key]!r} and {m.name!r})")
            else:
                seen[key] = m.name

        scope = m.scope
        if m.url:
            base = m.url.rstrip("/")
        elif m.endpoint and m.endpoint in cfg.endpoints:
            ep = cfg.endpoints[m.endpoint]
            base = ep.url
            scope = scope or ep.scope
        elif m.endpoint and _looks_like_url(m.endpoint):
            try:
                _require_http_url(m.endpoint, f"model {m.name!r} endpoint")
            except ValueError as exc:
                errors.append(str(exc))
                continue
            base = m.endpoint.rstrip("/")
        elif m.endpoint:
            known = ", ".join(sorted(cfg.endpoints)) or "none defined"
            errors.append(f"model {m.name!r}: endpoint {m.endpoint!r} is not a named endpoint ({known}) or a URL")
            continue
        elif default_endpoint:
            base = default_endpoint.rstrip("/")
        else:
            errors.append(f"model {m.name!r}: no url/endpoint given and FOUNDRY_DEFAULT_ENDPOINT is empty")
            continue

        resolved.append(
            ResolvedModel(
                name=m.name,
                aliases=tuple(m.aliases),
                family=m.family,
                style=m.style,
                base_url=base,
                deployment=m.deployment,
                api_version=m.api_version,
                scope=scope or cfg.defaults.scope,
            )
        )

    defaults: dict[str, str] = {}
    for fam in ("anthropic", "openai"):
        target = getattr(cfg.default_model, fam)
        if not target:
            continue
        match = next((r for r in resolved if target == r.name or target in r.aliases), None)
        if match is None:
            if target not in seen:
                errors.append(f"default_model.{fam}: {target!r} is not a defined model")
        elif match.family != fam:
            errors.append(f"default_model.{fam}: {target!r} is a {match.family} model")
        else:
            defaults[fam] = match.name

    if errors:
        raise ConfigError("models.yaml is invalid:\n" + "\n".join(f"  - {e}" for e in errors))
    return ModelRegistry(models=resolved, default_model=defaults)


def _format_validation(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"])
        msg = err["msg"].removeprefix("Value error, ")
        lines.append(f"  - {loc}: {msg}")
    return "\n".join(lines)


def load_models_file(path: Path, default_endpoint: str = "", env: dict[str, str] | None = None) -> ModelRegistry:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"models file not found: {path} (copy models.example.yaml to models.yaml)") from None
    except OSError as exc:
        raise ConfigError(f"cannot read models file {path}: {exc.strerror}") from None
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"models.yaml is not valid YAML: {exc}") from None
    return build_registry(raw, default_endpoint, env)


# ---------------------------------------------------------------------------
# Hot reload
# ---------------------------------------------------------------------------


class ModelStore:
    """Holds the active registry; reloads on file change or SIGHUP, keeping the last good one."""

    def __init__(self, path: Path, default_endpoint: str = "") -> None:
        self.path = Path(path)
        self.default_endpoint = default_endpoint
        self._registry: ModelRegistry | None = None
        self._fingerprint: str | None = None

    @property
    def registry(self) -> ModelRegistry:
        if self._registry is None:
            raise RuntimeError("ModelStore.load_initial() has not been called")
        return self._registry

    def _file_fingerprint(self) -> str | None:
        try:
            return hashlib.sha256(self.path.read_bytes()).hexdigest()
        except OSError:
            return None

    def load_initial(self) -> ModelRegistry:
        """Load at startup. Raises ConfigError: an invalid file at startup is fatal."""
        fp = self._file_fingerprint()
        self._registry = load_models_file(self.path, self.default_endpoint)
        self._fingerprint = fp
        return self._registry

    def reload(self, reason: str = "manual") -> bool:
        """Try to reload. On error, log it and keep the last good registry. Returns True if swapped."""
        fp = self._file_fingerprint()
        try:
            new = load_models_file(self.path, self.default_endpoint)
        except ConfigError as exc:
            log.error("models.yaml reload (%s) rejected, keeping previous config: %s", reason, exc)
            self._fingerprint = fp  # don't spam the same error every poll
            return False
        self._registry = new
        self._fingerprint = fp
        log.info("models.yaml reloaded (%s): %d model(s)", reason, len(new.models))
        return True

    def check_for_change(self) -> bool:
        """Reload if the file content changed since the last attempt."""
        fp = self._file_fingerprint()
        if fp is None or fp == self._fingerprint:
            return False
        return self.reload("file changed")

    async def watch(self, interval: float = RELOAD_POLL_SECONDS) -> None:
        """Poll the file for changes. Polling (not inotify) works on bind mounts and editors that replace files."""
        while True:
            await asyncio.sleep(interval)
            self.check_for_change()

    def install_sighup(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        loop = loop or asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGHUP, self.reload, "SIGHUP")

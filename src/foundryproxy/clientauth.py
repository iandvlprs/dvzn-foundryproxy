"""Client API keys: who may use the proxy.

Keys come from ``PROXY_API_KEYS`` (comma separated) and/or ``PROXY_API_KEYS_FILE``
(one key per line, ``#`` comments allowed). The file is re-read when it changes,
like ``models.yaml``; a reload that would leave no keys at all is rejected and the
previous keys stay in use. Keys are compared in constant time and only ever logged
as a short key ID.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from pathlib import Path

from .config import RELOAD_POLL_SECONDS, ConfigError, Settings

log = logging.getLogger("foundryproxy.clientauth")

# The placeholder in env.example. A copied-but-unedited .env must not start an open proxy.
PLACEHOLDER_KEY = "fp-REPLACE-ME-with-your-own-key"
KEYGEN_HINT = "python3 -c \"import secrets;print('fp-'+secrets.token_urlsafe(32))\""


def key_id(key: str) -> str:
    """A short, non-secret label for a key: first 4 characters plus a SHA-256 prefix, e.g. ``fp-a…3f9c2b1d``."""
    return f"{key[:4]}…{hashlib.sha256(key.encode()).hexdigest()[:8]}"


def parse_env_keys(value: str) -> list[str]:
    return [k.strip() for k in value.split(",") if k.strip()]


def parse_keys_file_text(text: str) -> list[str]:
    keys = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            keys.append(line)
    return keys


def _unique(keys: list[str]) -> list[str]:
    return list(dict.fromkeys(keys))


class ClientKeys:
    """The active list of client keys, with change detection for the keys file."""

    def __init__(self, env_keys: str = "", file: str | Path | None = None) -> None:
        self.env_keys = parse_env_keys(env_keys)
        self.file = Path(file) if file else None
        self._keys: list[bytes] = []
        self._fingerprint: str | None = None
        self.on_change = None  # called with the new key list after a reload (used to teach the log redactor)

    def plain_keys(self) -> list[str]:
        return [k.decode() for k in self._keys]

    @classmethod
    def from_settings(cls, settings: Settings) -> "ClientKeys":
        keys = cls(settings.proxy_api_keys.get_secret_value(), settings.proxy_api_keys_file or None)
        keys.load_initial()
        return keys

    # -- loading -------------------------------------------------------------

    def _read_file(self) -> tuple[list[str], str | None]:
        if self.file is None:
            return [], None
        try:
            data = self.file.read_bytes()
        except OSError as exc:
            raise ConfigError(f"PROXY_API_KEYS_FILE: cannot read {str(self.file)!r}: {exc.strerror}") from None
        return parse_keys_file_text(data.decode("utf-8", errors="replace")), hashlib.sha256(data).hexdigest()

    def _file_fingerprint(self) -> str | None:
        if self.file is None:
            return None
        try:
            return hashlib.sha256(self.file.read_bytes()).hexdigest()
        except OSError:
            return None

    def _load(self) -> list[str]:
        file_keys, fp = self._read_file()
        self._fingerprint = fp
        keys = _unique(self.env_keys + file_keys)
        if PLACEHOLDER_KEY in keys:
            raise ConfigError(
                "PROXY_API_KEYS still holds the example placeholder from env.example. Replace it with your own "
                f"key, made with: {KEYGEN_HINT}"
            )
        if not keys:
            where = f"PROXY_API_KEYS_FILE ({self.file})" if self.file else "PROXY_API_KEYS"
            raise ConfigError(
                f"No client API keys configured: {where} is empty. Clients need a key to use the proxy. "
                f"Set PROXY_API_KEYS in .env, e.g. to a key made with: {KEYGEN_HINT}"
            )
        return keys

    def load_initial(self) -> None:
        """Load at startup. Raises ConfigError when there are no keys: the proxy must not start open."""
        keys = self._load()
        self._keys = [k.encode() for k in keys]
        log.info("client API keys loaded: %d (%s)", len(keys), ", ".join(key_id(k) for k in keys))

    def reload(self, reason: str = "manual") -> bool:
        """Re-read the keys file; on any error keep the previous keys. Returns True if swapped."""
        if self.file is None:
            return False
        try:
            keys = self._load()
        except ConfigError as exc:
            self._fingerprint = self._file_fingerprint()  # don't repeat the same error every poll
            log.error("client API keys reload (%s) rejected, keeping the previous keys: %s", reason, exc)
            return False
        self._keys = [k.encode() for k in keys]
        if self.on_change:
            self.on_change(keys)
        log.info("client API keys reloaded (%s): %d key(s)", reason, len(keys))
        return True

    def check_for_change(self) -> bool:
        fp = self._file_fingerprint()
        if fp is None or fp == self._fingerprint:
            return False
        return self.reload("file changed")

    async def watch(self, interval: float = RELOAD_POLL_SECONDS) -> None:
        while True:
            await asyncio.sleep(interval)
            self.check_for_change()

    # -- checking ------------------------------------------------------------

    def __len__(self) -> int:
        return len(self._keys)

    def is_valid(self, presented: str) -> bool:
        """Constant-time check against every key; never stops early on a match."""
        candidate = presented.encode()
        found = False
        for key in self._keys:
            found |= hmac.compare_digest(candidate, key)
        return found


def presented_key(headers, family: str) -> str | None:
    """The key a client sent. Anthropic routes look at ``x-api-key`` first, OpenAI routes at
    ``Authorization: Bearer`` first; each falls back to the other header."""
    x_api_key = (headers.get("x-api-key") or "").strip() or None
    bearer = None
    auth = headers.get("authorization") or ""
    scheme, _, value = auth.strip().partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        bearer = value.strip()
    order = (x_api_key, bearer) if family == "anthropic" else (bearer, x_api_key)
    return next((k for k in order if k), None)

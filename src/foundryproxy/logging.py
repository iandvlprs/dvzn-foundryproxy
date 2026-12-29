"""Logging: per-request JSON lines, token usage, optional bodies, and secret redaction.

- Every request to the proxy (except ``/healthz``) writes **one JSON line** on the
  ``foundryproxy.request`` logger: time, family, endpoint, client model, deployment,
  status, latency, token usage and the client's key ID.
- Prompts and answers are only logged when ``LOG_BODIES=true``, on ``foundryproxy.bodies``.
- **Redaction** is installed as a log-record factory, so it covers every logger in the
  process (ours, httpx, azure-identity, uvicorn) and every handler, not just the console:
  Entra tokens, ``Authorization`` / ``x-api-key`` values, passwords in URLs, and every
  configured secret (client keys, service principal secret, proxy password) become ``****``.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Iterable

REQUEST_LOGGER = "foundryproxy.request"
BODIES_LOGGER = "foundryproxy.bodies"
MASK = "****"
BODY_LOG_LIMIT = 64 * 1024  # bytes of each body kept for LOG_BODIES
_MIN_SECRET_LEN = 4

# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

_PATTERNS: list[tuple[re.Pattern[str], Any]] = [
    # Authorization / Proxy-Authorization header values, in "k: v", "k=v" and JSON/dict forms
    (re.compile(r"(?i)((?:proxy-)?authorization['\"]?\s*[:=]\s*['\"]?)(?:(bearer|basic)\s+)?[^\s'\",}]+"),
     lambda m: f"{m.group(1)}{m.group(2) + ' ' if m.group(2) else ''}{MASK}"),
    # x-api-key / api-key header values
    (re.compile(r"(?i)((?:x-)?api[-_]key['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+"), r"\1" + MASK),
    # any remaining "Bearer <token>"
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9\-._~+/]+=*"), r"\1 " + MASK),
    # JWTs (Entra access tokens) wherever they appear
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), MASK),
    # token / secret fields in JSON or form bodies
    (re.compile(r"(?i)(['\"]?(?:access_token|refresh_token|id_token|client_secret|password)['\"]?\s*[:=]\s*['\"]?)"
                r"[^\s'\",&}]+"), r"\1" + MASK),
    # user:password@ in URLs
    (re.compile(r"(://[^/\s:@]+:)[^@\s/]+@"), r"\1" + MASK + "@"),
]


class Redactor:
    """Removes secrets from text. Literal secrets can be registered at any time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._static: set[str] = set()
        self._dynamic: OrderedDict[str, None] = OrderedDict()  # recent tokens, bounded
        self._literal_re: re.Pattern[str] | None = None

    def add_secret(self, value: str | None, *, dynamic: bool = False) -> None:
        if not value or len(value) < _MIN_SECRET_LEN:
            return
        with self._lock:
            if dynamic:
                self._dynamic[value] = None
                self._dynamic.move_to_end(value)
                while len(self._dynamic) > 32:
                    self._dynamic.popitem(last=False)
            elif value in self._static:
                return
            else:
                self._static.add(value)
            items = sorted(self._static | set(self._dynamic), key=len, reverse=True)
            self._literal_re = re.compile("|".join(re.escape(s) for s in items))

    def add_secrets(self, values: Iterable[str | None]) -> None:
        for v in values:
            self.add_secret(v)

    def clear(self) -> None:
        with self._lock:
            self._static.clear()
            self._dynamic.clear()
            self._literal_re = None

    def redact(self, text: str) -> str:
        lit = self._literal_re
        if lit is not None:
            text = lit.sub(MASK, text)
        for pattern, repl in _PATTERNS:
            text = pattern.sub(repl, text)
        return text


redactor = Redactor()
_installed = False
_install_lock = threading.Lock()


def install_redaction() -> None:
    """Redact every log record when it is created (idempotent)."""
    global _installed
    with _install_lock:
        if _installed:
            return
        base_factory = logging.getLogRecordFactory()

        def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            record = base_factory(*args, **kwargs)
            try:
                message = record.getMessage()
            except Exception:  # a bad format string: keep the raw pieces, still redacted
                message = f"{record.msg} {record.args}"
            record.msg = redactor.redact(message)
            record.args = None
            if record.exc_info and not record.exc_text:
                record.exc_text = redactor.redact(logging.Formatter().formatException(record.exc_info))
            if record.stack_info:
                record.stack_info = redactor.redact(record.stack_info)
            return record

        logging.setLogRecordFactory(factory)
        _installed = True


def register_settings_secrets(settings: Any) -> None:
    """Teach the redactor every secret value in the settings."""
    for name in ("azure_client_secret", "azure_client_certificate_password", "proxy_password", "proxy_api_keys"):
        secret = getattr(settings, name, None)
        value = secret.get_secret_value() if hasattr(secret, "get_secret_value") else secret
        if name == "proxy_api_keys" and value:
            redactor.add_secrets(k.strip() for k in str(value).split(","))
        else:
            redactor.add_secret(value)


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


class _Formatter(logging.Formatter):
    """Request lines are printed as bare JSON; everything else as "time LEVEL logger: message"."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        if record.name == REQUEST_LOGGER:
            return record.getMessage()
        return super().format(record)


def setup_logging(level: str = "info") -> None:
    install_redaction()
    handler = logging.StreamHandler()
    handler.setFormatter(_Formatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # Our request lines replace uvicorn's access log; keep its errors.
    logging.getLogger("uvicorn.access").disabled = True


# ---------------------------------------------------------------------------
# Token usage
# ---------------------------------------------------------------------------


def _numeric_usage(obj: Any) -> dict[str, int]:
    """Top-level integer fields of a ``usage`` object, plus well-known nested detail counters."""
    out: dict[str, int] = {}
    if not isinstance(obj, dict):
        return out
    for k, v in obj.items():
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            out[k] = v
        elif isinstance(v, dict) and k.endswith("_details"):
            for dk, dv in v.items():
                if isinstance(dv, int) and not isinstance(dv, bool):
                    out[f"{k.removesuffix('_details')}.{dk}"] = dv
    return out


def usage_from_object(data: Any) -> dict[str, int]:
    """Usage from a JSON response body or one SSE event, in any of the shapes the APIs use."""
    if not isinstance(data, dict):
        return {}
    for holder in (data, data.get("message"), data.get("response")):
        if isinstance(holder, dict) and isinstance(holder.get("usage"), dict):
            return _numeric_usage(holder["usage"])
    return {}


def usage_from_body(body: bytes) -> dict[str, int] | None:
    try:
        u = usage_from_object(json.loads(body))
    except (ValueError, UnicodeDecodeError):
        return None
    return u or None


class StreamUsage:
    """Watches SSE bytes as they pass through and keeps the token usage they report.

    Anthropic puts input tokens in ``message_start`` and output tokens in ``message_delta``;
    OpenAI chat sends a final chunk with ``usage`` (when ``stream_options.include_usage``);
    the Responses API sends it in ``response.completed``. Later values update earlier ones.
    """

    MAX_LINE = 1024 * 1024

    def __init__(self) -> None:
        self._buf = b""
        self.usage: dict[str, int] = {}

    def feed(self, chunk: bytes) -> None:
        self._buf += chunk
        *lines, self._buf = self._buf.split(b"\n")
        if len(self._buf) > self.MAX_LINE:  # not SSE, or a giant line: don't hold on to it
            self._buf = b""
        for line in lines:
            self._line(line)

    def close(self) -> None:
        if self._buf:
            self._line(self._buf)
            self._buf = b""

    def _line(self, line: bytes) -> None:
        line = line.strip()
        if not line.startswith(b"data:"):
            return
        payload = line[5:].strip()
        if not payload.startswith(b"{") or b"usage" not in payload:
            return
        try:
            data = json.loads(payload)
        except ValueError:
            return
        for k, v in usage_from_object(data).items():
            if v or k not in self.usage:  # an Anthropic message_delta's 0s don't wipe earlier counts
                self.usage[k] = v


# ---------------------------------------------------------------------------
# Request lines and bodies
# ---------------------------------------------------------------------------

request_log = logging.getLogger(REQUEST_LOGGER)
bodies_log = logging.getLogger(BODIES_LOGGER)


class RequestLog:
    """Collects the facts about one request and writes them as one JSON line."""

    def __init__(self, method: str, path: str, family: str) -> None:
        self.started = time.monotonic()
        self.fields: dict[str, Any] = {
            "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "method": method,
            "path": path,
            "family": family,
        }
        self.emitted = False

    def set(self, **kw: Any) -> None:
        self.fields.update({k: v for k, v in kw.items() if v is not None})

    def emit(self, status: int, **kw: Any) -> None:
        if self.emitted:
            return
        self.emitted = True
        self.set(**kw)
        self.fields["status"] = status
        self.fields["latency_ms"] = round((time.monotonic() - self.started) * 1000, 1)
        level = logging.INFO if status < 500 else logging.WARNING
        request_log.log(level, json.dumps(self.fields, separators=(",", ":"), ensure_ascii=False))


def log_body(direction: str, path: str, body: bytes, *, truncated: bool = False) -> None:
    """Only called when LOG_BODIES=true. Bodies are cut at BODY_LOG_LIMIT bytes."""
    cut = truncated or len(body) > BODY_LOG_LIMIT
    text = body[:BODY_LOG_LIMIT].decode("utf-8", errors="replace")
    bodies_log.info("%s %s%s: %s", direction, path, " (truncated)" if cut else "", text)

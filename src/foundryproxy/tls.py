"""TLS trust and the shared upstream HTTP client.

Corporate networks often intercept TLS with their own CA. That CA is installed
into the container's system store (``update-ca-certificates``), and this
module makes sure Python actually uses that store:

* primary: ``truststore.SSLContext`` (OS trust store: OpenSSL on Linux, the Keychain on
  macOS, the certificate store on Windows)
* fallback: ``ssl.create_default_context(cafile=$SSL_CERT_FILE)``

httpx would otherwise use ``certifi`` and ignore the corporate CA.

Outside Docker the CA may not be installed system-wide, and installing
it needs admin rights. So the certificates in ``EXTRA_CA_DIR`` (``certs/``) are also added
to every context this process makes, on top of the system store, on all three systems.
"""

from __future__ import annotations

import logging
import os
import ssl
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from .proxy import ProxyConfig, ProxyRoutingTransport

if TYPE_CHECKING:
    from .config import Settings

log = logging.getLogger("foundryproxy.tls")

SYSTEM_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
INSECURE_WARNING = (
    "TLS_INSECURE_SKIP_VERIFY=true: upstream certificates are NOT being checked. "
    "Anyone on the network path can read and change traffic. Use this for diagnostics only."
)

CA_FILE_PATTERNS = ("*.crt", "*.pem", "*.cer")

_injected: str | None = None  # the extra CA PEM text injected last ("" = none), None = not injected


def read_ca_dir(path: str | os.PathLike[str] | None) -> tuple[str, list[str]]:
    """The certificates in a folder (``*.crt``, ``*.pem``, ``*.cer``; PEM or DER) as one PEM text.

    Returns (pem, the files used). Files that hold no usable certificate are skipped with a warning.
    """
    if not path or not os.path.isdir(path):
        return "", []
    files = sorted({str(f) for pattern in CA_FILE_PATTERNS for f in Path(path).glob(pattern) if f.is_file()})
    pems, used = [], []
    for f in files:
        try:
            data = Path(f).read_bytes()
        except OSError as exc:
            log.warning("CA file %s can't be read (%s); skipped", f, exc.strerror)
            continue
        if b"-----BEGIN CERTIFICATE-----" in data:
            pem = data.decode("ascii", errors="replace")
        else:  # DER, as Windows "export certificate" often writes .cer files
            pem = ssl.DER_cert_to_PEM_cert(data)
        try:
            ssl.create_default_context(cadata=pem)
        except (ssl.SSLError, ValueError) as exc:
            log.warning("CA file %s holds no usable certificate (%s); skipped", f, exc)
            continue
        pems.append(pem if pem.endswith("\n") else pem + "\n")
        used.append(f)
    return "".join(pems), used


def _context_class(extra_ca_pem: str) -> type:
    import truststore

    if not extra_ca_pem:
        return truststore.SSLContext

    class SSLContextWithExtraCAs(truststore.SSLContext):  # type: ignore[misc, valid-type]
        """truststore's OS trust store, plus the CAs from certs/."""

        def __init__(self, protocol: int = ssl.PROTOCOL_TLS_CLIENT) -> None:
            super().__init__(protocol)
            self.load_verify_locations(cadata=extra_ca_pem)

    return SSLContextWithExtraCAs


def inject_truststore(extra_ca_pem: str = "") -> bool:
    """Make every library that uses ``ssl`` (azure-identity, requests, urllib) use the OS trust store,
    plus ``extra_ca_pem`` (the CAs from certs/), like :func:`truststore.inject_into_ssl` does."""
    global _injected
    if _injected == extra_ca_pem:
        return True
    try:
        cls = _context_class(extra_ca_pem)
        setattr(ssl, "SSLContext", cls)
        try:
            import urllib3.util.ssl_ as urllib3_ssl

            setattr(urllib3_ssl, "SSLContext", cls)
        except ImportError:  # pragma: no cover - urllib3 comes with azure-identity
            pass
        try:
            import requests.adapters

            if getattr(requests.adapters, "_preloaded_ssl_context", None) is not None:
                setattr(requests.adapters, "_preloaded_ssl_context", cls(ssl.PROTOCOL_TLS_CLIENT))
        except ImportError:  # pragma: no cover
            pass
    except Exception as exc:  # pragma: no cover - platform specific
        log.warning("truststore injection failed (%s); libraries keep their own CA bundles", exc)
        return False
    _injected = extra_ca_pem
    return True


@dataclass
class TLSSetup:
    context: ssl.SSLContext
    source: str
    insecure: bool = False
    relaxed_strict: bool = False
    extra_ca_files: list[str] = field(default_factory=list)
    extra_ca_pem: str = ""

    @classmethod
    def from_settings(cls, settings: "Settings") -> "TLSSetup":
        pem, files = read_ca_dir(settings.extra_ca_dir)
        setup = build_tls(
            relax_x509_strict=settings.tls_relax_x509_strict,
            insecure_skip_verify=settings.tls_insecure_skip_verify,
            extra_ca_pem=pem,
        )
        setup.extra_ca_files, setup.extra_ca_pem = files, pem
        return setup

    def describe(self) -> str:
        flags = []
        if self.relaxed_strict:
            flags.append("VERIFY_X509_STRICT cleared")
        if self.insecure:
            flags.append("VERIFICATION DISABLED")
        extra = f" ({', '.join(flags)})" if flags else ""
        cas = f" + {len(self.extra_ca_files)} CA file(s) from the certs folder" if self.extra_ca_files else ""
        return f"TLS trust: {self.source}{cas}{extra}"


def _truststore_context() -> ssl.SSLContext:
    import truststore

    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def build_tls(relax_x509_strict: bool = False, insecure_skip_verify: bool = False, extra_ca_pem: str = "") -> TLSSetup:
    """Build the SSL context used for every upstream connection."""
    if insecure_skip_verify:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        log.warning(INSECURE_WARNING)
        return TLSSetup(ctx, "none (verification disabled)", insecure=True)

    cafile = os.environ.get("SSL_CERT_FILE") or None
    try:
        ctx = _truststore_context()
        source = "OS trust store via truststore"
    except Exception as exc:
        log.warning("truststore unavailable (%s); falling back to %s", exc, cafile or "Python default CA paths")
        ctx = ssl.create_default_context(cafile=cafile)
        source = f"CA file {cafile}" if cafile else "Python default CA paths"
    if extra_ca_pem:
        ctx.load_verify_locations(cadata=extra_ca_pem)

    relaxed = False
    if relax_x509_strict:
        strict = getattr(ssl, "VERIFY_X509_STRICT", 0)
        if strict and ctx.verify_flags & strict:
            ctx.verify_flags &= ~strict
        relaxed = bool(strict)
    return TLSSetup(ctx, source, relaxed_strict=relaxed)


async def _warn_insecure(request: httpx.Request) -> None:
    log.warning("%s (request to %s)", INSECURE_WARNING, request.url.host)


def create_upstream_client(
    settings: "Settings",
    tls: TLSSetup | None = None,
    proxy: ProxyConfig | None = None,
) -> httpx.AsyncClient:
    """The shared client for all calls to Foundry.

    Proxying is done by :class:`ProxyRoutingTransport` from ``.env`` settings, so
    ``trust_env`` is off: the environment has already been read once, through
    Settings, and reading it again could only disagree.
    """
    tls = tls or TLSSetup.from_settings(settings)
    proxy = proxy or ProxyConfig.from_settings(settings)
    timeout = httpx.Timeout(
        connect=settings.upstream_connect_timeout,
        read=settings.upstream_read_timeout,
        write=settings.upstream_read_timeout,
        pool=settings.upstream_connect_timeout,
    )
    hooks = {"request": [_warn_insecure]} if tls.insecure else {}
    return httpx.AsyncClient(
        transport=ProxyRoutingTransport(proxy, verify=tls.context),
        timeout=timeout,
        trust_env=False,
        event_hooks=hooks,
    )


def log_network_summary(tls: TLSSetup, proxy: ProxyConfig) -> None:
    """Startup log of CA source and proxy settings. Never prints credentials."""
    log.info("%s", tls.describe())
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE"):
        if os.environ.get(var):
            log.info("%s=%s", var, os.environ[var])
    proxy.log_startup()

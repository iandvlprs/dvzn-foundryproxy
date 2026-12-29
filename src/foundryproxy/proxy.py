"""Outbound proxy server support.

Everything that leaves the container can go through a user-configured
HTTP(S) proxy. Settings come only from ``.env``:

* ``HTTPS_PROXY`` / ``HTTP_PROXY``: proxy URLs (empty = direct)
* ``NO_PROXY``: hosts, ``.domain`` suffixes, CIDRs and ``host:port`` that skip it
* ``PROXY_USERNAME`` / ``PROXY_PASSWORD`` (or ``PROXY_PASSWORD_FILE``): basic auth

The app's own httpx client routes each request with :class:`ProxyRoutingTransport`
and :class:`NoProxyMatcher`, so NO_PROXY behaves the same everywhere and is
testable. Other tools (azure-identity's requests transport, the Azure CLI
subprocess) get the same settings through the environment, in both letter cases.
"""

from __future__ import annotations

import ipaddress
import logging
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, MutableMapping
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx

if TYPE_CHECKING:
    from .config import Settings

log = logging.getLogger("foundryproxy.proxy")

ALWAYS_NO_PROXY = ("localhost", "127.0.0.1")
SUPPORTED_SCHEMES = ("http", "https")


class ProxyConfigError(Exception):
    """Bad proxy settings. The message names the variable to fix."""


# ---------------------------------------------------------------------------
# URL building and masking
# ---------------------------------------------------------------------------


def build_proxy_url(raw: str, var: str, username: str = "", password: str = "") -> str:
    """Validate a proxy URL and insert URL-encoded credentials.

    ``PROXY_USERNAME``/``PROXY_PASSWORD`` win over credentials written in the URL,
    so special characters (``@ : / #`` ...) in a password never need escaping by hand.
    Returns "" when ``raw`` is empty (direct connection).
    """
    raw = raw.strip()
    if not raw:
        return ""
    if "://" not in raw:
        raise ProxyConfigError(
            f"{var}={mask_proxy_url(raw)!r} has no scheme. Write it like http://proxy.example.com:8080"
        )
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in SUPPORTED_SCHEMES:
        raise ProxyConfigError(
            f"{var}: proxy scheme {scheme!r} is not supported. Use http:// (or https:// for a TLS proxy)"
        )
    try:
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ProxyConfigError(f"{var}: {mask_proxy_url(raw)!r} has an invalid port") from None
    if not host:
        raise ProxyConfigError(f"{var}: {mask_proxy_url(raw)!r} has no host name")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise ProxyConfigError(f"{var}: a proxy URL is just scheme://host:port, without a path or query")

    user = unquote(parts.username) if parts.username else ""
    pwd = unquote(parts.password) if parts.password else ""
    if username:
        if user:
            log.info("%s contains credentials; PROXY_USERNAME/PROXY_PASSWORD take precedence", var)
        user, pwd = username, password
    elif password:
        raise ProxyConfigError("PROXY_PASSWORD is set but PROXY_USERNAME is empty")

    hostport = f"[{host}]" if ":" in host else host
    if port is not None:
        hostport = f"{hostport}:{port}"
    if user:
        userinfo = quote(user, safe="")
        if pwd:
            userinfo += ":" + quote(pwd, safe="")
        hostport = f"{userinfo}@{hostport}"
    return urlunsplit((scheme, hostport, "", "", ""))


def mask_proxy_url(url: str) -> str:
    """``http://jdoe:secret@proxy:8080`` -> ``http://jdoe:****@proxy:8080``. Safe on garbage input."""
    if not url or "@" not in url:
        return url
    scheme, sep, rest = url.partition("://")
    if not sep:
        scheme, rest = "", url
    userinfo, _, hostpart = rest.rpartition("@")
    user = userinfo.split(":", 1)[0]
    masked = f"{user}:****" if ":" in userinfo else user
    return f"{scheme}{sep}{masked}@{hostpart}"


# ---------------------------------------------------------------------------
# NO_PROXY
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Rule:
    kind: str  # "all" | "net" | "host"
    value: str = ""
    port: int | None = None
    net: ipaddress.IPv4Network | ipaddress.IPv6Network | None = None


class NoProxyMatcher:
    """curl-compatible NO_PROXY matching, plus CIDR ranges.

    * ``*`` matches everything
    * ``example.com`` / ``.example.com`` / ``*.example.com`` match the domain and all subdomains
    * ``10.0.0.0/8`` matches IP literals inside the range
    * ``host:8443`` matches only that port
    """

    def __init__(self, entries: list[str]) -> None:
        self.entries = entries
        self.rules = [r for r in (self._parse(e) for e in entries) if r is not None]

    @classmethod
    def from_string(cls, value: str, always: tuple[str, ...] = ALWAYS_NO_PROXY) -> "NoProxyMatcher":
        return cls(normalize_no_proxy(value, always))

    @staticmethod
    def _parse(entry: str) -> _Rule | None:
        e = entry.strip().lower()
        if not e:
            return None
        if e == "*":
            return _Rule("all")
        if "/" in e:
            try:
                return _Rule("net", net=ipaddress.ip_network(e, strict=False))
            except ValueError:
                log.warning("NO_PROXY entry %r is not a valid CIDR range; ignored", entry)
                return None
        port: int | None = None
        host = e
        if host.startswith("["):  # [::1]:443
            end = host.find("]")
            rest = host[end + 1 :]
            host = host[1:end]
            if rest.startswith(":") and rest[1:].isdigit():
                port = int(rest[1:])
        elif host.count(":") == 1:
            h, _, p = host.partition(":")
            if p.isdigit():
                host, port = h, int(p)
        host = host.removeprefix("*.").lstrip(".")
        return _Rule("host", value=host, port=port)

    def matches(self, host: str, port: int | None = None) -> bool:
        h = host.strip("[]").lower().rstrip(".")
        try:
            ip = ipaddress.ip_address(h)
        except ValueError:
            ip = None
        for r in self.rules:
            if r.kind == "all":
                return True
            if r.kind == "net":
                if ip is not None and ip.version == r.net.version and ip in r.net:  # type: ignore[union-attr]
                    return True
                continue
            if r.port is not None and port is not None and r.port != port:
                continue
            if r.port is not None and port is None:
                continue
            if h == r.value or (ip is None and h.endswith("." + r.value)):
                return True
        return False


def normalize_no_proxy(value: str, always: tuple[str, ...] = ALWAYS_NO_PROXY) -> list[str]:
    entries: list[str] = []
    for part in value.replace(";", ",").replace(" ", ",").split(","):
        part = part.strip()
        if part and part not in entries:
            entries.append(part)
    for a in always:
        if a not in entries:
            entries.append(a)
    return entries


# ---------------------------------------------------------------------------
# Effective config
# ---------------------------------------------------------------------------


@dataclass
class ProxyConfig:
    http_proxy: str = ""  # effective URL, credentials included
    https_proxy: str = ""
    no_proxy: list[str] = field(default_factory=lambda: list(ALWAYS_NO_PROXY))
    added_loopback: bool = False

    @classmethod
    def from_values(
        cls,
        http_proxy: str = "",
        https_proxy: str = "",
        no_proxy: str = "",
        username: str = "",
        password: str = "",
    ) -> "ProxyConfig":
        given = normalize_no_proxy(no_proxy, always=())
        return cls(
            http_proxy=build_proxy_url(http_proxy, "HTTP_PROXY", username, password),
            https_proxy=build_proxy_url(https_proxy, "HTTPS_PROXY", username, password),
            no_proxy=normalize_no_proxy(no_proxy),
            added_loopback=not all(a in given for a in ALWAYS_NO_PROXY),
        )

    @classmethod
    def from_settings(cls, settings: "Settings") -> "ProxyConfig":
        return cls.from_values(
            http_proxy=settings.http_proxy,
            https_proxy=settings.https_proxy,
            no_proxy=settings.no_proxy,
            username=settings.proxy_username,
            password=settings.proxy_password.get_secret_value(),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.http_proxy or self.https_proxy)

    @property
    def matcher(self) -> NoProxyMatcher:
        return NoProxyMatcher(self.no_proxy)

    def proxy_for(self, scheme: str, host: str, port: int | None = None) -> str:
        """The proxy URL a request to ``scheme://host:port`` would use, or "" for direct."""
        url = self.https_proxy if scheme == "https" else self.http_proxy
        if not url or self.matcher.matches(host, port):
            return ""
        return url

    def env(self) -> dict[str, str]:
        """Variables for child processes and libraries that read the environment, both cases."""
        values = {
            "HTTP_PROXY": self.http_proxy,
            "HTTPS_PROXY": self.https_proxy,
            "NO_PROXY": ",".join(self.no_proxy),
        }
        out: dict[str, str] = {}
        for k, v in values.items():
            out[k] = v
            out[k.lower()] = v
        return out

    def apply_to_environ(self, environ: MutableMapping[str, str] | None = None) -> None:
        """Export to os.environ so azure-identity (requests) and the ``az`` subprocess use the same proxy."""
        environ = os.environ if environ is None else environ
        for k, v in self.env().items():
            if v:
                environ[k] = v
            else:
                environ.pop(k, None)

    def describe(self) -> str:
        """One-line summary with credentials masked, for logs and the doctor."""
        if not self.enabled:
            return f"proxy: none (direct connections); NO_PROXY={','.join(self.no_proxy)}"
        return (
            f"proxy: HTTPS_PROXY={mask_proxy_url(self.https_proxy) or '(direct)'} "
            f"HTTP_PROXY={mask_proxy_url(self.http_proxy) or '(direct)'} "
            f"NO_PROXY={','.join(self.no_proxy)}"
        )

    def log_startup(self) -> None:
        log.info("%s", self.describe())
        if self.added_loopback:
            log.info("NO_PROXY: added localhost,127.0.0.1 automatically")


# ---------------------------------------------------------------------------
# httpx transport
# ---------------------------------------------------------------------------


class ProxyRoutingTransport(httpx.AsyncBaseTransport):
    """Sends each request direct or via the proxy, decided by :class:`ProxyConfig`."""

    def __init__(self, config: ProxyConfig, verify: object = True, **transport_kwargs: object) -> None:
        self.config = config
        self._matcher = config.matcher
        # Never retry: a POST to a model may already have been processed (and billed), so a
        # failure goes straight back to the client, which decides.
        transport_kwargs["retries"] = 0
        self._direct = httpx.AsyncHTTPTransport(verify=verify, **transport_kwargs)  # type: ignore[arg-type]
        self._proxied: dict[str, httpx.AsyncHTTPTransport] = {}
        for scheme, url in (("http", config.http_proxy), ("https", config.https_proxy)):
            if url:
                self._proxied[scheme] = httpx.AsyncHTTPTransport(
                    verify=verify, proxy=httpx.Proxy(url), **transport_kwargs  # type: ignore[arg-type]
                )

    def route(self, url: httpx.URL) -> str:
        """'direct' or the scheme of the proxied transport, for logs and tests."""
        scheme = url.scheme
        if scheme not in self._proxied or self._matcher.matches(url.host, url.port or _default_port(scheme)):
            return "direct"
        return scheme

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        route = self.route(request.url)
        if route == "direct":
            return await self._direct.handle_async_request(request)
        try:
            return await self._proxied[route].handle_async_request(request)
        except httpx.ConnectError as exc:
            # Without this, "All connection attempts failed" doesn't say it was the proxy.
            target = mask_proxy_url(self.config.https_proxy if route == "https" else self.config.http_proxy)
            raise httpx.ProxyError(f"cannot connect to proxy server {target}: {exc}", request=request) from exc

    async def aclose(self) -> None:
        await self._direct.aclose()
        for t in self._proxied.values():
            await t.aclose()


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def explain_proxy_error(exc: BaseException) -> str | None:
    """Turn a proxy failure into advice a user can act on, or None if it isn't proxy-related."""
    text = str(exc)
    if isinstance(exc, httpx.ProxyError) or "407" in text:
        if "407" in text:
            return (
                "The proxy server asked for a login (HTTP 407 Proxy Authentication Required). "
                "Set PROXY_USERNAME and PROXY_PASSWORD in .env. If your company proxy uses "
                "Windows login (NTLM/Kerberos), run a local relay such as px or cntlm and point HTTPS_PROXY at it."
            )
        if "cannot connect to proxy" in text.lower():
            return f"Could not reach the proxy server ({text}). Check the host and port in HTTPS_PROXY / HTTP_PROXY."
        return f"The proxy server refused the connection ({text}). Check HTTPS_PROXY / NO_PROXY in .env."
    return None

"""``foundryproxy-doctor``: checks everything the proxy needs and says what to fix.

Run it inside the container:

    scripts/compose.sh exec -u app foundryproxy foundryproxy-doctor

or, outside Docker, with the same environment the proxy uses. It reports:

1. Python and OpenSSL versions, where trusted CAs come from, and any corporate CAs
2. the proxy settings (passwords masked)
3. for each Foundry endpoint and the Entra login host: proxy or direct, the proxy's
   answer to ``CONNECT`` (with a hint for 407), and a TLS handshake. When the handshake
   fails, the certificate chain the network presented is shown.
4. ``AUTH_MODE`` and whether the settings it needs are present (secrets never shown)
5. a token for each scope, and ``az account show`` in ``azure_cli`` mode

It exits 0 when nothing failed, 1 when something did, 2 for unusable settings.
Everything it prints goes through the log redactor, so secrets can't leak into it.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import platform
import shutil
import socket
import ssl
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import unquote, urlparse

from . import __version__
from .config import DEFAULT_SCOPE, ConfigError, ModelStore, Settings
from .logging import install_redaction, redactor, register_settings_secrets, setup_logging
from .proxy import ProxyConfig, ProxyConfigError, mask_proxy_url
from .envfile import load_dotenv_for_cli
from .hostenv import az_install_hint, az_login_hint, in_container, system_name
from .tls import TLSSetup, inject_truststore

OK, WARN, FAIL, INFO = "OK", "WARN", "FAIL", "INFO"
DEFAULT_LOGIN_HOST = "login.microsoftonline.com"
CERT_DIRS = ("/usr/local/share/ca-certificates",)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


@dataclass
class Report:
    write: Callable[[str], None] = print
    counts: dict[str, int] = field(default_factory=lambda: {OK: 0, WARN: 0, FAIL: 0, INFO: 0})

    def section(self, title: str) -> None:
        self.write("")
        self.write(f"== {title} ==")

    def line(self, status: str, text: str, *details: str) -> None:
        self.counts[status] = self.counts.get(status, 0) + 1
        self.write(redactor.redact(f"[{status:>4}] {text}"))
        for d in details:
            for part in str(d).splitlines():
                self.write(redactor.redact(f"         {part}"))

    @property
    def failed(self) -> bool:
        return self.counts[FAIL] > 0


# ---------------------------------------------------------------------------
# 1. Environment and CAs
# ---------------------------------------------------------------------------


def _ca_count(path: str) -> int | None:
    try:
        return Path(path).read_text(errors="replace").count("BEGIN CERTIFICATE")
    except OSError:
        return None


def check_environment(r: Report, settings: Settings, tls: TLSSetup) -> None:
    r.section("Environment")
    r.line(INFO, f"foundryproxy {__version__}, Python {platform.python_version()} ({sys.executable})")
    r.line(INFO, f"{ssl.OPENSSL_VERSION}")
    where = "in the Docker image" if in_container() else f"natively on {system_name()} ({platform.platform(terse=True)})"
    r.line(INFO, f"running {where}")
    if sys.version_info[:2] != (3, 12):
        r.line(WARN, f"Python {platform.python_version()} isn't the pinned 3.12",
               "3.13+ rejects many corporate CAs (VERIFY_X509_STRICT); see TLS_RELAX_X509_STRICT.")
    status = FAIL if tls.insecure else OK
    r.line(status, tls.describe())
    for var in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "PIP_CERT"):
        value = os.environ.get(var)
        if value:
            n = _ca_count(value)
            if n is None:
                r.line(WARN, f"{var}={value} can't be read")
            else:
                r.line(INFO, f"{var}={value} ({n} certificates)")
    corp = []
    for d in dict.fromkeys((str(settings.extra_ca_dir), *CERT_DIRS)):
        p = Path(d)
        if p.is_dir():
            corp += sorted(str(f) for f in p.rglob("*.crt"))
    if corp:
        r.line(INFO, f"corporate/extra CA files: {len(corp)}", *corp)
    else:
        r.line(INFO, "no corporate CA files installed (fine when the network doesn't inspect HTTPS)")


# ---------------------------------------------------------------------------
# 2. Proxy
# ---------------------------------------------------------------------------


def check_proxy(r: Report, proxy: ProxyConfig) -> None:
    r.section("Proxy server")
    r.line(INFO, proxy.describe())
    if proxy.added_loopback:
        r.line(INFO, "NO_PROXY: localhost,127.0.0.1 were added automatically")


# ---------------------------------------------------------------------------
# 3. Endpoints: CONNECT and TLS
# ---------------------------------------------------------------------------


@dataclass
class EndpointResult:
    host: str
    port: int
    route: str  # "direct" or masked proxy URL
    connect_status: int | None = None
    tls_ok: bool = False
    tls_version: str = ""
    error: str = ""
    chain: list[str] = field(default_factory=list)


def _proxy_auth_header(proxy_url: str) -> str:
    u = urlparse(proxy_url)
    if not u.username:
        return ""
    creds = f"{unquote(u.username)}:{unquote(u.password or '')}".encode()
    return f"Proxy-Authorization: Basic {base64.b64encode(creds).decode()}\r\n"


def open_tunnel(host: str, port: int, proxy_url: str, timeout: float) -> tuple[socket.socket | None, int, str]:
    """Connect to the proxy and ask it for a tunnel. Returns (socket or None, status, status line)."""
    u = urlparse(proxy_url)
    phost, pport = u.hostname or "", u.port or (443 if u.scheme == "https" else 80)
    sock = socket.create_connection((phost, pport), timeout=timeout)
    if u.scheme == "https":  # TLS to the proxy itself
        sock = ssl.create_default_context().wrap_socket(sock, server_hostname=phost)
    target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    req = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{_proxy_auth_header(proxy_url)}\r\n"
    sock.sendall(req.encode())
    data = b""
    while b"\r\n\r\n" not in data and len(data) < 65536:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    status_line = data.split(b"\r\n", 1)[0].decode("latin-1", "replace")
    try:
        status = int(status_line.split()[1])
    except (IndexError, ValueError):
        status = 0
    if status != 200:
        sock.close()
        return None, status, status_line
    return sock, status, status_line


def _describe_der(der: bytes) -> str:
    try:
        from cryptography import x509

        c = x509.load_der_x509_certificate(der)
        try:
            ca = c.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
        except x509.ExtensionNotFound:
            ca = False
        expires = getattr(c, "not_valid_after_utc", None) or c.not_valid_after
        kind = "self-signed CA" if c.subject == c.issuer else ("CA" if ca else "server")
        return (f"{kind}: subject={c.subject.rfc4514_string()} | issuer={c.issuer.rfc4514_string()} | "
                f"expires {expires:%Y-%m-%d}")
    except Exception as exc:  # pragma: no cover - cryptography always ships with msal
        return f"(certificate could not be decoded: {exc})"


def presented_chain(sock_factory: Callable[[], socket.socket], host: str) -> list[str]:
    """Handshake WITHOUT verification, only to show which certificates the network presents."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with ctx.wrap_socket(sock_factory(), server_hostname=host) as tls:
        getter = getattr(tls, "get_unverified_chain", None) or getattr(tls._sslobj, "get_unverified_chain", None)
        ders: list[bytes] = []
        if getter:
            for c in getter() or []:
                ders.append(c if isinstance(c, bytes) else c.public_bytes(ssl._ssl.ENCODING_DER))  # type: ignore[attr-defined]
        else:  # pragma: no cover
            leaf = tls.getpeercert(binary_form=True)
            ders = [leaf] if leaf else []
    return [_describe_der(d) for d in ders]


def tls_hint(error: str) -> str:
    e = error.lower()
    if "not marked critical" in e or "x509_strict" in e:
        return "The corporate CA lacks extensions Python is strict about: set TLS_RELAX_X509_STRICT=true."
    if "self-signed" in e or "self signed" in e or "unable to get local issuer" in e or "unknown ca" in e:
        return ("The network shows certificates from a CA this machine doesn't trust (HTTPS inspection). "
                "Run scripts/fetch-corp-certs.sh on the host, then restart (scripts/compose.sh restart).")
    if "hostname mismatch" in e or "doesn't match" in e:
        return "The certificate is for a different host name: check the endpoint URL in models.yaml."
    if "expired" in e:
        return "A certificate in the chain has expired: ask IT, or refresh certs/ with scripts/fetch-corp-certs.sh."
    return ""


def check_endpoint(host: str, port: int, proxy_url: str, ctx: ssl.SSLContext, timeout: float = 10.0) -> EndpointResult:
    res = EndpointResult(host, port, mask_proxy_url(proxy_url) if proxy_url else "direct")

    def raw_socket() -> socket.socket:
        if proxy_url:
            s, status, line = open_tunnel(host, port, proxy_url, timeout)
            res.connect_status = status
            if s is None:
                raise ConnectionError(f"proxy answered CONNECT with: {line or 'nothing'}")
            return s
        return socket.create_connection((host, port), timeout=timeout)

    try:
        sock = raw_socket()
    except (OSError, ConnectionError) as exc:
        res.error = f"{type(exc).__name__}: {exc}"
        return res
    try:
        with ctx.wrap_socket(sock, server_hostname=host) as tls:
            res.tls_ok = True
            res.tls_version = tls.version() or ""
    except ssl.SSLError as exc:
        res.error = f"TLS failed: {getattr(exc, 'verify_message', '') or exc.reason or exc}"
        if isinstance(exc, ssl.SSLCertVerificationError) and exc.verify_message:
            res.error = f"TLS failed: {exc.verify_message}"
        try:
            res.chain = presented_chain(raw_socket, host)
        except Exception as chain_exc:  # noqa: BLE001
            res.chain = [f"(could not fetch the chain: {chain_exc})"]
    except OSError as exc:
        res.error = f"TLS failed: {type(exc).__name__}: {exc}"
    return res


def report_endpoint(r: Report, label: str, res: EndpointResult) -> None:
    where = f"{label} {res.host}:{res.port} via {res.route}"
    if res.connect_status is not None and res.connect_status != 200:
        hint = {
            407: "The proxy wants a login: set PROXY_USERNAME and PROXY_PASSWORD (or check them). "
                 "NTLM/Kerberos-only proxies need a local relay such as px or cntlm.",
            403: "The proxy refuses this host: ask IT to allow it, or add it to NO_PROXY if it's reachable directly.",
            0: "The proxy didn't answer like an HTTP proxy: check HTTPS_PROXY (scheme, host and port).",
        }.get(res.connect_status, "The proxy didn't open a tunnel.")
        r.line(FAIL, f"{where}: CONNECT {res.connect_status or 'failed'}", res.error, hint)
        return
    if res.error and not res.chain and not res.tls_ok and "TLS" not in res.error:
        hint = ("Can't reach the proxy server: check HTTPS_PROXY." if res.route != "direct"
                else "Can't connect: check the host name, DNS, firewall, or whether a proxy server is needed.")
        r.line(FAIL, f"{where}: {res.error}", hint)
        return
    connect = f"CONNECT {res.connect_status}, " if res.connect_status else ""
    if res.tls_ok:
        r.line(OK, f"{where}: {connect}TLS OK ({res.tls_version})")
        return
    details = [res.error]
    if hint := tls_hint(res.error):
        details.append(hint)
    if res.chain:
        details.append("certificates presented:")
        details += [f"  {i}. {c}" for i, c in enumerate(res.chain)]
    r.line(FAIL, f"{where}: {connect}TLS failed", *details)


def endpoint_targets(settings: Settings, store: ModelStore | None, extra: Iterable[str] = ()) -> list[tuple[str, str, int]]:
    """(label, host, port) for every Foundry endpoint in use plus the Entra login host."""
    urls: list[tuple[str, str]] = []
    if store is not None:
        for m in store.registry.models:
            urls.append((f"model {m.name}:", m.base_url))
    if settings.foundry_default_endpoint:
        urls.append(("FOUNDRY_DEFAULT_ENDPOINT", settings.foundry_default_endpoint))
    for e in extra:
        urls.append(("--endpoint", e))
    login = settings.azure_authority_host.strip() or DEFAULT_LOGIN_HOST
    urls.append(("Entra login", login if "://" in login else f"https://{login}"))
    seen: set[tuple[str, int]] = set()
    out = []
    for label, url in urls:
        u = urlparse(url if "://" in url else f"https://{url}")
        if not u.hostname:
            continue
        key = (u.hostname, u.port or 443)
        if key in seen:
            continue
        seen.add(key)
        out.append((label, *key))
    return out


def check_endpoints(r: Report, targets: list[tuple[str, str, int]], proxy: ProxyConfig, ctx: ssl.SSLContext,
                    timeout: float) -> None:
    r.section("Endpoints (proxy, CONNECT, TLS)")
    if not targets:
        r.line(WARN, "no endpoints to check: models.yaml has no models and FOUNDRY_DEFAULT_ENDPOINT is empty")
    for label, host, port in targets:
        res = check_endpoint(host, port, proxy.proxy_for("https", host, port), ctx, timeout)
        report_endpoint(r, label, res)


# ---------------------------------------------------------------------------
# 4. Sign-in settings
# ---------------------------------------------------------------------------

REQUIRED_VARS: dict[str, list[str]] = {
    "azure_cli": [],
    "device_code": ["AUTH_CACHE_DIR"],
    "service_principal_secret": ["AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET"],
    "service_principal_cert": ["AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_CERTIFICATE_PATH"],
    "managed_identity": [],
    "auto": [],
}
OPTIONAL_VARS = ["AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET", "AZURE_CLIENT_CERTIFICATE_PATH",
                 "AZURE_CLIENT_CERTIFICATE_PASSWORD", "AZURE_AUTHORITY_HOST"]
SECRET_VARS = {"AZURE_CLIENT_SECRET", "AZURE_CLIENT_CERTIFICATE_PASSWORD"}


def _setting(settings: Settings, var: str) -> str:
    value = getattr(settings, var.lower(), "")
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    return str(value or "").strip()


def _shown(var: str, value: str) -> str:
    if var in SECRET_VARS:
        return "set (hidden)"
    if var in ("AZURE_TENANT_ID", "AZURE_CLIENT_ID") and len(value) > 8:
        return f"{value[:4]}…{value[-4:]}"
    return value


def check_auth_settings(r: Report, settings: Settings, which: Callable[[str], str | None] = shutil.which) -> None:
    from .auth import AuthConfigError, validate_auth_settings

    r.section("Azure sign-in settings")
    mode = settings.auth_mode
    r.line(INFO, f"AUTH_MODE={mode}")
    required = REQUIRED_VARS.get(mode, [])
    for var in dict.fromkeys(required + OPTIONAL_VARS):
        value = _setting(settings, var)
        # Secrets are worded "X is set" because "X: <word>" would itself look like a secret to the redactor.
        text = (f"{var} is set (value hidden)" if var in SECRET_VARS and value
                else f"{var}: {_shown(var, value) if value else 'missing (required)'}")
        if var in required:
            r.line(OK if value else FAIL, text)
        elif value:
            r.line(INFO, text)
    if mode in ("azure_cli", "auto"):
        az = which("az")
        r.line(OK if az else (FAIL if mode == "azure_cli" else INFO),
               f"Azure CLI: {az or 'not installed'}")
    try:
        validate_auth_settings(settings, which=which)
    except AuthConfigError as exc:
        r.line(FAIL, "the proxy would refuse these settings:", str(exc))


# ---------------------------------------------------------------------------
# 5. Tokens and az account show
# ---------------------------------------------------------------------------


def _jwt_claims(token: str) -> dict[str, Any]:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def _who(claims: dict[str, Any]) -> str:
    bits = []
    for k in ("upn", "unique_name", "preferred_username", "appid", "aud", "tid"):
        if claims.get(k):
            bits.append(f"{k}={claims[k]}")
    return ", ".join(bits)


def check_tokens(r: Report, provider: Any, scopes: list[str], timeout: float) -> None:
    from .auth import AuthError, AuthPending

    r.section("Tokens")

    async def run() -> None:
        try:
            for scope in scopes:
                started = time.monotonic()
                try:
                    token = await asyncio.wait_for(provider.get_token(scope), timeout=timeout)
                except AuthPending as exc:
                    r.line(WARN, f"{scope}: sign-in needed", exc.hint)
                    continue
                except AuthError as exc:
                    r.line(FAIL, f"{scope}: {exc.message}", *([] if exc.hint in exc.message else [exc.hint]))
                    continue
                except asyncio.TimeoutError:
                    r.line(FAIL, f"{scope}: no token after {timeout:.0f}s", "Check the network checks above.")
                    continue
                redactor.add_secret(token, dynamic=True)
                claims = _jwt_claims(token)
                mins = ""
                if isinstance(claims.get("exp"), int):
                    mins = f", valid for {max(0, int((claims['exp'] - time.time()) / 60))} min"
                r.line(OK, f"{scope}: token OK in {time.monotonic() - started:.1f}s{mins}", _who(claims))
        finally:
            await provider.aclose()

    asyncio.run(run())


def check_az_account(r: Report, runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
                     which: Callable[[str], str | None] = shutil.which, timeout: float = 60) -> None:
    az = which("az")
    if not az:
        r.line(FAIL, "az account show: Azure CLI not installed", az_install_hint())
        return
    try:
        proc = runner([az, "account", "show", "--output", "json"], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        r.line(FAIL, f"az account show: no answer after {timeout:.0f}s")
        return
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip().splitlines()
        r.line(FAIL, "az account show failed", *(msg[-3:] or ["(no output)"]),
               az_login_hint())
        return
    try:
        acc = json.loads(proc.stdout)
    except ValueError:
        r.line(WARN, "az account show: unexpected output")
        return
    user = acc.get("user", {})
    r.line(OK, f"az account show: {user.get('type', 'user')} {user.get('name', '?')}",
           f"tenant {acc.get('tenantId', '?')}, subscription {acc.get('name', '?')}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


def _scopes(store: ModelStore | None) -> list[str]:
    if store is None or not store.registry.models:
        return [DEFAULT_SCOPE]
    return list(dict.fromkeys(m.scope for m in store.registry.models))


def run(argv: list[str] | None = None, write: Callable[[str], None] = print) -> int:
    parser = argparse.ArgumentParser(prog="foundryproxy-doctor",
                                     description="Check certificates, proxy, Foundry endpoints and Azure sign-in.")
    parser.add_argument("--endpoint", action="append", default=[], metavar="URL",
                        help="also check this URL (repeatable)")
    parser.add_argument("--no-token", action="store_true", help="skip getting tokens and `az account show`")
    parser.add_argument("--timeout", type=float, default=15.0, help="seconds per network check (default 15)")
    parser.add_argument("--env-file", metavar="PATH",
                        help="settings file to read (default: $ENV_FILE, else .env in the current folder)")
    args = parser.parse_args(argv)

    install_redaction()
    r = Report(write)
    try:
        env_file = load_dotenv_for_cli(args.env_file)
        if env_file:
            r.line(INFO, f"settings read from {env_file}")
        settings = Settings()
    except Exception as exc:  # noqa: BLE001
        r.line(FAIL, "the .env / environment settings are invalid", str(exc))
        return 2
    setup_logging("critical")  # the report says it all; library log lines would only repeat it
    register_settings_secrets(settings)

    try:
        proxy = ProxyConfig.from_settings(settings)
    except ProxyConfigError as exc:
        r.line(FAIL, "proxy settings", str(exc))
        return 2
    proxy.apply_to_environ()
    tls = TLSSetup.from_settings(settings)
    inject_truststore(tls.extra_ca_pem)

    check_environment(r, settings, tls)
    check_proxy(r, proxy)

    r.section("Models")
    store: ModelStore | None = None
    try:
        store = ModelStore(settings.models_file, default_endpoint=settings.foundry_default_endpoint)
        store.load_initial()
        r.line(OK, f"{settings.models_file}: {len(store.registry.models)} model(s)",
               *(f"{m.name} ({m.family}, {m.style}) -> {m.base_url} deployment {m.deployment}"
                 for m in store.registry.models))
    except ConfigError as exc:
        r.line(FAIL, f"{settings.models_file}", str(exc))
        store = None

    check_endpoints(r, endpoint_targets(settings, store, args.endpoint), proxy, tls.context, args.timeout)
    check_auth_settings(r, settings)

    if not args.no_token:
        from .auth import AuthConfigError, build_token_provider

        try:
            provider = build_token_provider(settings, validate=False)
        except AuthConfigError as exc:
            r.section("Tokens")
            r.line(FAIL, "can't set up sign-in", str(exc))
        else:
            check_tokens(r, provider, _scopes(store), max(args.timeout, 30.0))
        if settings.auth_mode == "azure_cli":
            check_az_account(r)

    r.section("Summary")
    c = r.counts
    verdict = "problems found, see FAIL lines above" if r.failed else "all checks passed"
    r.write(f"{c[OK]} ok, {c[WARN]} warning(s), {c[FAIL]} failure(s): {verdict}")
    return 1 if r.failed else 0


def main() -> int:
    return run()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

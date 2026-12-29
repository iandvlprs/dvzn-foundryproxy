"""``foundryproxy-fetch-certs``: save your company's TLS-interception CA certificates into certs/.

The cross-platform version of ``scripts/fetch-corp-certs.sh``: the same options, the same checks and the same ``certs/<name>.crt`` files, but
in plain Python, so it works on Linux, macOS and Windows without bash or openssl.

    python scripts/run_local.py --fetch-certs                 check the usual hosts
    python scripts/run_local.py --fetch-certs --dry-run       just show what it would do
    python scripts/run_local.py --fetch-certs --from-system --match "Example Corp"

What it does (network method, the default):
  1. Connects to each host (through your proxy if one is set) and looks at the certificate
     chain your network presents.
  2. If that chain is signed by a normal public CA, nothing is intercepted: it says
     "no interception detected" and saves nothing.
  3. Otherwise it keeps only the CA certificates (not the website's own certificate), adds
     the root from this computer's trust store if the server left it out, and writes them
     to certs/<name>.crt.

Exit codes: 0 OK, 1 network error, 2 bad arguments.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import os
import re
import socket
import ssl
import subprocess
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import unquote, urlparse

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.serialization import Encoding
from cryptography.x509.oid import NameOID

from .hostenv import system_name

DEFAULT_HOSTS = ["login.microsoftonline.com:443", "management.azure.com:443", "pypi.org:443",
                 "packages.microsoft.com:443"]
LINUX_STORES = ("/etc/ssl/certs", "/usr/local/share/ca-certificates", "/etc/pki/ca-trust/source/anchors")
MACOS_KEYCHAINS = ("/System/Library/Keychains/SystemRootCertificates.keychain", "/Library/Keychains/System.keychain")
SOON = dt.timedelta(days=30)


class UsageError(Exception):
    pass


def info(msg: str) -> None:
    print(msg, file=sys.stderr)


def warn(msg: str) -> None:
    print(f"WARNING: {msg}", file=sys.stderr)


# --- certificates ------------------------------------------------------------------------------


def load_certs(data: bytes) -> list[x509.Certificate]:
    """Every certificate in PEM data (one or many), or a single DER certificate."""
    with warnings.catch_warnings():  # a few public roots have odd serial numbers; they still load
        warnings.simplefilter("ignore")
        if b"-----BEGIN CERTIFICATE-----" in data:
            try:
                return x509.load_pem_x509_certificates(data)
            except ValueError:
                return []
        try:
            return [x509.load_der_x509_certificate(data)]
        except ValueError:
            return []


def fingerprint(c: x509.Certificate) -> str:
    return hashlib.sha256(c.public_bytes(Encoding.DER)).hexdigest()


def is_ca(c: x509.Certificate) -> bool:
    try:
        return bool(c.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
    except x509.ExtensionNotFound:
        return False


def self_signed(c: x509.Certificate) -> bool:
    return c.subject == c.issuer


def short_name(name: x509.Name) -> str:
    for oid in (NameOID.COMMON_NAME, NameOID.ORGANIZATION_NAME):
        attrs = name.get_attributes_for_oid(oid)
        if attrs:
            return str(attrs[0].value)
    return name.rfc4514_string() or "unknown"


def sanitize(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s or "ca"


def expires(c: x509.Certificate) -> dt.datetime:
    return getattr(c, "not_valid_after_utc", None) or c.not_valid_after.replace(tzinfo=dt.timezone.utc)


# --- this computer's trust store ---------------------------------------------------------------


def _files_in(folder: Path) -> list[Path]:
    out = []
    for pattern in ("*.pem", "*.crt", "*.cer"):
        out += [p for p in folder.rglob(pattern) if p.is_file()]
    return sorted(set(out))


def system_ca_certs(store: str | None = None, platform: str | None = None,
                    run: Callable[..., subprocess.CompletedProcess] = subprocess.run) -> list[tuple[x509.Certificate, str]]:
    """(certificate, where it came from) for every CA this computer trusts, or the ones in ``store``."""
    found: list[tuple[x509.Certificate, str]] = []

    def add_file(path: Path) -> None:
        try:
            data = path.read_bytes()
        except OSError:
            return
        found.extend((c, str(path)) for c in load_certs(data))

    if store:
        for f in _files_in(Path(store)):
            add_file(f)
        return found
    system = system_name(platform)
    if system == "windows":
        for name in ("ROOT", "CA"):
            try:
                entries = ssl.enum_certificates(name)  # type: ignore[attr-defined]
            except (AttributeError, OSError):
                continue
            for data, encoding, _trust in entries:
                if encoding == "x509_asn":
                    found.extend((c, f"Windows {name} store") for c in load_certs(data))
    elif system == "macos":
        for keychain in (*MACOS_KEYCHAINS, None):
            cmd = ["security", "find-certificate", "-a", "-p"] + ([keychain] if keychain else [])
            try:
                p = run(cmd, capture_output=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                continue
            found.extend((c, f"Keychain {keychain or 'login'}") for c in load_certs(p.stdout or b""))
    else:
        bundle = ssl.get_default_verify_paths().cafile
        if bundle and os.path.isfile(bundle):
            add_file(Path(bundle))
        for d in LINUX_STORES:
            if os.path.isdir(d):
                for f in _files_in(Path(d)):
                    add_file(f)
    return found


# --- the network -------------------------------------------------------------------------------


@dataclass
class ProxySetup:
    url: str = ""          # http://user:pass@host:port, ready for a CONNECT
    shown: str = ""        # user:****@host:port, for messages
    no_proxy: str = ""

    def for_host(self, host: str) -> str:
        from .proxy import NoProxyMatcher

        if not self.url or NoProxyMatcher.from_string(self.no_proxy, always=()).matches(host):
            return ""
        return self.url


def proxy_setup(arg: str, env: dict[str, str], base: Path) -> ProxySetup:
    from urllib.parse import quote

    raw = arg or env.get("HTTPS_PROXY", "") or env.get("https_proxy", "")
    no_proxy = env.get("NO_PROXY", "") or env.get("no_proxy", "")
    if not raw:
        return ProxySetup(no_proxy=no_proxy)
    if "://" not in raw:
        raise UsageError(f"proxy URL '{raw}' has no scheme (write http://host:port)")
    u = urlparse(raw)
    user, password = env.get("PROXY_USERNAME", ""), env.get("PROXY_PASSWORD", "")
    if not password and env.get("PROXY_PASSWORD_FILE"):
        from .config import resolve_path

        pf = Path(resolve_path(env["PROXY_PASSWORD_FILE"], base))
        try:
            password = pf.read_text(encoding="utf-8").strip("\r\n")
        except OSError:
            pass
    if not user and u.username:
        user, password = unquote(u.username), unquote(u.password or "")
    hostport = f"{u.hostname}:{u.port or (443 if u.scheme == 'https' else 80)}"
    login = f"{quote(user, safe='')}:{quote(password, safe='')}@" if user else ""
    return ProxySetup(f"{u.scheme}://{login}{hostport}", f"{user}:****@{hostport}" if user else hostport, no_proxy)


def presented_chain(host: str, port: int, proxy_url: str, timeout: float) -> list[x509.Certificate]:
    """The certificates the network shows for host:port, without checking them."""
    sock = _connect(host, port, proxy_url, timeout)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with ctx.wrap_socket(sock, server_hostname=host) as tls:
        getter = getattr(tls, "get_unverified_chain", None) or getattr(tls._sslobj, "get_unverified_chain", None)
        ders: list[bytes] = []
        for c in (getter() if getter else None) or []:
            ders.append(c if isinstance(c, bytes) else c.public_bytes(ssl._ssl.ENCODING_DER))  # type: ignore[attr-defined]
        if not ders:  # pragma: no cover - every supported Python has get_unverified_chain
            leaf = tls.getpeercert(binary_form=True)
            ders = [leaf] if leaf else []
    return [x509.load_der_x509_certificate(d) for d in ders]


def _connect(host: str, port: int, proxy_url: str, timeout: float) -> socket.socket:
    from .doctor import open_tunnel

    if not proxy_url:
        return socket.create_connection((host, port), timeout=timeout)
    sock, status, line = open_tunnel(host, port, proxy_url, timeout)
    if sock is None:
        if status == 407:
            raise ConnectionError("proxy asked for a login (HTTP 407): set PROXY_USERNAME/PROXY_PASSWORD")
        raise ConnectionError(f"proxy answered CONNECT with: {line or 'nothing'}")
    return sock


def signed_by_public_ca(chain: list[x509.Certificate], anchors: list[x509.Certificate]) -> bool:
    """Whether a certificate the server sent is a public CA, or was signed by one (offline check)."""
    public = {fingerprint(a) for a in anchors}
    for c in chain:
        if fingerprint(c) in public:
            return True
        for a in anchors:
            if a.subject != c.issuer:
                continue
            try:
                c.verify_directly_issued_by(a)
                return True
            except (ValueError, TypeError, InvalidSignature):
                continue
    return False


# --- main --------------------------------------------------------------------------------------


@dataclass
class Candidate:
    cert: x509.Certificate
    source: str


def _read_env_file(path: Path | None) -> dict[str, str]:
    if path is None or not path.is_file():
        return {}
    from dotenv import dotenv_values

    return {k: v for k, v in dotenv_values(path).items() if v is not None}


def _default_public_bundle() -> str:
    try:
        import certifi

        return certifi.where()
    except ImportError:  # pragma: no cover - certifi comes with httpx
        return ""


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="foundryproxy-fetch-certs",
                                description="Save your company's TLS-interception CA certificates into certs/.")
    p.add_argument("--host", action="append", default=[], metavar="HOST[:PORT]",
                   help="host to check (repeatable). Default: login.microsoftonline.com, management.azure.com, "
                        "pypi.org, packages.microsoft.com and the FOUNDRY_DEFAULT_ENDPOINT host")
    p.add_argument("--proxy", default="", metavar="URL", help="proxy to connect through (default: HTTPS_PROXY)")
    p.add_argument("--out", default="", metavar="DIR", help="where to write certificates (default: certs next to .env)")
    p.add_argument("--env-file", default="", metavar="FILE", help="settings file (default: .env in the current folder)")
    p.add_argument("--from-system", action="store_true", help="copy CAs from this computer's trust store instead")
    p.add_argument("--match", default="", metavar="PATTERN", help="with --from-system: only CAs whose subject matches")
    p.add_argument("--system-store", default="", metavar="DIR",
                   help="folder of certificates to use as the trust store (default: this computer's)")
    p.add_argument("--public-bundle", default="", metavar="FILE", help="public CAs that mean 'no interception'")
    p.add_argument("--timeout", type=float, default=15.0, metavar="SECONDS", help="per host (default 15)")
    p.add_argument("--dry-run", action="store_true", help="show what would be written, write nothing")
    p.add_argument("--force", action="store_true", help="overwrite existing files with different content")
    return p.parse_args(argv)


def run(argv: list[str] | None = None) -> int:  # noqa: C901 - one linear script, like the bash version
    args = parse_args(argv)
    if args.from_system and not args.match:
        raise UsageError('--from-system needs --match PATTERN (for example: --match "Example Corp")')
    if args.from_system and args.host:
        raise UsageError("--host and --from-system can't be used together")
    if args.public_bundle and not os.path.isfile(args.public_bundle):
        raise UsageError(f"--public-bundle {args.public_bundle} is not readable")

    env_path = Path(args.env_file) if args.env_file else Path.cwd() / ".env"
    base = env_path.resolve().parent
    file_env = _read_env_file(env_path)
    env = {**file_env, **{k: v for k, v in os.environ.items()}}
    out_dir = Path(args.out) if args.out else base / "certs"
    proxy = proxy_setup(args.proxy, env, base)

    candidates: list[Candidate] = []
    errors = intercepted = 0
    clean: list[str] = []
    store_cache: list[tuple[x509.Certificate, str]] | None = None

    def store() -> list[tuple[x509.Certificate, str]]:
        nonlocal store_cache
        if store_cache is None:
            store_cache = system_ca_certs(args.system_store or None)
        return store_cache

    store_label = args.system_store or "this computer's trust store"
    if args.from_system:
        try:
            pattern = re.compile(args.match, re.I)
        except re.error as exc:
            raise UsageError(f"--match: {exc}") from None
        for c, where in store():
            if is_ca(c) and pattern.search(c.subject.rfc4514_string()):
                candidates.append(Candidate(c, f"system: {where}"))
        if not candidates:
            warn(f"no CA certificate in {store_label} matches '{args.match}'")
    else:
        hosts = list(args.host)
        if not hosts:
            hosts = list(DEFAULT_HOSTS)
            ep = env.get("FOUNDRY_DEFAULT_ENDPOINT", "")
            if ep:
                u = urlparse(ep if "://" in ep else f"https://{ep}")
                if u.hostname:
                    hosts.append(f"{u.hostname}:{u.port or 443}")
        public = args.public_bundle or _default_public_bundle()
        anchors = load_certs(Path(public).read_bytes()) if public else []
        for target in hosts:
            host, _, port_s = target.rpartition(":") if ":" in target else (target, "", "443")
            try:
                port = int(port_s)
            except ValueError:
                raise UsageError(f"--host {target}: the port must be a number") from None
            proxy_url = proxy.for_host(host)
            via = f"via proxy {proxy.shown}" if proxy_url else "direct"
            info(f"Checking {host}:{port} ({via}) ...")
            try:
                chain = presented_chain(host, port, proxy_url, args.timeout)
            except (OSError, ConnectionError, ssl.SSLError, ValueError) as exc:
                errors += 1
                warn(f"could not get a certificate chain from {host}:{port}: {exc}")
                continue
            if not chain:
                errors += 1
                warn(f"could not get a certificate chain from {host}:{port}: no certificates")
                continue
            if signed_by_public_ca(chain, anchors):
                info(f"  no interception detected for {host} (chain is signed by a public CA)")
                clean.append(host)
                continue
            intercepted += 1
            info(f"  chain for {host} is NOT signed by a public CA: corporate interception (or a private CA)")
            candidates += [Candidate(c, host) for c in chain if is_ca(c)]
            top = chain[-1]
            if not self_signed(top):
                root = next(((c, w) for c, w in store() if c.subject == top.issuer), None)
                if root:
                    candidates.append(Candidate(root[0], f"{host} (root from {store_label})"))
                else:
                    warn(f"the root CA that signed '{short_name(top.issuer)}' was not sent by the server and is "
                         f"not in {store_label}.")
                    warn(f"Export it from your browser (padlock > certificate > top of the chain > export as PEM) "
                         f"into {out_dir}/.")

    rows: list[tuple[str, ...]] = []
    written = 0
    seen_fp: set[str] = set()
    seen_name: set[str] = set()
    now = dt.datetime.now(dt.timezone.utc)
    if not args.dry_run and candidates:
        out_dir.mkdir(parents=True, exist_ok=True)
    for cand in candidates:
        fp = fingerprint(cand.cert)
        if fp in seen_fp:
            continue
        seen_fp.add(fp)
        cn, icn = short_name(cand.cert.subject), short_name(cand.cert.issuer)
        name = sanitize(cn)
        if name in seen_name:
            name = f"{name}-{fp[:8]}"
        seen_name.add(name)
        dest = out_dir / f"{name}.crt"
        status = "new"
        if dest.exists():
            existing = load_certs(dest.read_bytes()) if dest.is_file() else []
            if existing and fingerprint(existing[0]) == fp:
                status = "unchanged"
            elif args.force:
                status = "replaced"
            else:
                status = "SKIPPED (exists, use --force)"
        if args.dry_run and status in ("new", "replaced"):
            status = f"would write ({status})"
        if not args.dry_run and status in ("new", "replaced"):
            dest.write_bytes(cand.cert.public_bytes(Encoding.PEM))
            written += 1
        end = expires(cand.cert)
        if end - now < SOON:
            warn(f"'{cn}' expires within 30 days ({end:%Y-%m-%d})")
        rows.append((status, cn, icn, f"{end:%Y-%m-%d}", fp[:16], cand.source, f"{name}.crt"))

    print()
    if rows:
        table = [("STATUS", "SUBJECT", "ISSUER", "EXPIRES", "SHA256 (first 16)", "FROM", "FILE"), *rows]
        widths = [max(len(r[i]) for r in table) for i in range(len(table[0]))]
        for r in table:
            print("  ".join(cell.ljust(w) for cell, w in zip(r, widths)).rstrip())
        print()
    if not args.from_system and intercepted == 0 and errors == 0:
        print("No interception detected: your network shows the real public certificates.")
        print("certs/ can stay empty.")
    elif args.dry_run:
        print(f"Dry run: nothing written. Run again without --dry-run to save to {out_dir}")
    else:
        print(f"Wrote {written} new certificate(s) to {out_dir}")
        if written:
            print("Next: restart the proxy (Docker: scripts/compose.sh up -d --build; "
                  "without Docker: python scripts/run_local.py).")
    if clean and intercepted:
        print(f"Not intercepted: {' '.join(clean)}")
    if errors:
        print(f"{errors} host(s) could not be checked; see the warnings above.", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return run(argv)
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("Run with --help for usage.", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

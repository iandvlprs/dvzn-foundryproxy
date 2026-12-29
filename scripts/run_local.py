#!/usr/bin/env python3
"""Run FoundryProxy without Docker, on Linux, macOS or Windows.

    python scripts/run_local.py                  set up on first use, then start the proxy
    python scripts/run_local.py --setup          (re)install into .venv, then start
    python scripts/run_local.py --check          check .env, models.yaml and sign-in settings
    python scripts/run_local.py --doctor         find out what's wrong (certificates, proxy, sign-in)
    python scripts/run_local.py --fetch-certs    save your company's CA certificates into certs/
    python scripts/run_local.py --test           run the test suite (installs the test tools)

Options after the command go to it, e.g. `--doctor --no-token` or `--test -k tls`.
`--env-file PATH` reads another settings file (default: .env in this project's folder).

On Windows you can also type `scripts\\run-local` (PowerShell or cmd); on Linux and macOS
`scripts/run-local.sh`. They only call this file.

What it does:
  1. Finds Python 3.12 (this one, `py -3.12` on Windows, pyenv, or python3.12 on PATH).
  2. Creates .venv/ with it and installs requirements.txt and FoundryProxy, the first time
     and whenever requirements.txt or pyproject.toml change. pip uses the proxy server and
     the certificates in certs/ from .env, so this works on a corporate network too.
  3. Runs the command, which reads .env itself.

Only the Python standard library is used here, so it runs before anything is installed.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import shutil
import ssl
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
WANT = (3, 12)
STAMP = "foundryproxy-installed.txt"
CA_PATTERNS = ("*.crt", "*.pem", "*.cer")
PIP_ENV_KEYS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "PROXY_USERNAME", "PROXY_PASSWORD", "PROXY_PASSWORD_FILE",
                "EXTRA_CA_DIR", "CONFIG_DIR")


class LauncherError(Exception):
    """A problem the user must fix; the message says how. Exit code 2."""


def say(msg: str) -> None:
    print(f"run_local: {msg}", file=sys.stderr, flush=True)


# --- .env (a small reader, only for what pip needs; the proxy reads .env itself) ----------------


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=value lines, like docker compose: optional `export`, quotes, and ` #` comments."""
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if value[:1] in ("'", '"') and value[:1] in value[1:]:
            value = value[1:value.index(value[0], 1)]
        else:
            for marker in (" #", "\t#"):
                if marker in value:
                    value = value[: value.index(marker)]
            value = value.strip()
        out[key] = value
    return out


def setting(key: str, env_file: dict[str, str], environ: dict[str, str]) -> str:
    """A shell variable wins over .env, as with compose."""
    for k in (key, key.lower()):
        if k in environ:
            return environ[k]
    return env_file.get(key, "")


def resolve(path: str, base: Path) -> Path:
    p = Path(os.path.expanduser(path))
    return p if p.is_absolute() else base / p


def proxy_url_with_login(url: str, user: str, password: str) -> str:
    """http://host:port + login -> http://user:pass@host:port, unless the URL has a login already."""
    if not url or not user:
        return url
    if "://" not in url:
        url = "http://" + url
    parts = urlsplit(url)
    if "@" in parts.netloc:
        return url
    return f"{parts.scheme}://{quote(user, safe='')}:{quote(password, safe='')}@{parts.netloc}{parts.path}"


def pip_environment(env_file: Path, environ: dict[str, str]) -> dict[str, str]:
    """The proxy settings from .env, in the form pip understands."""
    values = read_env_file(env_file)
    base = env_file.parent
    user = setting("PROXY_USERNAME", values, environ)
    password = setting("PROXY_PASSWORD", values, environ)
    pf = setting("PROXY_PASSWORD_FILE", values, environ)
    if not password and pf:
        try:
            password = resolve(pf, base).read_text(encoding="utf-8").strip("\r\n")
        except OSError:
            raise LauncherError(f"PROXY_PASSWORD_FILE {resolve(pf, base)} can't be read") from None
    out = {}
    for var in ("HTTP_PROXY", "HTTPS_PROXY"):
        value = setting(var, values, environ)
        if value:
            out[var] = out[var.lower()] = proxy_url_with_login(value, user, password)
    no_proxy = setting("NO_PROXY", values, environ)
    if no_proxy:
        out["NO_PROXY"] = out["no_proxy"] = no_proxy
    return out


def ca_files(env_file: Path, environ: dict[str, str]) -> list[Path]:
    values = read_env_file(env_file)
    base = Path(setting("CONFIG_DIR", values, environ) or env_file.parent)
    folder = resolve(setting("EXTRA_CA_DIR", values, environ) or "certs", base)
    if not folder.is_dir():
        return []
    return sorted({f for pattern in CA_PATTERNS for f in folder.glob(pattern) if f.is_file()})


def write_pip_bundle(public_bundle: Path, extra: list[Path], dest: Path) -> Path:
    """pip's public CAs plus the company CAs from certs/, so pip works behind HTTPS inspection."""
    parts = [public_bundle.read_text(encoding="ascii", errors="replace").rstrip("\n") + "\n"]
    for f in extra:
        data = f.read_bytes()
        pem = data.decode("ascii", errors="replace") if b"BEGIN CERTIFICATE" in data else ssl.DER_cert_to_PEM_cert(data)
        parts.append(f"# {f.name}\n{pem.strip()}\n")
    dest.write_text("".join(parts), encoding="ascii")
    return dest


# --- Python 3.12 and the venv ------------------------------------------------------------------


def venv_python(venv: Path, windows: bool | None = None) -> Path:
    windows = os.name == "nt" if windows is None else windows
    return venv / ("Scripts/python.exe" if windows else "bin/python")


def python_version(exe: str, run=subprocess.run) -> tuple[int, int] | None:
    try:
        p = run([exe, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], capture_output=True, text=True,
                timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode != 0:
        return None
    try:
        major, minor = (int(x) for x in p.stdout.strip().split("."))
    except ValueError:
        return None
    return major, minor


def find_python312(run=subprocess.run, which=shutil.which, current: tuple[str, tuple[int, int]] | None = None) -> str | None:
    """A Python 3.12 interpreter: this one, `py -3.12`, pyenv's, or python3.12 on PATH."""
    exe, version = current or (sys.executable, tuple(sys.version_info[:2]))
    if version == WANT:
        return exe
    candidates: list[list[str]] = []
    if which("py"):
        candidates.append(["py", "-3.12"])
    if which("pyenv"):
        candidates.append(["pyenv", "exec", "python3.12"])
    for name in ("python3.12", "python3", "python"):
        found = which(name)
        if found:
            candidates.append([found])
    for cmd in candidates:
        try:
            p = run(cmd + ["-c", "import sys; print(sys.executable); print('%d.%d' % sys.version_info[:2])"],
                    capture_output=True, text=True, timeout=60, cwd=str(ROOT))
        except (OSError, subprocess.TimeoutExpired):
            continue
        lines = p.stdout.strip().splitlines()
        if p.returncode == 0 and len(lines) >= 2 and lines[-1] == "%d.%d" % WANT:
            return lines[-2]
    return None


def install_hint(platform: str | None = None) -> str:
    p = platform or sys.platform
    if p.startswith("win"):
        return ("Install Python 3.12 from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'), "
                "or with pyenv-win: `pyenv install 3.12.10` in this folder.")
    if p == "darwin":
        return "Install Python 3.12 with pyenv (`brew install pyenv`, then `pyenv install` in this folder) or `brew install python@3.12`."
    return ("Install Python 3.12 with pyenv (https://github.com/pyenv/pyenv#installation, then `pyenv install` in "
            "this folder) or your package manager (e.g. `sudo apt install python3.12 python3.12-venv`).")


def requirement_files(dev: bool) -> list[Path]:
    return [ROOT / "requirements.txt", *([ROOT / "requirements-dev.txt"] if dev else [])]


def install_fingerprint(dev: bool) -> str:
    """Changes whenever what would be installed changes."""
    h = hashlib.sha256()
    for f in [*requirement_files(dev), ROOT / "pyproject.toml"]:
        h.update(f.name.encode())
        h.update(f.read_bytes() if f.is_file() else b"-")
    return ("dev:" if dev else "run:") + h.hexdigest()


def needs_install(venv: Path, dev: bool) -> bool:
    """True unless .venv holds exactly what requirements.txt (and -dev, for tests) and pyproject.toml say."""
    stamp = venv / STAMP
    if not venv_python(venv).exists() or not stamp.is_file():
        return True
    return install_fingerprint(dev) not in stamp.read_text().split()


def setup_venv(venv: Path, python312: str, env_file: Path, dev: bool, run=subprocess.run,
               environ: dict[str, str] | None = None) -> None:
    environ = dict(os.environ if environ is None else environ)
    py = venv_python(venv)
    if py.exists():
        version = python_version(str(py), run)
        if version != WANT:
            say(f"{venv} has Python {version}; making a new one with 3.12")
            shutil.rmtree(venv)
    if not py.exists():
        say(f"creating {venv} with {python312}")
        _check(run([python312, "-m", "venv", str(venv)]), "creating the virtual environment failed")
    env = {**environ, **pip_environment(env_file, environ), "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    cas = ca_files(env_file, environ)
    if cas:
        p = run([str(py), "-c", "import pip._vendor.certifi as c; print(c.where())"], capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip():
            bundle = write_pip_bundle(Path(p.stdout.strip()), cas, venv / "pip-ca-bundle.pem")
            env["PIP_CERT"] = str(bundle)
            say(f"pip trusts the {len(cas)} certificate(s) in {cas[0].parent} as well")
    reqs = requirement_files(dev)
    say("installing " + " and ".join(r.name for r in reqs) + " (this takes a minute the first time)")
    _check(run([str(py), "-m", "pip", "install", "-q", "-r", str(reqs[-1])], env=env, cwd=str(ROOT)),
           "installing the requirements failed (see pip's message above; on a company network check HTTPS_PROXY "
           "in .env and run --fetch-certs)")
    _check(run([str(py), "-m", "pip", "install", "-q", "--no-deps", "-e", str(ROOT)], env=env, cwd=str(ROOT)),
           "installing FoundryProxy failed")
    # an install with the test tools also has everything a plain run needs
    lines = [install_fingerprint(False)] + ([install_fingerprint(True)] if dev else [])
    (venv / STAMP).write_text("\n".join(lines) + "\n")


def _check(p: subprocess.CompletedProcess, message: str) -> None:
    if p.returncode != 0:
        raise LauncherError(message)


# --- main --------------------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> tuple[argparse.Namespace, list[str]]:
    p = argparse.ArgumentParser(prog="run_local.py", description="Run FoundryProxy without Docker.",
                                epilog="Anything after the command is passed on to it.")
    cmd = p.add_mutually_exclusive_group()
    cmd.add_argument("--check", action="store_true", help="check the settings and exit")
    cmd.add_argument("--doctor", action="store_true", help="run foundryproxy-doctor")
    cmd.add_argument("--fetch-certs", action="store_true", help="save the company CA certificates into certs/")
    cmd.add_argument("--test", action="store_true", help="run the test suite with coverage")
    p.add_argument("--setup", action="store_true", help="(re)install into .venv first, even if nothing changed")
    p.add_argument("--env-file", metavar="PATH", help="settings file (default: .env in the project folder)")
    p.add_argument("--venv", metavar="DIR", default=str(ROOT / ".venv"), help=argparse.SUPPRESS)
    return p.parse_known_args(argv)


def command_for(args: argparse.Namespace, py: Path, env_file: Path, rest: list[str]) -> list[str]:
    if args.test:
        return [str(py), "-m", "pytest", "--cov", *rest]
    if args.doctor:
        return [str(py), "-m", "foundryproxy.doctor", "--env-file", str(env_file), *rest]
    if args.fetch_certs:
        return [str(py), "-m", "foundryproxy.fetchcerts", "--env-file", str(env_file), *rest]
    return [str(py), "-m", "foundryproxy", "--env-file", str(env_file), *(["--check"] if args.check else []), *rest]


def main(argv: list[str] | None = None, run=subprocess.run) -> int:
    args, rest = parse_args(argv)
    venv = Path(args.venv)
    env_file = Path(args.env_file).expanduser().resolve() if args.env_file else ROOT / ".env"
    needs_env = not (args.test or args.fetch_certs)
    if needs_env and not env_file.is_file():
        raise LauncherError(f"{env_file} is missing. Copy env.example to .env and fill it in "
                            "(the steps are at the top of env.example).")
    if needs_env and not args.doctor and not args.env_file and not (ROOT / "models.yaml").is_file() \
            and "MODELS_FILE" not in read_env_file(env_file) and "MODELS_FILE" not in os.environ:
        raise LauncherError(f"{ROOT / 'models.yaml'} is missing. Copy models.example.yaml to models.yaml and edit it.")

    dev = bool(args.test)
    if args.setup or needs_install(venv, dev):
        python312 = find_python312(run)
        if python312 is None:
            raise LauncherError("Python 3.12 is needed and wasn't found. " + install_hint())
        setup_venv(venv, python312, env_file, dev, run)
    cmd = command_for(args, venv_python(venv), env_file, rest)
    try:
        return run(cmd, cwd=str(ROOT)).returncode
    except KeyboardInterrupt:  # Ctrl+C reaches the proxy too; it shuts down by itself
        return 130


if __name__ == "__main__":
    try:
        sys.exit(main())
    except LauncherError as exc:
        say(str(exc))
        sys.exit(2)

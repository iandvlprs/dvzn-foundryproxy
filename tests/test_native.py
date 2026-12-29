"""Running without Docker, on Linux, macOS and Windows.

The .env loader, path defaults and Windows paths, the certs/ folder without admin rights,
the per-system hints, the requirements files, the launcher (scripts/run_local.py) and its
wrappers, and the background-run examples. System-specific code is tested by telling it
which system it is on, so all of this runs anywhere.
"""

from __future__ import annotations

import importlib.util
import os
import plistlib
import re
import socket
import ssl
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from foundryproxy import hostenv
from foundryproxy.config import ConfigError, Settings, is_absolute_path, resolve_path
from foundryproxy.envfile import find_env_file, load_dotenv_for_cli, load_env_file
from foundryproxy.tls import TLSSetup, build_tls, read_ca_dir

ROOT = Path(__file__).resolve().parent.parent


def _load_launcher():
    spec = importlib.util.spec_from_file_location("run_local", ROOT / "scripts" / "run_local.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rl = _load_launcher()


# --- requirements files and the Python pin -------------------------------------------------------


def _req_lines(path: Path) -> set[str]:
    out = set()
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-r"):
            out.add(line)
    return out


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())


def test_requirements_match_pyproject():
    project = _pyproject()["project"]
    assert _req_lines(ROOT / "requirements.txt") == set(project["dependencies"]), \
        "requirements.txt and pyproject.toml [project] dependencies disagree: update requirements.txt"
    assert _req_lines(ROOT / "requirements-dev.txt") == set(project["optional-dependencies"]["dev"]), \
        "requirements-dev.txt and pyproject.toml [project.optional-dependencies] dev disagree"
    assert "-r requirements.txt" in (ROOT / "requirements-dev.txt").read_text()
    for dep in project["dependencies"]:
        assert re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.]*", dep), f"{dep}: runtime dependencies are pinned"


def test_python_version_file_is_a_312_release():
    version = (ROOT / ".python-version").read_text().strip()
    assert re.fullmatch(r"3\.12\.\d+", version)
    assert _pyproject()["project"]["requires-python"] == ">=3.12,<3.13"


def test_gitattributes_line_endings():
    text = (ROOT / ".gitattributes").read_text()
    for rule in ("*.sh   text eol=lf", "*.ps1  text eol=crlf", "*.cmd  text eol=crlf"):
        assert rule in text


# --- where am I running -------------------------------------------------------------------------


@pytest.mark.parametrize("platform, expected", [("linux", "linux"), ("darwin", "macos"), ("win32", "windows"),
                                                ("freebsd14", "linux")])
def test_system_name(platform, expected):
    assert hostenv.system_name(platform) == expected


def test_cache_dir_per_system(tmp_path):
    home = tmp_path / "home"
    assert hostenv.default_cache_dir("linux", {}, home) == home / ".cache" / "foundryproxy"
    assert hostenv.default_cache_dir("linux", {"XDG_CACHE_HOME": "/xdg"}, home) == Path("/xdg/foundryproxy")
    assert hostenv.default_cache_dir("darwin", {}, home) == home / "Library" / "Caches" / "foundryproxy"
    assert hostenv.default_cache_dir("win32", {"LOCALAPPDATA": "C:/Users/me/AppData/Local"}, home) == \
        Path("C:/Users/me/AppData/Local/foundryproxy")
    assert hostenv.default_cache_dir("win32", {}, home) == home / "AppData" / "Local" / "foundryproxy"


def test_az_hints_per_system():
    assert "winget" in hostenv.az_install_hint("win32", container=False)
    assert "brew install azure-cli" in hostenv.az_install_hint("darwin", container=False)
    assert "install-azure-cli-linux" in hostenv.az_install_hint("linux", container=False)
    assert "rebuild" in hostenv.az_install_hint("linux", container=True)
    assert "compose.sh exec" in hostenv.az_login_hint(container=True)
    assert "on this machine" in hostenv.az_login_hint(container=False)


def test_in_container(monkeypatch):
    monkeypatch.setattr(os.path, "exists", lambda p: p == "/.dockerenv")
    assert hostenv.in_container()
    monkeypatch.setattr(os.path, "exists", lambda p: False)
    assert not hostenv.in_container()


# --- paths ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("path, absolute", [
    ("/etc/x", True), ("C:\\Users\\me\\x.pem", True), ("c:/Users/me/x.pem", True), ("\\\\server\\share\\x", True),
    ("secrets/x", False), ("C:x", False), ("models.yaml", False),
])
def test_absolute_on_any_system(path, absolute):
    assert is_absolute_path(path) is absolute


def test_resolve_path(tmp_path):
    assert resolve_path("secrets/key.txt", tmp_path) == str(tmp_path / "secrets" / "key.txt")
    assert resolve_path("~/m.yaml", tmp_path) == str(Path.home() / "m.yaml")
    assert resolve_path("C:\\Users\\me\\m.yaml", tmp_path) == "C:\\Users\\me\\m.yaml"
    assert resolve_path("secrets/x", Path("/")) == str(Path("/") / "secrets" / "x")


def test_settings_resolve_relative_paths_from_config_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("PROXY_PASSWORD_FILE", "secrets/pw.txt")
    monkeypatch.setenv("AZURE_CLIENT_CERTIFICATE_PATH", "C:/certs/sp.pem")
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "pw.txt").write_text("s3cret\n")
    s = Settings()
    assert s.models_file == tmp_path / "models.yaml"
    assert s.extra_ca_dir == tmp_path / "certs"
    assert s.proxy_password_file == str(tmp_path / "secrets" / "pw.txt")
    assert s.proxy_password.get_secret_value() == "s3cret"  # read after the path was resolved
    assert s.azure_client_certificate_path == "C:/certs/sp.pem"


def test_docker_style_settings_still_work(monkeypatch):
    """What the image and compose set: absolute paths stay, and secrets/x means /secrets/x."""
    for k, v in {"CONFIG_DIR": "/", "MODELS_FILE": "/config/models.yaml", "AUTH_CACHE_DIR": "/data/msal-cache",
                 "EXTRA_CA_DIR": "/certs", "LISTEN_HOST": "0.0.0.0", "LISTEN_PORT": "8080", "PORT": "9000",
                 "PROXY_API_KEYS_FILE": "secrets/keys.txt"}.items():
        monkeypatch.setenv(k, v)
    s = Settings()
    assert (s.models_file, s.auth_cache_dir, s.extra_ca_dir) == \
        (Path("/config/models.yaml"), Path("/data/msal-cache"), Path("/certs"))
    assert s.proxy_api_keys_file == str(Path("/") / "secrets" / "keys.txt")
    assert (s.server_host, s.server_port) == ("0.0.0.0", 8080)


def test_native_listens_on_bind_address_and_port(monkeypatch):
    monkeypatch.setenv("PORT", "8090")
    s = Settings()
    assert (s.server_host, s.server_port) == ("127.0.0.1", 8090)
    monkeypatch.setenv("LISTEN_PORT", "8091")
    monkeypatch.setenv("LISTEN_HOST", "::1")
    s = Settings()
    assert (s.server_host, s.server_port) == ("::1", 8091)
    assert Settings().auth_cache_dir == hostenv.default_cache_dir()


def test_native_exposure_warning(monkeypatch):
    from foundryproxy import app as app_mod

    monkeypatch.setattr(app_mod, "in_container", lambda: False)
    (w,) = app_mod.warn_if_exposed(Settings(bind_address="0.0.0.0"))
    assert "BIND_ADDRESS=0.0.0.0" in w
    assert app_mod.warn_if_exposed(Settings()) == []
    assert len(app_mod.warn_if_exposed(Settings(listen_host="0.0.0.0"))) == 1


# --- the .env loader -----------------------------------------------------------------------------


def test_find_env_file(tmp_path):
    env = tmp_path / ".env"
    assert find_env_file(environ={}, cwd=tmp_path) is None
    env.write_text("PORT=1\n")
    assert find_env_file(environ={}, cwd=tmp_path) == env
    other = tmp_path / "other.env"
    other.write_text("PORT=2\n")
    assert find_env_file("other.env", environ={}, cwd=tmp_path) == other
    assert find_env_file(environ={"ENV_FILE": str(other)}, cwd=tmp_path) == other
    with pytest.raises(ConfigError, match="--env-file: no file at"):
        find_env_file("missing.env", environ={}, cwd=tmp_path)
    with pytest.raises(ConfigError, match="ENV_FILE: no file at"):
        find_env_file(environ={"ENV_FILE": "missing.env"}, cwd=tmp_path)


def test_load_env_file_rules(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n"
        "export PORT=8095   # inline comment\n"
        "MODELS_FILE=C:\\Users\\me\\models.yaml\n"
        "EXTRA_CA_DIR='C:\\certs'\n"
        "LOG_LEVEL=debug\n"
        "FOUNDRY_DEFAULT_ENDPOINT=https://${RESOURCE}.services.ai.azure.com\n"
        "RESOURCE=wrong\n"
        "EMPTY=\n"
        "PRICE=$$5 ${UNSET:-fallback} $RESOURCE\n"
        "PROXY_PASSWORD='pa$word'\n"
    )
    environ = {"LOG_LEVEL": "warning", "RESOURCE": "my-res"}
    loaded = load_env_file(env, environ)
    assert environ["PORT"] == "8095"
    assert environ["MODELS_FILE"] == "C:\\Users\\me\\models.yaml"  # unquoted backslashes stay
    assert environ["EXTRA_CA_DIR"] == "C:\\certs"
    assert environ["LOG_LEVEL"] == "warning"  # the shell wins
    assert environ["RESOURCE"] == "my-res"
    assert environ["FOUNDRY_DEFAULT_ENDPOINT"] == "https://my-res.services.ai.azure.com"
    assert environ["CONFIG_DIR"] == str(tmp_path.resolve())
    assert "LOG_LEVEL" not in loaded and "PORT" in loaded and environ["EMPTY"] == ""
    assert environ["PRICE"] == "$5 fallback my-res"
    assert environ["PROXY_PASSWORD"] == "pa$word"  # 'single quotes' keep $ as it is


def test_load_env_file_keeps_config_dir_from_shell(tmp_path):
    env = tmp_path / ".env"
    env.write_text("PORT=1\n")
    environ = {"config_dir": "/elsewhere"}  # Windows: names ignore case
    load_env_file(env, environ)
    assert "CONFIG_DIR" not in environ


def test_load_env_file_unreadable(tmp_path):
    bad = tmp_path / ".env"
    bad.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(ConfigError, match="can't be read"):
        load_env_file(bad, {})


def test_cli_loader_skips_inside_docker(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text("PORT=8097\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(hostenv, "in_container", lambda: True)
    assert load_dotenv_for_cli() is None and "PORT" not in os.environ
    monkeypatch.setattr(hostenv, "in_container", lambda: False)
    assert load_dotenv_for_cli() == tmp_path / ".env"
    assert os.environ["PORT"] == "8097"


def test_main_reads_env_file(monkeypatch, tmp_path, capsys):
    from foundryproxy import __main__ as main_mod

    models = tmp_path / "models.yaml"
    models.write_text("models: []\n")
    env = tmp_path / "my.env"
    env.write_text("PROXY_API_KEYS=fp-native-key\nAUTH_MODE=managed_identity\nMODELS_FILE=models.yaml\n")
    monkeypatch.setattr(main_mod, "inject_truststore", lambda *a: True)
    assert main_mod.main(["--env-file", str(env), "--check"]) == 0
    assert os.environ["CONFIG_DIR"] == str(tmp_path.resolve())
    assert main_mod.main(["--env-file", str(tmp_path / "nope.env"), "--check"]) == 2
    assert "no file at" in capsys.readouterr().err


def test_doctor_reads_env_file(monkeypatch, tmp_path):
    from foundryproxy import doctor

    (tmp_path / "models.yaml").write_text("models: []\n")
    env = tmp_path / ".env"
    env.write_text("AUTH_MODE=managed_identity\n")
    monkeypatch.setattr(doctor, "inject_truststore", lambda *a: True)
    monkeypatch.setattr(doctor, "check_endpoints", lambda *a, **k: None)
    out: list[str] = []
    assert doctor.run(["--env-file", str(env), "--no-token"], write=out.append) == 0
    text = "\n".join(out)
    assert f"settings read from {env}" in text and "running natively" in text or "in the Docker image" in text


# --- certificates without admin rights -----------------------------------------------------------


def test_read_ca_dir_pem_der_and_junk(tmp_path, pki, caplog):
    d = tmp_path / "certs"
    d.mkdir()
    pem = pki.root_pem.read_text()
    (d / "root.crt").write_text(pem)
    (d / "root-der.cer").write_bytes(ssl.PEM_cert_to_DER_cert(pem))
    (d / "junk.pem").write_text("not a certificate")
    (d / "notes.txt").write_text("ignored")
    text, files = read_ca_dir(d)
    assert [Path(f).name for f in files] == ["root-der.cer", "root.crt"]
    assert text.count("BEGIN CERTIFICATE") == 2
    assert read_ca_dir(tmp_path / "missing") == ("", [])
    assert read_ca_dir(None) == ("", [])


def _handshake(ctx: ssl.SSLContext, port: int) -> None:
    with ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=5), server_hostname="localhost"):
        pass


def test_certs_folder_is_trusted_without_installing(tmp_path, pki, origin):
    d = tmp_path / "certs"
    d.mkdir()
    (d / "corp-root.crt").write_bytes(pki.root_pem.read_bytes())
    with pytest.raises(ssl.SSLCertVerificationError):
        _handshake(build_tls().context, origin)
    setup = TLSSetup.from_settings(Settings(extra_ca_dir=d))
    assert setup.extra_ca_files == [str(d / "corp-root.crt")]
    assert "+ 1 CA file(s) from the certs folder" in setup.describe()
    _handshake(setup.context, origin)


def test_injected_contexts_trust_the_certs_folder(pki, origin):
    """azure-identity, requests and urllib make their own contexts: those must trust certs/ too."""
    import foundryproxy.tls as tls_mod

    saved = (ssl.SSLContext, tls_mod._injected)
    try:
        assert tls_mod.inject_truststore(pki.root_pem.read_text()) is True
        _handshake(ssl.create_default_context(), origin)
        assert tls_mod.inject_truststore(pki.root_pem.read_text()) is True  # same CAs: nothing to do
        assert tls_mod.inject_truststore("") is True
        with pytest.raises(ssl.SSLCertVerificationError):
            _handshake(ssl.create_default_context(), origin)
    finally:
        ssl.SSLContext = saved[0]
        tls_mod._injected = saved[1]
        try:
            import urllib3.util.ssl_ as u

            u.SSLContext = saved[0]
        except ImportError:  # pragma: no cover
            pass


def test_fallback_context_trusts_the_certs_folder(monkeypatch, pki, origin):
    import foundryproxy.tls as tls_mod

    def broken():
        raise RuntimeError("no truststore here")

    monkeypatch.setattr(tls_mod, "_truststore_context", broken)
    setup = build_tls(extra_ca_pem=pki.root_pem.read_text())
    _handshake(setup.context, origin)


# --- the cross-platform certificate fetcher: trust stores per system -----------------------------


def test_system_store_on_windows(monkeypatch, pki):
    from foundryproxy import fetchcerts

    der = ssl.PEM_cert_to_DER_cert(pki.root_pem.read_text())
    monkeypatch.setattr(ssl, "enum_certificates",
                        lambda name: [(der, "x509_asn", True), (b"junk", "pkcs_7_asn", True)] if name == "ROOT" else [],
                        raising=False)
    found = fetchcerts.system_ca_certs(platform="win32")
    assert len(found) == 1 and found[0][1] == "Windows ROOT store"


def test_system_store_on_macos(pki):
    from foundryproxy import fetchcerts

    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(stdout=pki.root_pem.read_bytes() if len(cmd) == 5 else b"")

    found = fetchcerts.system_ca_certs(platform="darwin", run=fake_run)
    assert [c[-1] for c in calls[:2]] == list(fetchcerts.MACOS_KEYCHAINS)
    assert len(found) == 2 and found[0][1].startswith("Keychain /System")


def test_system_store_on_linux_reads_the_os_bundle():
    from foundryproxy import fetchcerts

    found = fetchcerts.system_ca_certs(platform="linux")
    assert found, "the Linux trust store should have public roots"


def test_fetcher_helpers():
    from foundryproxy import fetchcerts

    assert fetchcerts.sanitize("Example Corp Root CA (G2)") == "example-corp-root-ca-g2"
    assert fetchcerts.sanitize("***") == "ca"
    assert fetchcerts.load_certs(b"junk") == []
    assert fetchcerts.load_certs(b"-----BEGIN CERTIFICATE-----\njunk\n-----END CERTIFICATE-----\n") == []


def test_fetcher_argument_errors(tmp_path, capsys):
    from foundryproxy import fetchcerts

    assert fetchcerts.main(["--from-system", "--match", "(", "--system-store", str(tmp_path)]) == 2
    assert fetchcerts.main(["--host", "x:notaport", "--env-file", str(tmp_path / "none")]) == 2
    assert fetchcerts.main(["--public-bundle", str(tmp_path / "none.pem")]) == 2
    assert fetchcerts.main(["--from-system", "--host", "x", "--match", "y"]) == 2
    err = capsys.readouterr().err
    assert "--match" in err and "must be a number" in err and "not readable" in err


def test_fetcher_proxy_password_file_and_url_login(tmp_path):
    from foundryproxy.fetchcerts import UsageError, proxy_setup

    (tmp_path / "pw.txt").write_text("p@ss\n")
    p = proxy_setup("", {"HTTPS_PROXY": "http://proxy.corp:3128", "PROXY_USERNAME": "CORP\\me",
                         "PROXY_PASSWORD_FILE": "pw.txt", "NO_PROXY": ".corp"}, tmp_path)
    assert p.url == "http://CORP%5Cme:p%40ss@proxy.corp:3128" and p.shown == "CORP\\me:****@proxy.corp:3128"
    assert p.for_host("pypi.org") == p.url and p.for_host("x.corp") == ""
    p = proxy_setup("https://a:b@proxy:8443", {}, tmp_path)
    assert p.url == "https://a:b@proxy:8443" and p.shown == "a:****@proxy:8443"
    assert proxy_setup("", {}, tmp_path).for_host("x") == ""
    with pytest.raises(UsageError):
        proxy_setup("proxy:3128", {}, tmp_path)


def test_fetcher_default_hosts_include_the_foundry_endpoint(tmp_path, monkeypatch, capsys):
    from foundryproxy import fetchcerts

    seen = []

    def fake_chain(host, port, proxy_url, timeout):
        seen.append(f"{host}:{port}")
        raise OSError("offline")

    monkeypatch.setattr(fetchcerts, "presented_chain", fake_chain)
    env = tmp_path / ".env"
    env.write_text("FOUNDRY_DEFAULT_ENDPOINT=https://res.services.ai.azure.com:8443/x\n")
    assert fetchcerts.main(["--env-file", str(env)]) == 1
    assert seen == [*fetchcerts.DEFAULT_HOSTS, "res.services.ai.azure.com:8443"]
    assert "5 host(s) could not be checked" in capsys.readouterr().err


# --- the launcher: scripts/run_local.py ----------------------------------------------------------


def test_launcher_reads_env_like_compose(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# c\nexport HTTPS_PROXY=http://p:3128  # work proxy\nPROXY_PASSWORD='p #1'\n"
                   'NO_PROXY="a,b"\nbroken line\nEMPTY=\n')
    values = rl.read_env_file(env)
    assert values == {"HTTPS_PROXY": "http://p:3128", "PROXY_PASSWORD": "p #1", "NO_PROXY": "a,b", "EMPTY": ""}
    assert rl.read_env_file(tmp_path / "missing") == {}
    assert rl.setting("NO_PROXY", values, {"no_proxy": "shell"}) == "shell"
    assert rl.setting("NO_PROXY", values, {}) == "a,b"


def test_launcher_proxy_for_pip(tmp_path):
    assert rl.proxy_url_with_login("proxy:3128", "CORP\\me", "p@ss") == "http://CORP%5Cme:p%40ss@proxy:3128"
    assert rl.proxy_url_with_login("http://u:p@proxy:3128", "x", "y") == "http://u:p@proxy:3128"
    assert rl.proxy_url_with_login("http://proxy:3128", "", "") == "http://proxy:3128"
    (tmp_path / "secrets").mkdir()
    (tmp_path / "secrets" / "pw").write_text("pw!\r\n")
    env = tmp_path / ".env"
    env.write_text("HTTPS_PROXY=http://proxy:3128\nPROXY_USERNAME=me\nPROXY_PASSWORD_FILE=secrets/pw\nNO_PROXY=.corp\n")
    out = rl.pip_environment(env, {})
    assert out["HTTPS_PROXY"] == out["https_proxy"] == "http://me:pw%21@proxy:3128"
    assert out["NO_PROXY"] == ".corp" and "HTTP_PROXY" not in out
    env.write_text("HTTPS_PROXY=http://proxy:3128\nPROXY_USERNAME=me\nPROXY_PASSWORD_FILE=secrets/missing\n")
    with pytest.raises(rl.LauncherError, match="can't be read"):
        rl.pip_environment(env, {})


def test_launcher_pip_bundle_includes_certs(tmp_path, pki):
    certs = tmp_path / "certs"
    certs.mkdir()
    (certs / "a.crt").write_bytes(pki.root_pem.read_bytes())
    (certs / "b.cer").write_bytes(ssl.PEM_cert_to_DER_cert(pki.root_pem.read_text()))
    env = tmp_path / ".env"
    env.write_text("PORT=1\n")
    files = rl.ca_files(env, {})
    assert [f.name for f in files] == ["a.crt", "b.cer"]
    assert rl.ca_files(env, {"EXTRA_CA_DIR": str(tmp_path / "none")}) == []
    public = tmp_path / "public.pem"
    public.write_text("-----BEGIN CERTIFICATE-----\nPUBLIC\n-----END CERTIFICATE-----")
    bundle = rl.write_pip_bundle(public, files, tmp_path / "bundle.pem")
    text = bundle.read_text()
    assert text.count("BEGIN CERTIFICATE") == 3 and "# b.cer" in text
    ssl.create_default_context(cadata=text.split("# a.crt\n", 1)[1])  # the added ones are valid PEM


def test_launcher_finds_python_312(tmp_path):
    assert rl.find_python312(current=("/usr/bin/python3.12", (3, 12))) == "/usr/bin/python3.12"

    def which(name):
        return {"py": "C:/Windows/py.exe", "python3": "/usr/bin/python3"}.get(name)

    def run(cmd, **kw):
        if cmd[:2] == ["py", "-3.12"]:
            return SimpleNamespace(returncode=0, stdout="C:\\Python312\\python.exe\n3.12\n")
        return SimpleNamespace(returncode=0, stdout="/usr/bin/python3\n3.13\n")

    assert rl.find_python312(run, which, current=("x", (3, 13))) == "C:\\Python312\\python.exe"

    def run_none(cmd, **kw):
        if cmd[0] == "/usr/bin/python3":
            raise OSError("gone")
        return SimpleNamespace(returncode=1, stdout="")

    assert rl.find_python312(run_none, which, current=("x", (3, 11))) is None
    assert "python.org" in rl.install_hint("win32") and "brew" in rl.install_hint("darwin")
    assert "apt install python3.12" in rl.install_hint("linux")


def test_launcher_python_version_and_venv_paths(tmp_path):
    assert rl.python_version(sys.executable) == tuple(sys.version_info[:2])
    assert rl.python_version(str(tmp_path / "nope")) is None
    assert rl.python_version(sys.executable, run=lambda *a, **k: SimpleNamespace(returncode=0, stdout="x")) is None
    assert rl.python_version(sys.executable, run=lambda *a, **k: SimpleNamespace(returncode=1, stdout="")) is None
    assert rl.venv_python(tmp_path, windows=True) == tmp_path / "Scripts" / "python.exe"
    assert rl.venv_python(tmp_path, windows=False) == tmp_path / "bin" / "python"


def _fake_venv(tmp_path: Path) -> Path:
    venv = tmp_path / "venv"
    py = rl.venv_python(venv)
    py.parent.mkdir(parents=True)
    py.write_text("")
    return venv


def test_launcher_install_stamp(tmp_path):
    venv = _fake_venv(tmp_path)
    assert rl.needs_install(venv, dev=False)
    (venv / rl.STAMP).write_text(rl.install_fingerprint(False) + "\n")
    assert not rl.needs_install(venv, dev=False) and rl.needs_install(venv, dev=True)
    (venv / rl.STAMP).write_text(rl.install_fingerprint(False) + "\n" + rl.install_fingerprint(True) + "\n")
    assert not rl.needs_install(venv, dev=True)
    assert rl.needs_install(tmp_path / "no-venv", dev=False)


def test_launcher_setup_runs_venv_and_pip(tmp_path, pki):
    calls = []
    venv = tmp_path / "venv"
    certs = tmp_path / "certs"
    certs.mkdir()
    (certs / "corp.crt").write_bytes(pki.root_pem.read_bytes())
    public = tmp_path / "certifi.pem"
    public.write_bytes(pki.root_pem.read_bytes())
    env = tmp_path / ".env"
    env.write_text("HTTPS_PROXY=http://proxy.corp:3128\n")

    def run(cmd, **kw):
        calls.append((cmd, kw.get("env")))
        if cmd[1:3] == ["-m", "venv"]:
            py = rl.venv_python(Path(cmd[3]))
            py.parent.mkdir(parents=True)
            py.write_text("")
        if cmd[1] == "-c":
            return SimpleNamespace(returncode=0, stdout=f"{public}\n")
        return SimpleNamespace(returncode=0, stdout="")

    rl.setup_venv(venv, "/usr/bin/python3.12", env, dev=True, run=run, environ={})
    cmds = [c for c, _ in calls]
    assert cmds[0] == ["/usr/bin/python3.12", "-m", "venv", str(venv)]
    pip = [(c, e) for c, e in calls if "pip" in c]
    assert pip[0][0][-1].endswith("requirements-dev.txt") and pip[1][0][-2:] == ["-e", str(rl.ROOT)]
    assert pip[0][1]["HTTPS_PROXY"] == "http://proxy.corp:3128"
    assert pip[0][1]["PIP_CERT"] == str(venv / "pip-ca-bundle.pem")
    assert not rl.needs_install(venv, dev=True) and not rl.needs_install(venv, dev=False)


def test_launcher_setup_replaces_a_wrong_python_venv_and_reports_pip_failure(tmp_path):
    venv = _fake_venv(tmp_path)
    env = tmp_path / ".env"
    env.write_text("")

    def run(cmd, **kw):
        if cmd[1:2] == ["-c"]:
            return SimpleNamespace(returncode=0, stdout="3.11\n")
        if cmd[1:3] == ["-m", "venv"]:
            py = rl.venv_python(Path(cmd[3]))
            py.parent.mkdir(parents=True)
            py.write_text("")
            return SimpleNamespace(returncode=0, stdout="")
        return SimpleNamespace(returncode=1, stdout="")  # pip fails

    with pytest.raises(rl.LauncherError, match="installing the requirements failed"):
        rl.setup_venv(venv, "py312", env, dev=False, run=run, environ={})
    with pytest.raises(rl.LauncherError, match="creating the virtual environment failed"):
        rl.setup_venv(tmp_path / "v2", "py312", env, dev=False,
                      run=lambda cmd, **kw: SimpleNamespace(returncode=1, stdout=""), environ={})


@pytest.mark.parametrize("argv, expected", [
    ([], ["-m", "foundryproxy", "--env-file", "ENV"]),
    (["--check"], ["-m", "foundryproxy", "--env-file", "ENV", "--check"]),
    (["--doctor", "--no-token"], ["-m", "foundryproxy.doctor", "--env-file", "ENV", "--no-token"]),
    (["--fetch-certs", "--dry-run"], ["-m", "foundryproxy.fetchcerts", "--env-file", "ENV", "--dry-run"]),
    (["--test", "-k", "tls"], ["-m", "pytest", "--cov", "-k", "tls"]),
])
def test_launcher_commands(argv, expected):
    args, rest = rl.parse_args(argv)
    cmd = rl.command_for(args, Path("PY"), Path("ENV"), rest)
    assert cmd == ["PY", *expected]


def test_launcher_main(tmp_path, monkeypatch):
    venv = _fake_venv(tmp_path)
    (venv / rl.STAMP).write_text(rl.install_fingerprint(False) + "\n")
    env = tmp_path / "my.env"
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return SimpleNamespace(returncode=3)

    with pytest.raises(rl.LauncherError, match="is missing. Copy env.example"):
        rl.main(["--venv", str(venv), "--env-file", str(env)], run=run)
    env.write_text("MODELS_FILE=elsewhere.yaml\n")
    assert rl.main(["--venv", str(venv), "--env-file", str(env), "--check"], run=run) == 3
    assert calls == [[str(rl.venv_python(venv)), "-m", "foundryproxy", "--env-file", str(env.resolve()), "--check"]]

    def interrupted(cmd, **kw):
        raise KeyboardInterrupt

    assert rl.main(["--venv", str(venv), "--env-file", str(env)], run=interrupted) == 130

    # needs setup, but no Python 3.12 anywhere
    monkeypatch.setattr(rl, "find_python312", lambda run: None)
    with pytest.raises(rl.LauncherError, match="Python 3.12 is needed"):
        rl.main(["--venv", str(tmp_path / "new"), "--env-file", str(env)], run=run)

    # set up, then run
    monkeypatch.setattr(rl, "find_python312", lambda run: "py312")
    monkeypatch.setattr(rl, "setup_venv", lambda *a, **k: calls.append("setup"))
    calls.clear()
    rl.main(["--venv", str(venv), "--env-file", str(env), "--setup"], run=run)
    assert calls[0] == "setup"


def test_launcher_main_needs_models_yaml(tmp_path, monkeypatch):
    monkeypatch.setattr(rl, "ROOT", tmp_path)
    (tmp_path / ".env").write_text("PORT=1\n")
    with pytest.raises(rl.LauncherError, match="models.yaml is missing"):
        rl.main(["--venv", str(tmp_path / "v")], run=lambda *a, **k: None)


def test_launcher_runs_as_a_script(tmp_path):
    p = subprocess.run([sys.executable, str(ROOT / "scripts" / "run_local.py"), "--env-file", str(tmp_path / "x")],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 2 and "run_local: " in p.stderr and "is missing" in p.stderr
    p = subprocess.run([sys.executable, str(ROOT / "scripts" / "run_local.py"), "--help"],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0 and "--fetch-certs" in p.stdout


# --- wrappers and background examples ------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="the bash wrapper is for Linux and macOS")
def test_unix_wrapper_calls_the_launcher():
    p = subprocess.run(["bash", str(ROOT / "scripts" / "run-local.sh"), "--help"], capture_output=True, text=True,
                       timeout=60)
    assert p.returncode == 0 and "Run FoundryProxy without Docker" in p.stdout


@pytest.mark.parametrize("name", ["run-local.cmd", "run-local.ps1"])
def test_windows_wrappers(name):
    data = (ROOT / "scripts" / name).read_bytes()
    assert b"\r\n" in data and data.count(b"\n") == data.count(b"\r\n"), "Windows scripts need CRLF line endings"
    text = data.decode()
    assert "run_local.py" in text and "py -3" in text and "python" in text


def test_background_examples():
    service = (ROOT / "examples" / "background" / "foundryproxy.service").read_text()
    assert "ExecStart=" in service and "-m foundryproxy --env-file" in service and "WantedBy=default.target" in service
    plist = plistlib.loads((ROOT / "examples" / "background" / "com.foundryproxy.plist").read_bytes())
    assert plist["ProgramArguments"][1:4] == ["-m", "foundryproxy", "--env-file"] and plist["RunAtLoad"]
    task = (ROOT / "examples" / "background" / "register-task.ps1").read_bytes()
    assert b"\r\n" in task and b"Register-ScheduledTask" in task and b"-AtLogOn" in task


def test_env_example_explains_native_runs():
    text = (ROOT / "env.example").read_text()
    assert "WITHOUT DOCKER" in text and "run_local.py --fetch-certs" in text and "scripts\\run-local" in text
    assert "=/secrets/" not in text, "use secrets/... so the same .env works in Docker and without it"

"""Tests for scripts/fetch-corp-certs.sh against in-process TLS servers and proxies."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fetch-corp-certs.sh"

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None or shutil.which("bash") is None or os.name == "nt",
                                reason="needs bash and openssl (tests/test_fetchcerts.py covers every system)")


@pytest.fixture
def store(tmp_path, pki) -> Path:
    """A fake /etc/ssl/certs that holds the corporate root, as IT-managed laptops do."""
    d = tmp_path / "store"
    d.mkdir()
    shutil.copy(pki.root_pem, d / "example-corp-root.pem")
    subprocess.run(["openssl", "rehash", str(d)], check=False, capture_output=True)
    return d


def run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    base.update(env or {})
    return subprocess.run(
        ["bash", str(SCRIPT), "--env-file", "/nonexistent", "--timeout", "5", *args],
        capture_output=True, text=True, env=base, timeout=60,
    )


def crt_names(d: Path) -> list[str]:
    return sorted(p.name for p in d.glob("*.crt")) if d.exists() else []


def test_bad_arguments():
    assert run("--nope").returncode == 2
    assert run("--from-system").returncode == 2
    assert run("--timeout", "abc").returncode == 2
    assert run("--host").returncode == 2
    assert run("--proxy", "proxy-without-scheme:8080", "--host", "x").returncode == 2
    r = run("--help")
    assert r.returncode == 0 and "Usage:" in r.stdout


def test_intercepted_chain_is_saved_with_root(tmp_path, pki, origin, store):
    out = tmp_path / "certs"
    r = run("--host", f"127.0.0.1:{origin}", "--out", str(out), "--system-store", str(store))
    assert r.returncode == 0, r.stderr
    # leaf dropped, intermediate kept, missing root added from the store
    assert crt_names(out) == ["example-corp-issuing-ca.crt", "example-corp-root-ca.crt"]
    assert "NOT signed by a public CA" in r.stderr
    assert "Wrote 2 new certificate(s)" in r.stdout
    for f in out.glob("*.crt"):
        text = subprocess.run(["openssl", "x509", "-noout", "-ext", "basicConstraints", "-in", str(f)],
                              capture_output=True, text=True).stdout
        assert "CA:TRUE" in text

    # the saved CAs really validate the server's leaf
    v = subprocess.run(
        ["openssl", "verify", "-CAfile", str(out / "example-corp-root-ca.crt"),
         "-untrusted", str(out / "example-corp-issuing-ca.crt"), str(pki.leaf_pem)],
        capture_output=True, text=True,
    )
    assert v.returncode == 0, v.stdout + v.stderr

    # idempotent re-run
    r2 = run("--host", f"127.0.0.1:{origin}", "--out", str(out), "--system-store", str(store))
    assert r2.returncode == 0 and r2.stdout.count("unchanged") == 2


def test_missing_root_warns(tmp_path, origin):
    empty = tmp_path / "empty-store"
    empty.mkdir()
    out = tmp_path / "certs"
    r = run("--host", f"127.0.0.1:{origin}", "--out", str(out), "--system-store", str(empty))
    assert r.returncode == 0
    assert crt_names(out) == ["example-corp-issuing-ca.crt"]
    assert "Export it from your browser" in r.stderr


def test_public_chain_means_no_interception(tmp_path, pki, origin, store):
    out = tmp_path / "certs"
    # Pretend the test root is a public CA
    r = run("--host", f"127.0.0.1:{origin}", "--out", str(out), "--system-store", str(store),
            "--public-bundle", str(pki.root_pem))
    assert r.returncode == 0
    assert "No interception detected" in r.stdout
    assert crt_names(out) == []


def test_dry_run_and_force(tmp_path, origin, store):
    out = tmp_path / "certs"
    r = run("--host", f"127.0.0.1:{origin}", "--out", str(out), "--system-store", str(store), "--dry-run")
    assert r.returncode == 0 and "would write (new)" in r.stdout
    assert crt_names(out) == []

    out.mkdir()
    (out / "example-corp-root-ca.crt").write_text("old content\n")
    r = run("--host", f"127.0.0.1:{origin}", "--out", str(out), "--system-store", str(store))
    assert "SKIPPED (exists, use --force)" in r.stdout
    assert (out / "example-corp-root-ca.crt").read_text() == "old content\n"
    r = run("--host", f"127.0.0.1:{origin}", "--out", str(out), "--system-store", str(store), "--force")
    assert "replaced" in r.stdout
    assert "BEGIN CERTIFICATE" in (out / "example-corp-root-ca.crt").read_text()


def test_unreachable_host_exit_1(tmp_path):
    r = run("--host", "127.0.0.1:1", "--out", str(tmp_path / "c"))
    assert r.returncode == 1
    assert "could not get a certificate chain" in r.stderr


def test_through_proxy_with_login(tmp_path, origin, store, auth_proxy):
    out = tmp_path / "certs"
    url = f"http://127.0.0.1:{auth_proxy.port}"
    env = {"PROXY_USERNAME": auth_proxy.username, "PROXY_PASSWORD": auth_proxy.password}
    r = run("--host", f"127.0.0.1:{origin}", "--out", str(out), "--system-store", str(store), "--proxy", url, env=env)
    assert r.returncode == 0, r.stderr
    assert auth_proxy.tunnels == [f"127.0.0.1:{origin}"]
    assert "via proxy j.doe@corp:****@" in r.stderr
    assert auth_proxy.password not in r.stderr + r.stdout
    assert len(crt_names(out)) == 2


def test_proxy_407_is_explained(tmp_path, origin, store, auth_proxy):
    r = run("--host", f"127.0.0.1:{origin}", "--out", str(tmp_path / "c"), "--system-store", str(store),
            "--proxy", f"http://127.0.0.1:{auth_proxy.port}")
    assert r.returncode == 1
    assert "PROXY_USERNAME" in r.stderr


def test_proxy_and_endpoint_from_env_file(tmp_path, origin, store, connect_proxy):
    env_file = tmp_path / ".env"
    env_file.write_text(
        f'# comment\nHTTPS_PROXY="http://127.0.0.1:{connect_proxy.port}"\n'
        f"FOUNDRY_DEFAULT_ENDPOINT=https://127.0.0.1:{origin}/  # inline comment\n"
    )
    out = tmp_path / "certs"
    base = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    r = subprocess.run(
        ["bash", str(SCRIPT), "--env-file", str(env_file), "--host", f"127.0.0.1:{origin}",
         "--out", str(out), "--system-store", str(store), "--timeout", "5"],
        capture_output=True, text=True, env=base, timeout=60,
    )
    assert r.returncode == 0, r.stderr
    assert connect_proxy.tunnels == [f"127.0.0.1:{origin}"]


def test_no_proxy_goes_direct(tmp_path, origin, store, connect_proxy):
    r = run("--host", f"127.0.0.1:{origin}", "--out", str(tmp_path / "c"), "--system-store", str(store),
            "--proxy", f"http://127.0.0.1:{connect_proxy.port}", env={"NO_PROXY": "127.0.0.1"})
    assert r.returncode == 0
    assert connect_proxy.tunnels == []
    assert "(direct)" in r.stderr


def test_from_system(tmp_path, store):
    out = tmp_path / "certs"
    r = run("--from-system", "--match", "example corp", "--system-store", str(store), "--out", str(out))
    assert r.returncode == 0, r.stderr
    assert crt_names(out) == ["example-corp-root-ca.crt"]
    r = run("--from-system", "--match", "Nobody Inc", "--system-store", str(store), "--out", str(tmp_path / "x"))
    assert "no CA certificate" in r.stderr


def test_expiring_soon_warning(tmp_path):
    from tests.helpers.pki import make_pki
    from tests.helpers.servers import https_origin

    soon = make_pki(tmp_path / "pki", inter_days=10)
    with https_origin(soon.chain_pem, soon.leaf_key) as port:
        r = run("--host", f"127.0.0.1:{port}", "--out", str(tmp_path / "c"), "--system-store", str(tmp_path / "pki"))
    assert "expires within 30 days" in r.stderr

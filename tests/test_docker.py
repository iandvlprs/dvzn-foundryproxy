"""Docker tests (opt-in: ``pytest -m docker``, or ``scripts/test-all.sh``).

These build the real image and run it, so they need Docker and take a few minutes. They are
skipped when Docker isn't available. Proxy settings for the build come from your shell, then .env.

  1. the image builds and the container gets healthy
  2. entrypoint.sh installs a new CA from the mounted certs folder, and drops root
  3. scripts/tls-test.sh (mitmproxy between the proxy and a fake Foundry)
  4. scripts/test-py313.sh (the TLS tests under Python 3.13)
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import time
import urllib.request
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

REPO = Path(__file__).resolve().parent.parent
IMAGE = "foundryproxy:local"  # the tag scripts/compose.sh and scripts/tls-test.sh use
# conftest.py removes proxy settings from os.environ before each test; Docker needs the real ones.
HOST_ENV = dict(os.environ)
PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy")


def _docker_ok() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        return subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


if not _docker_ok():
    pytest.skip("Docker isn't available", allow_module_level=True)


def _env_file_value(key: str) -> str:
    env = REPO / ".env"
    if not env.exists():
        return ""
    value = ""
    for line in env.read_text().splitlines():
        k, sep, v = line.strip().partition("=")
        if sep and k.strip().removeprefix("export ").strip() == key:
            value = v.split(" #", 1)[0].strip().strip("\"'")
    return value


def _proxy_build_args() -> list[str]:
    args = []
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        value = HOST_ENV.get(var) or HOST_ENV.get(var.lower()) or _env_file_value(var)
        if value:
            args += ["--build-arg", f"{var}={value}", "--build-arg", f"{var.lower()}={value}"]
    return args


def _run(cmd: list[str], timeout: float = 900, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=HOST_ENV, **kw)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture(scope="session")
def image() -> str:
    uid = os.getuid() or 1000
    gid = os.getgid() if os.getuid() else 1000
    p = _run(["docker", "build", "--network", "host", "-f", str(REPO / "docker" / "Dockerfile"), "-t", IMAGE,
              "--build-arg", f"APP_UID={uid}", "--build-arg", f"APP_GID={gid}", *_proxy_build_args(), str(REPO)],
             timeout=1800)
    assert p.returncode == 0, p.stdout[-3000:] + p.stderr[-3000:]
    return IMAGE


@pytest.fixture
def container_name():
    name = f"foundryproxy-test-{os.getpid()}-{time.monotonic_ns()}"
    yield name
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def _models_file(tmp_path: Path) -> Path:
    models = tmp_path / "models.yaml"
    models.write_text("models:\n  - {name: m, family: openai, style: azure-openai-v1, "
                      "url: \"https://example.invalid\", deployment: d}\n")
    models.chmod(0o644)
    return models


def test_image_builds_and_gets_healthy(image, container_name, tmp_path):
    port = _free_port()
    p = _run(["docker", "run", "-d", "--name", container_name, "-p", f"127.0.0.1:{port}:8080",
              "-e", "PROXY_API_KEYS=fp-docker-test-key", "-e", "AUTH_MODE=managed_identity",
              "-v", f"{_models_file(tmp_path)}:/config/models.yaml:ro",
              "--health-interval", "2s", "--health-start-period", "1s", image])
    assert p.returncode == 0, p.stderr
    deadline = time.time() + 90
    status = ""
    while time.time() < deadline:
        state = json.loads(_run(["docker", "inspect", container_name]).stdout)[0]["State"]
        status = state.get("Health", {}).get("Status", "")
        if status == "healthy" or not state["Running"]:
            break
        time.sleep(1)
    logs = _run(["docker", "logs", container_name])
    assert status == "healthy", logs.stdout[-2000:] + logs.stderr[-2000:]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
        assert r.status == 200
    # `docker exec` itself starts as root; what matters is who runs the proxy (PID 1)
    user = _run(["docker", "exec", container_name, "stat", "-c", "%U", "/proc/1"]).stdout.strip()
    assert user == "app"


def test_entrypoint_installs_new_certs_and_drops_root(image, pki, tmp_path):
    certs = tmp_path / "certs"
    certs.mkdir()
    (certs / "test-root.crt").write_bytes(pki.root_pem.read_bytes())
    os.chmod(certs, 0o755)
    (certs / "test-root.crt").chmod(0o644)
    body = "".join(line for line in pki.root_pem.read_text().splitlines()[1:-1])[:64]
    p = _run(["docker", "run", "--rm", "-v", f"{certs}:/certs:ro", image, "sh", "-c",
              "id -un; tr -d '\\n' < /etc/ssl/certs/ca-certificates.crt"])
    assert p.returncode == 0, p.stderr
    lines = p.stdout.splitlines()
    assert "app" in lines, p.stdout[:300]
    assert body in p.stdout.replace("\n", "")
    assert "updating the trusted CA certificates" in p.stdout + p.stderr


def test_tls_test_script(image):
    p = _run([str(REPO / "scripts" / "tls-test.sh")], timeout=900)
    assert p.returncode == 0, p.stdout[-4000:] + p.stderr[-2000:]


def test_python_313_script():
    p = _run([str(REPO / "scripts" / "test-py313.sh")], timeout=1200)
    assert p.returncode == 0, p.stdout[-4000:] + p.stderr[-2000:]
    assert "passed" in p.stdout

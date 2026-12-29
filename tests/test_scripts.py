"""The shell scripts, run for real but with a stand-in ``docker`` (no Docker needed).

Each test copies the scripts into a throwaway repo folder, puts a fake ``docker`` first on PATH that
records how it was called (arguments and the FP_BUILD_* / APP_* variables), and checks what the
script asked Docker to do. smoke.sh runs against a real proxy talking to a fake Foundry.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_app import foundry, proxy_url, tokens  # noqa: F401  (fixtures for smoke.sh)

REPO = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None,
                                reason="needs bash (Linux, macOS, or Git Bash/WSL on Windows)")

FAKE_DOCKER = r"""#!/usr/bin/env bash
python3 - "$@" <<'PY'
import json, os, sys
keys = ("FP_BUILD_HTTP_PROXY", "FP_BUILD_HTTPS_PROXY", "FP_BUILD_NO_PROXY", "APP_UID", "APP_GID")
with open(os.environ["FAKE_DOCKER_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "env": {k: os.environ[k] for k in keys if k in os.environ}}) + "\n")
PY
case "$1 $2" in
  "compose version") exit 0 ;;
  "image inspect") exit "${FAKE_IMAGE_MISSING:-0}" ;;
esac
exit "${FAKE_DOCKER_EXIT:-0}"
"""


class Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "fakebin"
        self.home = root / "home"
        self.log = root / "docker.log"
        for d in ("scripts", "docker", "fakebin", "home"):
            (root / d).mkdir(parents=True)
        for s in ("compose.sh", "smoke.sh", "tls-test.sh", "test-py313.sh"):
            shutil.copy2(REPO / "scripts" / s, root / "scripts" / s)
        (root / "docker" / "docker-compose.yml").write_text("services: {}\n")
        (root / "docker" / "docker-compose.tls-test.yml").write_text("services: {}\n")
        (root / "models.yaml").write_text("models: []\n")
        (root / ".env").write_text("PORT=8080\n")
        fake = self.bin / "docker"
        fake.write_text(FAKE_DOCKER)
        fake.chmod(0o755)

    def env_file(self, text: str) -> None:
        (self.root / ".env").write_text(text)

    def run(self, script: str, *args: str, docker: bool = True, **env: str) -> subprocess.CompletedProcess:
        path = f"{self.bin}:/usr/bin:/bin" if docker else "/usr/bin:/bin"
        if not docker:  # hide any real docker too
            path = str(self.root / "nodocker")
            (self.root / "nodocker").mkdir(exist_ok=True)
            for tool in ("bash", "python3", "grep", "tail", "cut", "sed", "tr", "id", "mkdir", "dirname"):
                found = shutil.which(tool)
                if found and not (self.root / "nodocker" / tool).exists():
                    (self.root / "nodocker" / tool).symlink_to(found)
        base = {"PATH": path, "HOME": str(self.home), "FAKE_DOCKER_LOG": str(self.log), "LANG": "C.UTF-8"}
        return subprocess.run(["bash", str(self.root / "scripts" / script), *args], env=base | env,
                              capture_output=True, text=True, timeout=60)

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def main_call(self) -> dict:
        calls = [c for c in self.calls() if c["argv"][:2] != ["compose", "version"]]
        assert calls, "docker was not called"
        return calls[-1]


@pytest.fixture
def repo(tmp_path) -> Repo:
    return Repo(tmp_path / "repo")


# --- compose.sh ----------------------------------------------------------------------------------


def test_compose_passes_args_and_uses_repo_root(repo):
    p = repo.run("compose.sh", "up", "-d", "--build")
    assert p.returncode == 0, p.stderr
    call = repo.main_call()
    assert call["argv"] == ["compose", "--project-directory", str(repo.root), "-f",
                            str(repo.root / "docker" / "docker-compose.yml"), "up", "-d", "--build"]
    uid = os.getuid()
    assert call["env"]["APP_UID"] == ("1000" if uid == 0 else str(uid))
    assert (repo.home / ".azure").is_dir()
    assert call["env"]["FP_BUILD_HTTPS_PROXY"] == ""


def test_compose_encodes_proxy_login_into_build_urls(repo):
    repo.env_file("HTTPS_PROXY=http://proxy.corp:3128   # the work proxy\n"
                  "HTTP_PROXY=\"http://proxy.corp:3128\"\n"
                  "NO_PROXY='localhost,.corp'\n"
                  "PROXY_USERNAME=CORP\\j.doe\n"
                  "PROXY_PASSWORD=p@ss:w/rd#1 x\n")
    assert repo.run("compose.sh", "build").returncode == 0
    env = repo.main_call()["env"]
    # "#1 x" after a space-less # stays part of the password; only " #..." starts a comment
    assert env["FP_BUILD_HTTPS_PROXY"] == "http://CORP%5Cj.doe:p%40ss%3Aw%2Frd%231%20x@proxy.corp:3128"
    assert env["FP_BUILD_HTTP_PROXY"] == "http://CORP%5Cj.doe:p%40ss%3Aw%2Frd%231%20x@proxy.corp:3128"
    assert env["FP_BUILD_NO_PROXY"] == "localhost,.corp"


def test_compose_keeps_a_login_already_in_the_url_and_adds_a_scheme(repo):
    repo.env_file("HTTPS_PROXY=http://me:pw@proxy.corp:3128\nHTTP_PROXY=proxy.corp:3128\nPROXY_USERNAME=other\n")
    assert repo.run("compose.sh", "build").returncode == 0
    env = repo.main_call()["env"]
    assert env["FP_BUILD_HTTPS_PROXY"] == "http://me:pw@proxy.corp:3128"
    assert env["FP_BUILD_HTTP_PROXY"] == "http://other:@proxy.corp:3128"


def test_compose_password_file_maps_secrets_path(repo):
    (repo.root / "secrets").mkdir()
    (repo.root / "secrets" / "proxy_password").write_text("s3cret!\r\n")
    repo.env_file("HTTPS_PROXY=http://proxy.corp:3128\nPROXY_USERNAME=jdoe\n"
                  "PROXY_PASSWORD_FILE=/secrets/proxy_password\n")
    assert repo.run("compose.sh", "build").returncode == 0
    assert repo.main_call()["env"]["FP_BUILD_HTTPS_PROXY"] == "http://jdoe:s3cret%21@proxy.corp:3128"


def test_compose_unreadable_password_file_stops(repo):
    repo.env_file("HTTPS_PROXY=http://proxy.corp:3128\nPROXY_USERNAME=jdoe\nPROXY_PASSWORD_FILE=nope.txt\n")
    p = repo.run("compose.sh", "build")
    assert p.returncode == 2 and "PROXY_PASSWORD_FILE" in p.stderr and "can't be read" in p.stderr


def test_compose_build_proxy_can_be_turned_off(repo):
    repo.env_file("HTTPS_PROXY=http://proxy.corp:3128\nPROXY_APPLY_TO_BUILD=False\n")
    assert repo.run("compose.sh", "build").returncode == 0
    env = repo.main_call()["env"]
    assert env["FP_BUILD_HTTPS_PROXY"] == "" and env["FP_BUILD_HTTP_PROXY"] == ""


def test_compose_shell_variables_win_over_env_file(repo):
    repo.env_file("HTTPS_PROXY=http://from-env-file:3128\n")
    assert repo.run("compose.sh", "build", HTTPS_PROXY="http://from-shell:8080", APP_UID="4242").returncode == 0
    env = repo.main_call()["env"]
    assert env["FP_BUILD_HTTPS_PROXY"] == "http://from-shell:8080" and env["APP_UID"] == "4242"


def test_compose_needs_env_and_models(repo):
    (repo.root / ".env").unlink()
    p = repo.run("compose.sh", "up")
    assert p.returncode == 2 and ".env is missing" in p.stderr
    repo.env_file("PORT=8080\n")
    (repo.root / "models.yaml").unlink()
    p = repo.run("compose.sh", "up")
    assert p.returncode == 2 and "models.yaml is missing" in p.stderr
    assert not [c for c in repo.calls() if c["argv"][0] != "compose" or c["argv"][1] != "version"]


def test_compose_without_docker(repo):
    p = repo.run("compose.sh", "up", docker=False)
    assert p.returncode == 1 and "docker is not installed" in p.stderr


# --- tls-test.sh ---------------------------------------------------------------------------------


def test_tls_test_uses_existing_image_and_cleans_up(repo):
    p = repo.run("tls-test.sh")
    assert p.returncode == 0, p.stderr
    argvs = [c["argv"] for c in repo.calls() if c["argv"][:2] != ["compose", "version"]]
    tls_file = str(repo.root / "docker" / "docker-compose.tls-test.yml")
    assert argvs[0] == ["image", "inspect", "foundryproxy:local"]
    assert argvs[1][-6:] == ["up", "--abort-on-container-exit", "--exit-code-from", "check", "--attach", "check"]
    assert tls_file in argvs[1]
    assert argvs[2][-3:] == ["down", "-v", "--remove-orphans"]
    assert not any("build" in a for a in argvs)


@pytest.mark.parametrize("args, env", [(["--build"], {}), ([], {"FAKE_IMAGE_MISSING": "1"})])
def test_tls_test_builds_when_asked_or_missing(repo, args, env):
    assert repo.run("tls-test.sh", *args, **env).returncode == 0
    argvs = [c["argv"] for c in repo.calls()]
    assert any(a[-1] == "build" and str(repo.root / "docker" / "docker-compose.yml") in a for a in argvs)


def test_tls_test_reports_failure_and_still_cleans_up(repo):
    p = repo.run("tls-test.sh", FAKE_DOCKER_EXIT="3")
    assert p.returncode == 3
    assert repo.calls()[-1]["argv"][-3:] == ["down", "-v", "--remove-orphans"]


# --- test-py313.sh -------------------------------------------------------------------------------


def test_py313_defaults_proxy_and_certs(repo):
    (repo.root / "certs").mkdir()
    repo.env_file("HTTPS_PROXY=\"http://proxy.corp:3128\"\n")
    assert repo.run("test-py313.sh").returncode == 0
    argv = repo.main_call()["argv"]
    assert argv[:5] == ["run", "--rm", "--network", "host", "-e"]
    assert "HTTPS_PROXY=http://proxy.corp:3128" in argv and "https_proxy=http://proxy.corp:3128" in argv
    assert f"{repo.root}/certs:/usr/local/share/ca-certificates/corp:ro" in argv
    assert f"{repo.root}:/src:ro" in argv and "python:3.13-slim-bookworm" in argv
    assert argv[-3:] == ["tests/test_tls_strict.py", "tests/test_tls.py", "tests/test_proxy.py"]


def test_py313_passes_pytest_args(repo):
    assert repo.run("test-py313.sh", "tests/", "-k", "strict", NO_PROXY="localhost").returncode == 0
    argv = repo.main_call()["argv"]
    assert argv[-3:] == ["tests/", "-k", "strict"]
    assert "NO_PROXY=localhost" in argv
    assert not any(a.endswith("ca-certificates/corp:ro") for a in argv)


# --- smoke.sh ------------------------------------------------------------------------------------


def _smoke(repo: Repo, *args: str, **env: str) -> subprocess.CompletedProcess:
    if not shutil.which("curl"):
        pytest.skip("curl is not installed")
    return repo.run("smoke.sh", *args, **env)


def test_smoke_all_pass(repo, proxy_url):  # noqa: F811
    repo.env_file(f"PORT={proxy_url.rsplit(':', 1)[1]}\nPROXY_API_KEYS=fp-client-key, other-key\n")
    p = _smoke(repo)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "[PASS] readyz" in p.stdout
    assert "[PASS] Anthropic claude-sonnet-4-5:" in p.stdout and "[PASS] OpenAI gpt-4o streaming:" in p.stdout
    assert "5 passed, 0 failed" in p.stdout


def test_smoke_key_file_only_and_chosen_model(repo, proxy_url):  # noqa: F811
    keys = repo.root / "keys.txt"
    keys.write_text("# client keys\nfp-client-key  # laptop\n")
    repo.env_file(f"PROXY_API_KEYS_FILE={keys}\n")
    p = _smoke(repo, "--url", proxy_url + "/", "--only", "anthropic", "--anthropic", "sonnet")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "Anthropic sonnet streaming" in p.stdout and "OpenAI" not in p.stdout


def test_smoke_wrong_key(repo, proxy_url):  # noqa: F811
    p = _smoke(repo, "--url", proxy_url, "--key", "fp-wrong")
    assert p.returncode == 1 and "rejected the API key" in p.stdout


def test_smoke_upstream_failure_is_a_fail(repo, proxy_url):  # noqa: F811
    p = _smoke(repo, "--url", proxy_url, "--key", "fp-client-key", "--only", "openai", "--openai", "no-such-model")
    assert p.returncode == 1 and "[FAIL] OpenAI no-such-model: HTTP 404" in p.stdout


def test_smoke_not_running_and_bad_args(repo):
    p = _smoke(repo, "--url", "http://127.0.0.1:9", "--key", "k")
    assert p.returncode == 1 and "not reachable" in p.stdout
    p = _smoke(repo, "--bogus")
    assert p.returncode == 2 and "unknown option" in p.stderr
    repo.env_file("PORT=8080\n")
    p = _smoke(repo)
    assert p.returncode == 2 and "no API key" in p.stderr
    p = _smoke(repo, "--help")
    assert p.returncode == 0 and "Smoke test" in p.stdout

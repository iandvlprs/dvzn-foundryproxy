"""The `foundryproxy` command (__main__)."""

from __future__ import annotations

import subprocess
import sys

import pytest

import foundryproxy.__main__ as main_mod
from foundryproxy.__main__ import main

MODELS = "models:\n  - {name: m, family: openai, style: azure-openai-v1, url: \"https://x.example\", deployment: d}\n"


@pytest.fixture
def env(monkeypatch, tmp_path):
    models = tmp_path / "models.yaml"
    models.write_text(MODELS)
    monkeypatch.setenv("MODELS_FILE", str(models))
    monkeypatch.setenv("AUTH_MODE", "managed_identity")
    monkeypatch.setenv("PROXY_API_KEYS", "fp-main-test-key")
    monkeypatch.setattr(main_mod, "setup_logging", lambda level: None)  # keep pytest's log capture
    monkeypatch.setattr(main_mod, "inject_truststore", lambda *a: True)
    return models


def test_check_ok(env, caplog):
    with caplog.at_level("INFO"):
        assert main(["--check"]) == 0
    assert "configuration OK: 1 model(s)" in caplog.text


def test_check_fails_on_bad_models_file(env, caplog):
    env.write_text("models: [")
    assert main(["--check"]) == 2


def test_check_fails_without_keys(env, monkeypatch):
    monkeypatch.delenv("PROXY_API_KEYS")
    assert main(["--check"]) == 2


def test_bad_setting_value(env, monkeypatch, capsys):
    monkeypatch.setenv("AUTH_MODE", "nonsense")
    assert main([]) == 2
    assert "Configuration error" in capsys.readouterr().err


def test_bad_proxy_url(env, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "://nohost")
    assert main(["--check"]) == 2


def test_start_runs_uvicorn_on_listen_host(env, monkeypatch):
    calls = {}
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: calls.update(app=app, **kw))
    monkeypatch.setenv("LISTEN_HOST", "127.0.0.1")
    assert main([]) == 0
    assert calls["host"] == "127.0.0.1" and calls["port"] == 8080
    assert calls["access_log"] is False and calls["log_config"] is None and calls["server_header"] is False


def test_start_refused_when_check_fails(env, monkeypatch):
    import uvicorn

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.delenv("PROXY_API_KEYS")
    assert main([]) == 2


def test_module_entry_point_in_subprocess(env, tmp_path):
    proc = subprocess.run([sys.executable, "-m", "foundryproxy", "--check"], capture_output=True, text=True,
                          timeout=60, env={"MODELS_FILE": str(env), "AUTH_MODE": "managed_identity",
                                           "PROXY_API_KEYS": "fp-sub-key", "PATH": "/usr/bin:/bin",
                                           "HOME": str(tmp_path)})
    assert proc.returncode == 0, proc.stderr
    assert "configuration OK" in proc.stderr
    assert "fp-sub-key" not in proc.stderr

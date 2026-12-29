from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.helpers.pki import Pki, make_pki
from tests.helpers.servers import ConnectProxy, https_origin

_ENV_PREFIXES = (
    "PORT", "BIND_ADDRESS", "LOG_", "MODELS_FILE", "FOUNDRY_", "AUTH_", "AZURE_", "UPSTREAM_",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "PROXY_", "EXTRA_CA_DIR", "TLS_", "LISTEN_", "CONFIG_DIR", "ENV_FILE",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests must not pick up the developer's (or CI sandbox's) real proxy/Azure settings."""
    for key in list(os.environ):
        if key.upper().startswith(_ENV_PREFIXES):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture(scope="session")
def pki(tmp_path_factory: pytest.TempPathFactory) -> Pki:
    return make_pki(tmp_path_factory.mktemp("pki"))


@pytest.fixture
def origin(pki: Pki):
    with https_origin(pki.chain_pem, pki.leaf_key) as port:
        yield port


@pytest.fixture
def connect_proxy():
    p = ConnectProxy().start()
    yield p
    p.stop()


@pytest.fixture
def auth_proxy():
    p = ConnectProxy(username="j.doe@corp", password="p@ss:w/rd#1").start()
    yield p
    p.stop()


@pytest.fixture
def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent

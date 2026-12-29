"""env.example documents exactly the settings the code reads, each one properly."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from foundryproxy.clientauth import PLACEHOLDER_KEY
from foundryproxy.config import Settings

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "env.example"
SETTING_LINE = re.compile(r"^#?\s?([A-Z][A-Z0-9_]*)=", re.M)
LABELS = ("[REQUIRED", "[OPTIONAL", "[ADVANCED")
INTERNAL = {"HOME", "FP_BUILD_HTTP_PROXY", "FP_BUILD_HTTPS_PROXY", "FP_BUILD_NO_PROXY"}


def code_variables() -> set[str]:
    """Every variable read by the app (Settings), the compose file and scripts/compose.sh."""
    names = {f.upper() for f in Settings.model_fields}
    compose = (ROOT / "docker" / "docker-compose.yml").read_text()
    names |= set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*)", compose))
    wrapper = (ROOT / "scripts" / "compose.sh").read_text()
    names |= set(re.findall(r"setting ([A-Z_][A-Z0-9_]*)", wrapper))
    names |= set(re.findall(r"\$\{([A-Z]+_[UG]ID):-", wrapper))
    return names - INTERNAL


def documented_variables() -> set[str]:
    return set(SETTING_LINE.findall(EXAMPLE.read_text()))


def blocks() -> dict[str, str]:
    """The comment block above each variable's first setting line."""
    out: dict[str, str] = {}
    current: list[str] = []
    for line in EXAMPLE.read_text().splitlines():
        m = re.match(r"^# ([A-Z][A-Z0-9_]*)(?: / ([A-Z][A-Z0-9_]*))?  \[", line)
        if m:
            current = [line]
            for name in filter(None, m.groups()):
                out.setdefault(name, "")
            names = [n for n in m.groups() if n]
            for n in names:
                out[n] = line
            last = names
            continue
        if current and line.startswith("#"):
            current.append(line)
            for n in last:
                out[n] = "\n".join(current)
        else:
            current = []
    return out


def test_every_code_variable_is_documented():
    missing = code_variables() - documented_variables()
    assert not missing, f"read by the code but not in env.example: {sorted(missing)}"


def test_nothing_documented_that_the_code_doesnt_read():
    extra = documented_variables() - code_variables()
    assert not extra, f"in env.example but not read by the code: {sorted(extra)}"


@pytest.mark.parametrize("name", sorted(code_variables()))
def test_each_variable_has_label_default_and_example(name):
    block = blocks().get(name)
    assert block, f"{name} has no '# {name}  [LABEL]' explanation block"
    assert any(label in block for label in LABELS), f"{name}: no REQUIRED/OPTIONAL/ADVANCED label"
    assert "Default" in block, f"{name}: no default"
    assert "Example" in block, f"{name}: no example value"
    assert len(block.splitlines()) >= 4, f"{name}: explanation too short"


def test_file_loads_as_is(monkeypatch, tmp_path):
    """The active lines parse, and the only change needed is the placeholder key."""
    active = {}
    for line in EXAMPLE.read_text().splitlines():
        if line and not line.startswith("#"):
            k, _, v = line.partition("=")
            active[k] = v
    assert active["PROXY_API_KEYS"] == PLACEHOLDER_KEY
    for k, v in active.items():
        monkeypatch.setenv(k, v)
    s = Settings()
    assert s.auth_mode == "azure_cli" and s.port == 8080 and s.bind_address == "127.0.0.1"


def test_safety_warnings_and_guides_present():
    text = EXAMPLE.read_text()
    assert "NEVER COMMIT" in text
    assert "!!! DANGER" in text and "TLS_INSECURE_SKIP_VERIFY" in text
    assert "secrets.token_urlsafe(32)" in text
    assert "Which one do I pick?" in text and "Do I need a proxy?" in text
    for recipe in "ABCDEF":
        assert f"--- {recipe}. " in text
    order = ["QUICK START", "NETWORK AND PORT", "CLIENT API KEYS", "SIGNING IN TO AZURE", "FOUNDRY ENDPOINTS",
             "CORPORATE NETWORK", "LOGGING", "TIMEOUTS AND ADVANCED"]
    positions = [text.index(h) for h in order]
    assert positions == sorted(positions)
    for mode in ("azure_cli", "device_code", "service_principal_secret", "service_principal_cert",
                 "managed_identity", "auto"):
        assert f"--- {mode}" in text or f"/ {mode}" in text, mode


# --- models.example.yaml ---------------------------------------------------------------------------


def test_models_example_loads_and_documents_every_field():
    from foundryproxy.config import DefaultModelCfg, DefaultsCfg, EndpointCfg, ModelCfg, load_models_file

    path = ROOT / "models.example.yaml"
    reg = load_models_file(path, env={"FOUNDRY_DEFAULT_ENDPOINT": "https://x.services.ai.azure.com"})
    families = {m.family for m in reg.models}
    assert families == {"anthropic", "openai"}
    text = path.read_text()
    assert "ADD A MODEL IN 3 STEPS" in text
    for cls in (DefaultsCfg, EndpointCfg, ModelCfg, DefaultModelCfg):
        for field in cls.model_fields:
            assert re.search(rf"#\s+{field}\b", text), f"models.example.yaml doesn't explain '{field}'"
    for style in ("anthropic-foundry", "azure-openai-v1", "azure-openai-legacy"):
        assert style in text

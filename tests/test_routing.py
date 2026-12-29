from __future__ import annotations

import pytest

from foundryproxy.config import build_registry
from foundryproxy.routing import OPERATIONS, RoutingError, resolve_model

MESSAGES = OPERATIONS["messages"]
CHAT = OPERATIONS["chat_completions"]
EMBED = OPERATIONS["embeddings"]


def registry(default_model: dict | None = None):
    raw = {
        "endpoints": {"f": {"url": "https://res.services.ai.azure.com"}, "a": {"url": "https://aoai.openai.azure.com"}},
        "models": [
            {"name": "claude-sonnet-4-5", "aliases": ["sonnet"], "family": "anthropic", "style": "anthropic-foundry",
             "endpoint": "f", "deployment": "claude-sonnet-4-5-dep"},
            {"name": "gpt-4o", "family": "openai", "style": "azure-openai-v1", "endpoint": "a", "deployment": "gpt-4o-prod"},
            {"name": "gpt-4o-legacy", "family": "openai", "style": "azure-openai-legacy", "endpoint": "a",
             "deployment": "gpt 4o/legacy", "api_version": "2024-10-21"},
        ],
    }
    if default_model:
        raw["default_model"] = default_model
    return build_registry(raw)


# --- 1. model lookup ---------------------------------------------------------------


def test_lookup_by_name_and_alias():
    reg = registry()
    assert resolve_model(reg, "claude-sonnet-4-5", MESSAGES).deployment == "claude-sonnet-4-5-dep"
    assert resolve_model(reg, "sonnet", MESSAGES).name == "claude-sonnet-4-5"
    assert resolve_model(reg, " gpt-4o ", CHAT).name == "gpt-4o"


def test_default_fallback_per_family():
    reg = registry({"anthropic": "sonnet", "openai": "gpt-4o"})
    assert resolve_model(reg, "claude-opus-unknown", MESSAGES).name == "claude-sonnet-4-5"
    assert resolve_model(reg, None, MESSAGES).name == "claude-sonnet-4-5"
    assert resolve_model(reg, "text-embedding-unknown", EMBED).name == "gpt-4o"


# --- 2. wrong family -> 400 ---------------------------------------------------------


@pytest.mark.parametrize("defaults", [None, {"anthropic": "sonnet", "openai": "gpt-4o"}])
def test_wrong_family_is_400_even_with_defaults(defaults):
    reg = registry(defaults)
    with pytest.raises(RoutingError) as exc:
        resolve_model(reg, "gpt-4o", MESSAGES)
    assert exc.value.status_code == 400
    assert "is an OpenAI-format model and can't be used on /v1/messages" in exc.value.message
    assert "claude-sonnet-4-5" in exc.value.message  # suggests what would work
    with pytest.raises(RoutingError, match="Anthropic-format model") as exc:
        resolve_model(reg, "sonnet", CHAT)
    assert exc.value.status_code == 400


def test_model_must_be_a_string():
    with pytest.raises(RoutingError, match="must be a string") as exc:
        resolve_model(registry(), 42, CHAT)
    assert exc.value.status_code == 400


# --- 3. unknown model -> 404 listing models -------------------------------------------


def test_unknown_model_is_404_with_list():
    with pytest.raises(RoutingError) as exc:
        resolve_model(registry(), "gpt-5-turbo", CHAT)
    err = exc.value
    assert err.status_code == 404 and err.error_type == "not_found_error"
    assert "'gpt-5-turbo' is not configured" in err.message
    assert "gpt-4o, gpt-4o-legacy" in err.message
    assert "claude" not in err.message  # only the caller's family is listed


def test_missing_model_without_default_is_400():
    with pytest.raises(RoutingError, match="'model' is required") as exc:
        resolve_model(registry(), None, MESSAGES)
    assert exc.value.status_code == 400


def test_empty_registry_message():
    reg = build_registry({"models": []})
    with pytest.raises(RoutingError, match="none are configured; add one to models.yaml"):
        resolve_model(reg, "x", CHAT)


# --- 4. headers -------------------------------------------------------------------------

from foundryproxy.routing import build_upstream_headers, parse_body, rewrite_body  # noqa: E402


def test_header_rewrite_anthropic():
    inbound = [
        ("Host", "127.0.0.1:8080"),
        ("x-api-key", "fp-client-key"),
        ("Authorization", "Bearer fp-client-key"),
        ("anthropic-version", "2023-06-01"),
        ("anthropic-beta", "prompt-caching-2024-07-31"),
        ("anthropic-beta", "output-128k-2025-02-19"),
        ("Content-Length", "123"),
        ("Content-Type", "application/json; charset=utf-8"),
        ("Connection", "keep-alive, X-Custom-Hop"),
        ("X-Custom-Hop", "drop me"),
        ("Keep-Alive", "timeout=5"),
        ("Transfer-Encoding", "chunked"),
        ("Proxy-Authorization", "Basic abc"),
        ("TE", "trailers"),
        ("Upgrade", "h2c"),
        ("Accept-Encoding", "gzip"),
        ("Cookie", "a=b"),
        ("api-key", "azure-key"),
        ("User-Agent", "claude-cli/2.0"),
        ("x-stainless-retry-count", "0"),
    ]
    out = build_upstream_headers(inbound, "ENTRA", MESSAGES)
    assert out == {
        "authorization": "Bearer ENTRA",
        "content-type": "application/json",
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "prompt-caching-2024-07-31, output-128k-2025-02-19",
        "user-agent": "claude-cli/2.0",
        "x-stainless-retry-count": "0",
    }
    assert "fp-client-key" not in str(out)


def test_header_defaults():
    out = build_upstream_headers({"x-api-key": "k"}, "T", MESSAGES)
    assert out["anthropic-version"] == "2023-06-01"  # Foundry's Anthropic endpoint requires it
    out = build_upstream_headers({"authorization": "Bearer k", "OpenAI-Beta": "assistants=v2"}, "T", CHAT)
    assert out == {"authorization": "Bearer T", "content-type": "application/json", "openai-beta": "assistants=v2"}
    assert "anthropic-version" not in out


# --- 5. body -------------------------------------------------------------------------------


def test_rewrite_model_to_deployment():
    import json

    reg = registry()
    m = resolve_model(reg, "sonnet", MESSAGES)
    body = {"model": "sonnet", "max_tokens": 10, "stream": True, "messages": [{"role": "user", "content": "héllo ✓"}]}
    out = json.loads(rewrite_body(body, m))
    assert out["model"] == "claude-sonnet-4-5-dep"
    assert {k: v for k, v in out.items() if k != "model"} == {k: v for k, v in body.items() if k != "model"}
    assert body["model"] == "sonnet"  # caller's dict untouched
    assert "héllo ✓".encode() in rewrite_body(body, m)


def test_default_model_gets_filled_in():
    import json

    reg = registry({"openai": "gpt-4o"})
    body = parse_body(b'{"input": "hello"}')
    m = resolve_model(reg, body.get("model"), EMBED)
    assert json.loads(rewrite_body(body, m))["model"] == "gpt-4o-prod"


@pytest.mark.parametrize("raw,needle", [(b"", "empty"), (b"  ", "empty"), (b"{nope", "not valid JSON"),
                                        (b"[1,2]", "JSON object"), (b"\xff\xfe", "not valid JSON")])
def test_bad_bodies_are_400(raw, needle):
    with pytest.raises(RoutingError, match=needle) as exc:
        parse_body(raw)
    assert exc.value.status_code == 400


# --- 2. URL builders ---------------------------------------------------------------------------

from foundryproxy.config import ResolvedModel  # noqa: E402
from foundryproxy.routing import build_upstream_url, prepare_upstream  # noqa: E402


def m(style: str, base: str, deployment: str = "dep", api_version: str | None = None) -> ResolvedModel:
    family = "anthropic" if style == "anthropic-foundry" else "openai"
    return ResolvedModel("x", (), family, style, base, deployment, api_version, "scope")


@pytest.mark.parametrize("base", [
    "https://r.services.ai.azure.com",
    "https://r.services.ai.azure.com/",
    "https://r.services.ai.azure.com/anthropic",
    "https://r.services.ai.azure.com/anthropic/v1/",
])
def test_anthropic_foundry_urls(base):
    model = m("anthropic-foundry", base)
    assert build_upstream_url(model, MESSAGES) == "https://r.services.ai.azure.com/anthropic/v1/messages"
    assert build_upstream_url(model, OPERATIONS["count_tokens"]) == \
        "https://r.services.ai.azure.com/anthropic/v1/messages/count_tokens"


@pytest.mark.parametrize("base", ["https://a.openai.azure.com", "https://a.openai.azure.com/openai/v1"])
def test_azure_openai_v1_urls(base):
    model = m("azure-openai-v1", base)
    assert build_upstream_url(model, CHAT) == "https://a.openai.azure.com/openai/v1/chat/completions"
    assert build_upstream_url(model, OPERATIONS["responses"]) == "https://a.openai.azure.com/openai/v1/responses"
    assert build_upstream_url(model, EMBED) == "https://a.openai.azure.com/openai/v1/embeddings"


def test_azure_openai_legacy_urls():
    model = m("azure-openai-legacy", "https://a.openai.azure.com/openai", deployment="gpt 4o/legacy", api_version="2024-10-21")
    assert build_upstream_url(model, CHAT) == \
        "https://a.openai.azure.com/openai/deployments/gpt%204o%2Flegacy/chat/completions?api-version=2024-10-21"
    assert build_upstream_url(model, EMBED) == \
        "https://a.openai.azure.com/openai/deployments/gpt%204o%2Flegacy/embeddings?api-version=2024-10-21"
    assert build_upstream_url(model, OPERATIONS["responses"]) == \
        "https://a.openai.azure.com/openai/responses?api-version=2024-10-21"


@pytest.mark.parametrize("style,op", [("azure-openai-v1", "count_tokens"), ("azure-openai-legacy", "messages"),
                                      ("anthropic-foundry", "chat_completions")])
def test_unsupported_combinations(style, op):
    with pytest.raises(RoutingError, match="not supported") as exc:
        build_upstream_url(m(style, "https://x.example", api_version="1"), OPERATIONS[op])
    assert exc.value.status_code == 400


# --- whole pipeline -----------------------------------------------------------------------------


class FakeTokens:
    def __init__(self):
        self.scopes = []

    async def get_token(self, scope):
        self.scopes.append(scope)
        return "ENTRA-TOKEN"


async def test_prepare_upstream_end_to_end():
    import json

    tokens = FakeTokens()
    req = await prepare_upstream(
        MESSAGES,
        {"x-api-key": "fp-client", "anthropic-version": "2023-06-01", "host": "localhost:8080"},
        b'{"model":"sonnet","max_tokens":5,"stream":true,"messages":[]}',
        registry(),
        tokens,
    )
    assert req.method == "POST"
    assert req.url == "https://res.services.ai.azure.com/anthropic/v1/messages"
    assert req.headers["authorization"] == "Bearer ENTRA-TOKEN"
    assert "x-api-key" not in req.headers and "host" not in req.headers
    assert json.loads(req.content)["model"] == "claude-sonnet-4-5-dep"
    assert req.stream is True
    assert tokens.scopes == ["https://cognitiveservices.azure.com/.default"]

    chat = await prepare_upstream(CHAT, {"authorization": "Bearer fp"}, b'{"model":"gpt-4o-legacy","messages":[]}',
                                  registry(), tokens)
    assert chat.url.endswith("/openai/deployments/gpt%204o%2Flegacy/chat/completions?api-version=2024-10-21")
    assert chat.stream is False


async def test_bad_request_never_signs_in():
    tokens = FakeTokens()
    with pytest.raises(RoutingError):
        await prepare_upstream(MESSAGES, {}, b'{"model":"gpt-4o"}', registry(), tokens)
    assert tokens.scopes == []

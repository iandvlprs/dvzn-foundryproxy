"""Turn a client request into an upstream Foundry request.

Steps for every call:

1. **Model lookup** (:func:`resolve_model`): the body's ``model`` is matched by
   name or alias in models.yaml, falling back to the family's ``default_model``.
   Wrong family -> 400, unknown -> 404 listing what's available.
2. **URL** (:func:`build_upstream_url`): built from the model's endpoint and style.
3. **Body** (:func:`rewrite_body`): ``model`` becomes the Foundry deployment name.
4. **Headers** (:func:`build_upstream_headers`): client keys and hop-by-hop
   headers are dropped, the Entra token is added, Anthropic headers pass through.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable, Mapping
from urllib.parse import quote, urlencode

from .config import ModelRegistry, ResolvedModel
from .errors import ProxyHTTPError

if TYPE_CHECKING:
    from .auth import TokenProvider

# ---------------------------------------------------------------------------
# Operations (one per inbound route)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Operation:
    name: str
    family: str  # "anthropic" | "openai"
    path: str  # inbound path


OPERATIONS: dict[str, Operation] = {
    op.name: op
    for op in (
        Operation("messages", "anthropic", "/v1/messages"),
        Operation("count_tokens", "anthropic", "/v1/messages/count_tokens"),
        Operation("chat_completions", "openai", "/v1/chat/completions"),
        Operation("responses", "openai", "/v1/responses"),
        Operation("embeddings", "openai", "/v1/embeddings"),
    )
}


class RoutingError(ProxyHTTPError):
    """A client mistake: 400 (bad request / wrong family) or 404 (unknown model)."""

    def __init__(self, message: str, *, status_code: int = 400, error_type: str = "invalid_request_error") -> None:
        super().__init__(message, status_code=status_code, error_type=error_type)


# ---------------------------------------------------------------------------
# 1. Model lookup
# ---------------------------------------------------------------------------

_FAMILY_NAME = {"anthropic": "Anthropic", "openai": "OpenAI"}
_FAMILY_LABEL = {"anthropic": "Anthropic (/v1/messages)", "openai": "OpenAI (/v1/chat/completions, /v1/responses, /v1/embeddings)"}


def resolve_model(registry: ModelRegistry, requested: Any, op: Operation) -> ResolvedModel:
    """Find the model for this request, or raise a 400/404 the client can act on."""
    if requested is not None and not isinstance(requested, str):
        raise RoutingError("'model' must be a string")
    name = (requested or "").strip()

    found = registry.find(name) if name else None
    if found is not None:
        if found.family != op.family:
            other = [n for n in registry.names(op.family)]
            raise RoutingError(
                f"Model {name!r} is an {_FAMILY_NAME[found.family]}-format model and can't be used on {op.path}. "
                f"Send it to the {_FAMILY_LABEL[found.family]} endpoint instead"
                + (f", or use one of: {', '.join(other)}." if other else "."),
                status_code=400,
            )
        return found

    fallback = registry.default_for(op.family)
    if fallback is not None:
        return fallback

    available = registry.names(op.family)
    listed = ", ".join(available) if available else "none are configured; add one to models.yaml"
    if not name:
        raise RoutingError(f"'model' is required. Available {op.family} models: {listed}.")
    raise RoutingError(
        f"Model {name!r} is not configured on this proxy. Available {op.family} models: {listed}.",
        status_code=404,
        error_type="not_found_error",
    )


# ---------------------------------------------------------------------------
# 4. Headers
# ---------------------------------------------------------------------------

# RFC 9110 §7.6.1 hop-by-hop headers, plus proxy-only ones.
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
# Never forwarded: client credentials (the client's proxy key must not leave the
# container), Host/length (httpx sets them), Azure key headers, cookies, and
# accept-encoding (httpx negotiates compression itself and decodes for us).
DROP = frozenset(
    {"host", "content-length", "authorization", "x-api-key", "api-key", "cookie", "accept-encoding"}
)
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"


def build_upstream_headers(inbound: Mapping[str, str] | Iterable[tuple[str, str]], token: str, op: Operation) -> dict[str, str]:
    """Copy safe client headers, drop credentials and hop-by-hop ones, add the Entra token."""
    items = list(inbound.items()) if isinstance(inbound, Mapping) else list(inbound)
    connection_listed: set[str] = set()
    for k, v in items:
        if k.lower() == "connection":
            connection_listed |= {t.strip().lower() for t in v.split(",") if t.strip()}

    out: dict[str, str] = {}
    for k, v in items:
        lk = k.lower()
        if lk in HOP_BY_HOP or lk in DROP or lk in connection_listed:
            continue
        if lk in out:  # repeated header: join, as HTTP allows
            out[lk] = f"{out[lk]}, {v}"
        else:
            out[lk] = v
    out["authorization"] = f"Bearer {token}"
    out["content-type"] = "application/json"
    if op.family == "anthropic":
        out.setdefault("anthropic-version", DEFAULT_ANTHROPIC_VERSION)
    return out


# ---------------------------------------------------------------------------
# 5. Body
# ---------------------------------------------------------------------------


def parse_body(raw: bytes) -> dict[str, Any]:
    if not raw.strip():
        raise RoutingError("The request body is empty; expected a JSON object.")
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RoutingError(f"The request body is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise RoutingError("The request body must be a JSON object.")
    return data


def rewrite_body(body: dict[str, Any], model: ResolvedModel) -> bytes:
    """Replace the client's model name with the Foundry deployment name; leave everything else as sent."""
    out = dict(body)
    out["model"] = model.deployment
    return json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# ---------------------------------------------------------------------------
# 2. URL builders
# ---------------------------------------------------------------------------

_OPENAI_PATHS = {"chat_completions": "chat/completions", "responses": "responses", "embeddings": "embeddings"}


def _strip_suffix(base: str, suffixes: tuple[str, ...]) -> str:
    """Accept endpoint URLs pasted with the API path already on them (e.g. .../anthropic/v1)."""
    base = base.rstrip("/")
    for suf in suffixes:
        if base.lower().endswith(suf):
            return base[: -len(suf)].rstrip("/")
    return base


def build_upstream_url(model: ResolvedModel, op: Operation) -> str:
    """The Foundry URL for this model and operation."""
    style = model.style
    if style == "anthropic-foundry":
        base = _strip_suffix(model.base_url, ("/anthropic/v1", "/anthropic"))
        if op.name == "messages":
            return f"{base}/anthropic/v1/messages"
        if op.name == "count_tokens":
            return f"{base}/anthropic/v1/messages/count_tokens"
    elif style == "azure-openai-v1":
        base = _strip_suffix(model.base_url, ("/openai/v1", "/openai"))
        if op.name in _OPENAI_PATHS:
            return f"{base}/openai/v1/{_OPENAI_PATHS[op.name]}"
    elif style == "azure-openai-legacy":
        base = _strip_suffix(model.base_url, ("/openai",))
        query = urlencode({"api-version": model.api_version})
        if op.name in ("chat_completions", "embeddings"):
            dep = quote(model.deployment, safe="")
            return f"{base}/openai/deployments/{dep}/{_OPENAI_PATHS[op.name]}?{query}"
        if op.name == "responses":
            # The Responses API isn't per-deployment on Azure: the deployment goes in the body's "model".
            return f"{base}/openai/responses?{query}"
    raise RoutingError(f"{op.path} is not supported for model {model.name!r} (style {style}).")


# ---------------------------------------------------------------------------
# Everything together
# ---------------------------------------------------------------------------


@dataclass
class UpstreamRequest:
    method: str
    url: str
    headers: dict[str, str]
    content: bytes
    model: ResolvedModel
    stream: bool


async def prepare_upstream(
    op: Operation,
    inbound_headers: Mapping[str, str] | Iterable[tuple[str, str]],
    raw_body: bytes,
    registry: ModelRegistry,
    tokens: "TokenProvider",
) -> UpstreamRequest:
    """Validate, route and rewrite one client request. Raises RoutingError / AuthError."""
    body = parse_body(raw_body)
    model = resolve_model(registry, body.get("model"), op)
    url = build_upstream_url(model, op)
    token = await tokens.get_token(model.scope)  # after validation: no sign-in for bad requests
    return UpstreamRequest(
        method="POST",
        url=url,
        headers=build_upstream_headers(inbound_headers, token, op),
        content=rewrite_body(body, model),
        model=model,
        stream=body.get("stream") is True,
    )

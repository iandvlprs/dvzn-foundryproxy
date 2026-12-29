"""The HTTP server: Anthropic- and OpenAI-style endpoints in front of Foundry.

Each POST goes through
:func:`routing.prepare_upstream` (model lookup, URL, headers, Entra token) and is
forwarded with the shared upstream client. Streaming responses are relayed
chunk by chunk as they arrive.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import signal
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import __version__
from .auth import AuthError, AuthPending, TokenProvider, build_token_provider
from .clientauth import ClientKeys, key_id, presented_key
from .config import DEFAULT_SCOPE, ModelStore, Settings
from .errors import ProxyHTTPError, error_body
from .logging import BODY_LOG_LIMIT, RequestLog, StreamUsage, install_redaction, log_body, redactor, register_settings_secrets, \
    usage_from_body
from .proxy import ProxyConfig, explain_proxy_error
from .routing import HOP_BY_HOP, OPERATIONS, Operation, prepare_upstream
from .hostenv import in_container
from .tls import TLSSetup, create_upstream_client, inject_truststore, log_network_summary

log = logging.getLogger("foundryproxy.app")

READYZ_TIMEOUT = 10.0
# Response headers we never copy back: hop-by-hop ones, and the ones that describe
# the upstream wire encoding (httpx has already decoded the body for us).
RESPONSE_DROP = HOP_BY_HOP | {"content-length", "content-encoding", "server", "date"}


@dataclass
class Services:
    settings: Settings
    store: ModelStore
    tokens: TokenProvider
    client: httpx.AsyncClient
    keys: ClientKeys


def caller_family(request: Request) -> str:
    """Anthropic clients send anthropic-version / x-api-key; everything else is treated as OpenAI."""
    h = request.headers
    if "anthropic-version" in h or "x-api-key" in h or request.url.path.startswith("/v1/messages"):
        return "anthropic"
    return "openai"


def error_response(family: str, status: int, message: str, error_type: str = "api_error",
                   openai_type: str | None = None) -> JSONResponse:
    return JSONResponse(error_body(family, message, error_type, openai_type=openai_type), status_code=status)


# Routes anyone on the machine may call without a key.
OPEN_PATHS = frozenset({"/healthz"})
_ROUTE_FAMILY = {op.path: op.family for op in OPERATIONS.values()}


def is_loopback(host: str) -> bool:
    host = host.strip().strip("[]")
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False




def warn_if_exposed(settings: Settings) -> list[str]:
    """Warn when the proxy can be reached from other machines. Returns the warnings."""
    warnings = []
    if not is_loopback(settings.bind_address):
        warnings.append(f"BIND_ADDRESS={settings.bind_address} is not a loopback address: other machines on the "
                        "network can reach this proxy and use your Foundry access with a stolen key. "
                        "Use 127.0.0.1 unless you really mean it.")
    host = settings.server_host
    if not in_container() and host != settings.bind_address and not is_loopback(host):
        warnings.append(f"LISTEN_HOST={host} is not a loopback address and this isn't running in "
                        "Docker: other machines can reach this proxy. Use 127.0.0.1 unless you really mean it.")
    for w in warnings:
        log.warning("%s", w)
    return warnings


def _client_model(raw: bytes) -> str | None:
    try:
        model = json.loads(raw).get("model")
    except (ValueError, AttributeError, UnicodeDecodeError):
        return None
    return model if isinstance(model, str) else None


def route_family(request: Request) -> str:
    """The API family whose format a request expects: fixed for the POST routes, else guessed from headers."""
    return _ROUTE_FAMILY.get(request.url.path) or caller_family(request)


def _copy_response_headers(upstream: httpx.Response) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in upstream.headers.multi_items():
        lk = k.lower()
        if lk in RESPONSE_DROP:
            continue
        out[lk] = f"{out[lk]}, {v}" if lk in out else v
    return out


def _is_event_stream(resp: httpx.Response) -> bool:
    return resp.headers.get("content-type", "").lower().startswith("text/event-stream")


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------


def create_app(
    settings: Settings | None = None,
    *,
    store: ModelStore | None = None,
    tokens: TokenProvider | None = None,
    client: httpx.AsyncClient | None = None,
    keys: ClientKeys | None = None,
    watch_models: bool = True,
) -> FastAPI:
    """Build the app. Anything not passed in is created from ``settings`` at startup."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        s = settings or Settings()
        install_redaction()
        register_settings_secrets(s)
        warn_if_exposed(s)
        owned_client = client is None
        st = store
        if st is None:
            st = ModelStore(s.models_file, default_endpoint=s.foundry_default_endpoint)
            st.load_initial()
        tp = tokens
        cl = client
        if cl is None:
            proxy = ProxyConfig.from_settings(s)
            proxy.apply_to_environ()
            tls = TLSSetup.from_settings(s)
            inject_truststore(tls.extra_ca_pem)
            log_network_summary(tls, proxy)
            cl = create_upstream_client(s, tls=tls, proxy=proxy)
        if tp is None:
            tp = build_token_provider(s)
        ck = keys if keys is not None else ClientKeys.from_settings(s)
        ck.on_change = lambda new: redactor.add_secrets(new)
        redactor.add_secrets(ck.plain_keys())
        app.state.services = Services(s, st, tp, cl, ck)

        watchers: list[asyncio.Task] = []
        if watch_models:
            watchers = [asyncio.create_task(st.watch()), asyncio.create_task(ck.watch())]

            def on_sighup() -> None:
                st.reload("SIGHUP")
                ck.reload("SIGHUP")

            with suppress(NotImplementedError, RuntimeError, ValueError):
                asyncio.get_running_loop().add_signal_handler(signal.SIGHUP, on_sighup)
        log.info("FoundryProxy %s ready: %d model(s), %d client key(s)", __version__, len(st.registry.models),
                 len(ck))
        try:
            yield
        finally:
            for w in watchers:
                w.cancel()
                with suppress(asyncio.CancelledError):
                    await w
            if owned_client:
                await cl.aclose()
            await tp.aclose()

    app = FastAPI(title="FoundryProxy", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)

    def services(request: Request) -> Services:
        return request.app.state.services

    # -- client API keys -----------------------------------------------------------

    @app.middleware("http")
    async def require_client_key(request: Request, call_next):
        if request.url.path in OPEN_PATHS:
            return await call_next(request)
        fam = route_family(request)
        rlog = RequestLog(request.method, request.url.path, fam)
        request.state.rlog = rlog
        key = presented_key(request.headers, fam)
        if key is None:
            log.warning("rejected %s %s: no API key", request.method, request.url.path)
            rlog.emit(401, error="no API key")
            return _unauthorized(fam, "No API key given. Send your proxy key in the "
                                      + ("x-api-key header." if fam == "anthropic" else "Authorization: Bearer header."))
        if not services(request).keys.is_valid(key):
            log.warning("rejected %s %s: unknown API key %s", request.method, request.url.path, key_id(key))
            rlog.emit(401, key=key_id(key), error="invalid API key")
            return _unauthorized(fam, "Invalid API key. Use one of the keys in PROXY_API_KEYS (or "
                                      "PROXY_API_KEYS_FILE) on the proxy.")
        request.state.client_key_id = key_id(key)
        rlog.set(key=request.state.client_key_id)
        try:
            response = await call_next(request)
        except Exception:
            rlog.emit(500, error="unexpected error")
            raise
        if not getattr(request.state, "rlog_deferred", False):
            rlog.emit(response.status_code)  # streams write their own line when they end
        return response

    def _unauthorized(fam: str, message: str) -> JSONResponse:
        return error_response(fam, 401, message, "authentication_error", openai_type="invalid_request_error")

    # -- errors ----------------------------------------------------------------

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        fam = caller_family(request)
        if exc.status_code == 404:
            msg = f"Unknown endpoint {request.method} {request.url.path}. This proxy serves " \
                  "/v1/messages, /v1/messages/count_tokens, /v1/chat/completions, /v1/responses, " \
                  "/v1/embeddings and /v1/models."
            return error_response(fam, 404, msg, "not_found_error")
        if exc.status_code == 405:
            return error_response(fam, 405, f"Method {request.method} is not allowed on {request.url.path}.",
                                  "invalid_request_error")
        return error_response(fam, exc.status_code, str(exc.detail))

    # -- health ------------------------------------------------------------------

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        svc = services(request)
        scope = svc.store.registry.models[0].scope if svc.store.registry.models else DEFAULT_SCOPE
        body: dict[str, Any] = {"models": len(svc.store.registry.models)}
        try:
            await asyncio.wait_for(svc.tokens.get_token(scope), timeout=READYZ_TIMEOUT)
        except AuthPending as exc:
            body |= {"status": "auth_pending", "auth": svc.tokens.status(), "hint": exc.hint}
            return JSONResponse(body, status_code=503)
        except AuthError as exc:
            body |= {"status": "auth_error", "auth": svc.tokens.status(), "hint": exc.hint}
            return JSONResponse(body, status_code=503)
        except asyncio.TimeoutError:
            body |= {"status": "auth_pending", "auth": svc.tokens.status(),
                     "hint": "Getting a token is taking longer than expected; check the logs."}
            return JSONResponse(body, status_code=503)
        body |= {"status": "ready", "auth": svc.tokens.status()}
        return JSONResponse(body)

    # -- models ------------------------------------------------------------------

    def model_entry(fam: str, name: str) -> dict[str, Any]:
        if fam == "anthropic":
            return {"type": "model", "id": name, "display_name": name, "created_at": "1970-01-01T00:00:00Z"}
        return {"id": name, "object": "model", "created": 0, "owned_by": "foundryproxy"}

    @app.get("/v1/models")
    async def list_models(request: Request) -> JSONResponse:
        fam = caller_family(request)
        names = services(request).store.registry.names(fam)
        data = [model_entry(fam, n) for n in names]
        if fam == "anthropic":
            return JSONResponse({"data": data, "has_more": False,
                                 "first_id": names[0] if names else None, "last_id": names[-1] if names else None})
        return JSONResponse({"object": "list", "data": data})

    @app.get("/v1/models/{model_id:path}")
    async def get_model(model_id: str, request: Request) -> JSONResponse:
        fam = caller_family(request)
        m = services(request).store.registry.find(model_id)
        if m is None or m.family != fam:
            return error_response(fam, 404, f"Model {model_id!r} is not configured on this proxy.", "not_found_error")
        return JSONResponse(model_entry(fam, m.name))

    # -- the forwarding endpoints ----------------------------------------------

    async def forward(request: Request, op: Operation) -> Response:
        svc = services(request)
        fam = op.family
        rlog: RequestLog = getattr(request.state, "rlog", None) or RequestLog(request.method, request.url.path, fam)
        raw = await request.body()
        rlog.set(endpoint=op.name, model=_client_model(raw))
        log_bodies = svc.settings.log_bodies
        if log_bodies:
            log_body("request", request.url.path, raw)
        try:
            up = await prepare_upstream(op, request.headers.items(), raw, svc.store.registry, svc.tokens)
        except ProxyHTTPError as exc:
            rlog.set(error=exc.message)
            return error_response(fam, exc.status_code, exc.message, exc.error_type)
        redactor.add_secret(up.headers.get("authorization", "").removeprefix("Bearer "), dynamic=True)
        rlog.set(deployment=up.model.deployment, stream=up.stream)

        started = time.monotonic()
        upstream_req = svc.client.build_request(up.method, up.url, headers=up.headers, content=up.content)
        try:
            resp = await svc.client.send(upstream_req, stream=True)
        except httpx.TimeoutException as exc:
            log.warning("upstream timeout for %s: %s", up.url, exc)
            rlog.set(error=f"upstream timeout ({type(exc).__name__})")
            return error_response(fam, 504, f"Foundry did not answer in time ({type(exc).__name__}).")
        except httpx.HTTPError as exc:
            hint = explain_proxy_error(exc)
            log.warning("upstream error for %s: %s", up.url, exc)
            rlog.set(error=f"upstream unreachable ({type(exc).__name__})")
            return error_response(fam, 502, hint or f"Could not reach Foundry at {up.url}: {exc}")

        if op.name == "count_tokens" and resp.status_code in (404, 405):
            await resp.aclose()
            return error_response(fam, 501, "Token counting isn't available on this Foundry deployment.",
                                  "not_supported_error" if fam == "anthropic" else "api_error")

        headers = _copy_response_headers(resp)
        if _is_event_stream(resp):
            headers["cache-control"] = "no-cache"
            headers["x-accel-buffering"] = "no"
            request.state.rlog_deferred = True
            return StreamingResponse(_relay(resp, up.url, started, rlog, request.url.path, log_bodies),
                                     status_code=resp.status_code, headers=headers, media_type=None)
        try:
            body = await resp.aread()
        except httpx.HTTPError as exc:
            rlog.set(error="upstream closed the connection mid-response")
            return error_response(fam, 502, f"Foundry closed the connection mid-response: {exc}")
        finally:
            await resp.aclose()
        rlog.set(usage=usage_from_body(body))
        if log_bodies:
            log_body("response", request.url.path, body)
        return Response(content=body, status_code=resp.status_code, headers=headers)

    async def _relay(resp: httpx.Response, url: str, started: float, rlog: RequestLog, path: str,
                     log_bodies: bool) -> AsyncIterator[bytes]:
        """Send each upstream chunk on as soon as it arrives. Closing (client gone) closes upstream too."""
        completed = False
        usage = StreamUsage()
        kept = bytearray()
        try:
            async for chunk in resp.aiter_bytes():
                usage.feed(chunk)
                if log_bodies and len(kept) <= BODY_LOG_LIMIT:
                    kept += chunk
                yield chunk
            completed = True
        except httpx.HTTPError as exc:
            log.warning("stream from %s broke: %s", url, exc)
            rlog.set(error="stream from upstream broke")
        finally:
            await resp.aclose()
            usage.close()
            if not completed:
                log.info("stream to client ended early after %.1fs; upstream closed", time.monotonic() - started)
                rlog.set(completed=False)
            if log_bodies:
                log_body("response", path, bytes(kept))
            rlog.emit(resp.status_code, usage=usage.usage or None)

    def make_route(op: Operation):
        async def endpoint(request: Request) -> Response:
            try:
                return await forward(request, op)
            except Exception:
                # A bug or something unforeseen: log the details, give the client a clean error.
                log.exception("unexpected error handling %s", op.path)
                rlog = getattr(request.state, "rlog", None)
                if rlog:
                    rlog.set(error="unexpected error")
                return error_response(op.family, 500, "The proxy hit an unexpected error; see its logs for details.")

        endpoint.__name__ = f"post_{op.name}"
        return endpoint

    for op in OPERATIONS.values():
        app.add_api_route(op.path, make_route(op), methods=["POST"])

    return app

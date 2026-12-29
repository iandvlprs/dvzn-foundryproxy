"""A fake Foundry (Anthropic + Azure OpenAI routes) and a helper to serve ASGI apps on real sockets."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse


class FakeFoundry:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.count_tokens_supported = True
        self.stream_events = 5
        self.stream_delay = 0.2
        self.stream_finished = threading.Event()
        self.stream_cancelled = threading.Event()
        self.app = self._build()

    def _record(self, request: Request, body: bytes) -> dict[str, Any]:
        entry = {
            "path": request.url.path,
            "query": str(request.url.query),
            "headers": {k.lower(): v for k, v in request.headers.items()},
            "body": json.loads(body) if body else None,
        }
        self.requests.append(entry)
        return entry

    def _build(self) -> FastAPI:
        app = FastAPI()
        foundry = self

        async def sse(kind: str):
            try:
                for i in range(foundry.stream_events):
                    if kind == "anthropic":
                        data = {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": f"t{i}"}}
                        yield f"event: content_block_delta\ndata: {json.dumps(data)}\n\n".encode()
                    else:
                        yield f"data: {json.dumps({'choices': [{'delta': {'content': f't{i}'}}]})}\n\n".encode()
                    await asyncio.sleep(foundry.stream_delay)
                yield (b"event: message_stop\ndata: {\"type\":\"message_stop\"}\n\n" if kind == "anthropic"
                       else b"data: [DONE]\n\n")
                foundry.stream_finished.set()
            except asyncio.CancelledError:
                foundry.stream_cancelled.set()
                raise

        async def handle(request: Request, kind: str) -> Response:
            body = await request.body()
            entry = foundry._record(request, body)
            data = entry["body"] or {}
            model = data.get("model", "")
            if model.startswith("status-"):
                code = int(model.split("-")[1])
                raw = (b'{"error":{"code":"%d","message":"upstream says %d"},  "odd_spacing" :true}' % (code, code))
                return Response(raw, status_code=code, media_type="application/json",
                                headers={"x-ms-error-code": f"E{code}"})
            if model == "slow":
                await asyncio.sleep(3)
                return JSONResponse({"late": True})
            if model == "stream-error":
                # Asked to stream, but the request is rejected before streaming starts
                return JSONResponse({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
                                    status_code=529)
            if model == "rate-limited":
                return JSONResponse({"error": {"code": "429", "message": "Rate limit is exceeded."}}, status_code=429,
                                    headers={"retry-after": "7", "x-ms-region": "swedencentral"})
            if data.get("stream"):
                return StreamingResponse(sse(kind), media_type="text/event-stream", headers={"x-request-id": "up-1"})
            return JSONResponse({"echo": True, "kind": kind, "path": request.url.path, "model": model},
                                headers={"x-request-id": "up-1", "apim-request-id": "abc"})

        @app.post("/anthropic/v1/messages")
        async def messages(request: Request) -> Response:
            return await handle(request, "anthropic")

        @app.post("/anthropic/v1/messages/count_tokens")
        async def count_tokens(request: Request) -> Response:
            body = await request.body()
            foundry._record(request, body)
            if not foundry.count_tokens_supported:
                return JSONResponse({"error": {"code": "404", "message": "Resource not found"}}, status_code=404)
            return JSONResponse({"input_tokens": 42})

        @app.post("/openai/v1/{rest:path}")
        async def openai_v1(rest: str, request: Request) -> Response:
            return await handle(request, "openai")

        @app.post("/openai/deployments/{dep}/{rest:path}")
        async def openai_legacy(dep: str, rest: str, request: Request) -> Response:
            return await handle(request, "openai")

        @app.post("/openai/responses")
        async def legacy_responses(request: Request) -> Response:
            return await handle(request, "openai")

        return app


@contextmanager
def serve(app: Any) -> Iterator[str]:
    """Run an ASGI app with uvicorn on 127.0.0.1:<free port> in a thread; yields its base URL."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, log_level="warning", lifespan="on", timeout_graceful_shutdown=1)
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline or not t.is_alive():
            raise RuntimeError("test server did not start")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        t.join(5)
        sock.close()

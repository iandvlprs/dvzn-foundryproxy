"""Error bodies in each API family's own format.

app.py builds the full error handling on top of this. Section 6 (sign-in) already
needs it so that sign-in failures reach clients as proper 503 errors.
"""

from __future__ import annotations

from typing import Any


class ProxyHTTPError(Exception):
    """An error raised by the proxy itself, to be returned to the client."""

    status_code: int = 500
    error_type: str = "api_error"  # Anthropic-style type; mapped for OpenAI below

    def __init__(self, message: str, *, status_code: int | None = None, error_type: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code
        if error_type is not None:
            self.error_type = error_type


_OPENAI_CODES = {
    "authentication_error": "invalid_api_key",
    "overloaded_error": "service_unavailable",
    "api_error": "server_error",
}


def error_body(family: str, message: str, error_type: str = "api_error", *, openai_type: str | None = None) -> dict[str, Any]:
    """``{"type":"error","error":{...}}`` for Anthropic, ``{"error":{...}}`` for OpenAI."""
    if family == "anthropic":
        return {"type": "error", "error": {"type": error_type, "message": message}}
    return {
        "error": {
            "message": message,
            "type": openai_type or error_type,
            "param": None,
            "code": _OPENAI_CODES.get(error_type, error_type),
        }
    }

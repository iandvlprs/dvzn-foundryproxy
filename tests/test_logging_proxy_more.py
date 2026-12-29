"""Corner cases of the log redactor, usage parsing, NO_PROXY rules and proxy errors."""

from __future__ import annotations

import logging

import httpx

from foundryproxy.logging import RequestLog, StreamUsage, install_redaction, redactor, usage_from_object
from foundryproxy.proxy import NoProxyMatcher, explain_proxy_error, mask_proxy_url


def test_dynamic_secrets_keep_only_the_newest_32():
    redactor.clear()
    try:
        for i in range(40):
            redactor.add_secret(f"dyn-secret-value-{i:02d}", dynamic=True)
        assert "dyn-secret-value-00" in redactor.redact("dyn-secret-value-00")
        assert "dyn-secret-value-39" not in redactor.redact("dyn-secret-value-39")
    finally:
        redactor.clear()


def test_bad_format_string_and_stack_info_are_still_redacted(caplog):
    install_redaction()
    redactor.add_secret("hunter2-secret-xyz")
    try:
        log = logging.getLogger("foundryproxy.test")
        with caplog.at_level(logging.INFO, logger="foundryproxy.test"):
            log.info("broken %d format hunter2-secret-xyz", "not-a-number")
            log.info("with stack", stack_info=True)
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "hunter2-secret-xyz" not in text and "broken" in text
        assert any(r.stack_info for r in caplog.records)
    finally:
        redactor.clear()


def test_usage_ignores_non_dicts_booleans_and_nested_details():
    assert usage_from_object("nope") == {}
    assert usage_from_object({"usage": "nope"}) == {}
    got = usage_from_object({"usage": {"input_tokens": 3, "cached": True,
                                       "prompt_tokens_details": {"cached_tokens": 2, "flag": False}}})
    assert got == {"input_tokens": 3, "prompt_tokens.cached_tokens": 2}


def test_stream_usage_odd_lines():
    s = StreamUsage()
    s.feed(b"x" * (StreamUsage.MAX_LINE + 10))  # a giant line without newline is dropped
    s.feed(b"\nevent: ping\ndata: {\"usage\": broken}\ndata: [DONE]\n")
    s.feed(b'data: {"usage": {"output_tokens": 5}}')  # no trailing newline: picked up by close()
    s.close()
    assert s.usage == {"output_tokens": 5}


def test_request_log_emits_once(caplog):
    rl = RequestLog("POST", "/v1/messages", "anthropic")
    with caplog.at_level(logging.INFO, logger="foundryproxy.request"):
        rl.emit(200)
        rl.emit(500)
    assert len([r for r in caplog.records if r.name == "foundryproxy.request"]) == 1


def test_mask_proxy_url_without_scheme():
    assert mask_proxy_url("jdoe:secret@proxy:8080") == "jdoe:****@proxy:8080"


def test_no_proxy_bad_cidr_and_port_rules(caplog):
    with caplog.at_level(logging.WARNING):
        m = NoProxyMatcher(["10.0.0.0/99", "", "[::1]:8443", "svc.corp:443"])
    assert "not a valid CIDR" in caplog.text
    assert m.matches("::1", 8443) and not m.matches("::1", 443)
    assert m.matches("a.svc.corp", 443) and not m.matches("a.svc.corp", 80)
    assert not m.matches("a.svc.corp")  # a rule with a port needs a port to compare


def test_explain_proxy_errors():
    assert "407" in explain_proxy_error(httpx.ProxyError("407 Proxy Authentication Required"))
    assert "Could not reach" in explain_proxy_error(httpx.ProxyError("Cannot connect to proxy server"))
    assert "refused the connection" in explain_proxy_error(httpx.ProxyError("503 Service Unavailable"))
    assert explain_proxy_error(ValueError("x")) is None

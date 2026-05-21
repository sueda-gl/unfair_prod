"""Tests for ``http_call`` — the Phase 2 generic HTTP tool.

Coverage:
- GET against a mock server returns the response (200 + body)
- POST with JSON body works (Content-Type set, body JSON-encoded)
- Non-allowlisted host is rejected (no real HTTP fired)
- Empty allowlist rejects everything
- Timeout configurable per-call (caller's ``timeout_s`` honored)
- Oversized response (>1MB) returns clean error
- JSON Content-Type auto-decodes to dict; text/plain returns as string
- Headers in response included in result
- Per-call ``timeout_s`` coerced from string via dispatch (``"5"`` → 5)
- Headers must be a dict
- Body must be JSON-serializable

Mocking: every test uses :class:`httpx.MockTransport` injected via
``httpx.AsyncClient(transport=...)``. We monkeypatch ``harness.tools.http_tool``
to substitute the transport so the production code path runs verbatim — only
the transport changes. No real HTTP is fired.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

import harness.tools.http_tool as http_tool_mod
from harness.config import Config
from harness.tools import dispatch, register_http_tool, registry

# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _isolated_registry():
    """Snapshot/restore the global registry between tests so they don't leak."""
    snapshot = list(registry._tools.items())
    registry.clear()
    try:
        yield
    finally:
        registry.clear()
        for name, entry in snapshot:
            registry._tools[name] = entry


def _make_config(allowed: list[str] | None = None) -> Config:
    """Build a Config with a controlled allowlist (no .env / no API key needed).

    Bypasses :meth:`Config.from_env` because we don't want to depend on a
    real ``LLM_API_KEY`` for HTTP-tool tests.
    """
    return Config(
        llm_provider="openai",
        llm_api_key="test-key",
        llm_base_url="https://api.openai.com/v1",
        llm_model="gpt-4o-mini",
        tilegame_home=__import__("pathlib").Path("/tmp/test-tilegame"),
        allowed_hosts=allowed or [],
    )


def _install_transport(monkeypatch, transport: httpx.MockTransport) -> None:
    """Patch ``http_tool.httpx.AsyncClient`` to inject *transport*.

    The handler builds its own client per call (so connection state never
    leaks across agents); we monkeypatch the constructor to splice the mock
    transport in without changing any other arg.
    """
    real_async_client = httpx.AsyncClient

    def _factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs.setdefault("transport", transport)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(http_tool_mod.httpx, "AsyncClient", _factory)


# --------------------------------------------------------------------------- #
# Registration
# --------------------------------------------------------------------------- #


def test_register_http_tool_adds_to_registry():
    config = _make_config(allowed=[r"^http://localhost(:\d+)?(/|$)"])
    register_http_tool(config)

    entry = registry.get_entry("http_call")
    assert entry is not None
    assert entry.toolset == "http"
    assert entry.is_async is True
    assert entry.emoji == "🌐"


def test_register_http_tool_rejects_none():
    with pytest.raises(ValueError):
        register_http_tool(None)  # type: ignore[arg-type]


def test_http_call_schema_appears_in_definitions():
    config = _make_config(allowed=[r"^http://localhost"])
    register_http_tool(config)

    defs = registry.get_definitions()
    schemas = [d for d in defs if d["function"]["name"] == "http_call"]
    assert len(schemas) == 1
    schema = schemas[0]["function"]
    assert "url" in schema["parameters"]["required"]
    assert set(schema["parameters"]["properties"]["method"]["enum"]) == {
        "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS",
    }


# --------------------------------------------------------------------------- #
# GET happy paths
# --------------------------------------------------------------------------- #


def test_get_returns_response_with_status_body_headers(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/state"
        return httpx.Response(
            200,
            json={"score": 42, "tiles": ["red", "blue"]},
            headers={"x-game-version": "1.0"},
        )

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://game.local/state"})
    payload = json.loads(raw)
    assert payload["status"] == 200
    assert payload["body"] == {"score": 42, "tiles": ["red", "blue"]}
    # Headers in the response are surfaced (case-preserved by httpx).
    assert payload["headers"].get("x-game-version") == "1.0"


def test_text_plain_response_returned_as_string(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="hello world", headers={"content-type": "text/plain"}
        )

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://game.local/text"})
    payload = json.loads(raw)
    assert payload["status"] == 200
    assert payload["body"] == "hello world"


def test_vendor_json_content_type_auto_decodes(monkeypatch):
    """Application/<vendor>+json also triggers JSON decoding."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b'{"ok": true}',
            headers={"content-type": "application/vnd.api+json"},
        )

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://game.local/api"})
    payload = json.loads(raw)
    assert payload["body"] == {"ok": True}


def test_204_no_content_returns_empty_body(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204)

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://game.local/ack"})
    payload = json.loads(raw)
    assert payload["status"] == 204
    assert payload["body"] == ""


# --------------------------------------------------------------------------- #
# POST + body handling
# --------------------------------------------------------------------------- #


def test_post_with_json_body_works(monkeypatch):
    seen_request: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_request["method"] = request.method
        seen_request["content_type"] = request.headers.get("content-type")
        seen_request["body"] = json.loads(request.content)
        return httpx.Response(201, json={"created": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {
        "url": "http://game.local/move",
        "method": "POST",
        "body": {"direction": "north", "steps": 3},
    })
    payload = json.loads(raw)
    assert payload["status"] == 201
    assert payload["body"] == {"created": True}

    assert seen_request["method"] == "POST"
    assert seen_request["content_type"] == "application/json"
    assert seen_request["body"] == {"direction": "north", "steps": 3}


def test_post_respects_caller_content_type(monkeypatch):
    """If the caller provides Content-Type, don't override it."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["ct"] = request.headers.get("content-type")
        return httpx.Response(200, json={})

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    dispatch("http_call", {
        "url": "http://game.local/raw",
        "method": "POST",
        "body": {"x": 1},
        "headers": {"Content-Type": "application/x-custom"},
    })
    assert seen["ct"] == "application/x-custom"


def test_body_array_is_json_encoded(monkeypatch):
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    dispatch("http_call", {
        "url": "http://game.local/batch",
        "method": "POST",
        "body": [{"a": 1}, {"b": 2}],
    })
    assert seen["body"] == [{"a": 1}, {"b": 2}]


def test_non_serializable_body_returns_error(monkeypatch):
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    # The handler is async-bridged; coerce_tool_args won't touch non-dict args.
    # Passing a complex number — definitely not JSON-serializable — through the
    # body slot triggers the encode-fail path.
    raw = dispatch("http_call", {
        "url": "http://game.local/x",
        "method": "POST",
        "body": {"k": complex(1, 2)},
    })
    payload = json.loads(raw)
    assert "error" in payload
    assert "JSON-serializable" in payload["error"]


# --------------------------------------------------------------------------- #
# Allowlist
# --------------------------------------------------------------------------- #


def test_non_allowlisted_host_is_rejected(monkeypatch):
    """Rejection happens before any HTTP request fires."""
    called = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        called["count"] += 1
        return httpx.Response(200)

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://evil.example.com/x"})
    payload = json.loads(raw)
    assert "error" in payload
    assert "allowlist" in payload["error"]
    assert called["count"] == 0  # no real request fired


def test_empty_allowlist_rejects_everything(monkeypatch):
    called = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        called["count"] += 1
        return httpx.Response(200)

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[])  # empty
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://localhost/anything"})
    payload = json.loads(raw)
    assert "error" in payload
    assert "allowlist" in payload["error"]
    assert called["count"] == 0


def test_multiple_patterns_any_match_allows(monkeypatch):
    """An allowlist with multiple patterns matches if any pattern hits."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"host": request.url.host})

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[
        r"^http://game\.local/",
        r"^https://api\.peer\.net/",
    ])
    register_http_tool(config)

    payload_a = json.loads(dispatch("http_call", {"url": "http://game.local/x"}))
    payload_b = json.loads(dispatch("http_call", {"url": "https://api.peer.net/y"}))
    assert payload_a["status"] == 200
    assert payload_b["status"] == 200


def test_compiled_allowlist_is_cached(monkeypatch):
    """Repeated calls with the same config don't recompile patterns each call."""
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    # First compile
    compiled_a = http_tool_mod._compiled_allowlist(config)
    compiled_b = http_tool_mod._compiled_allowlist(config)
    assert compiled_a is compiled_b  # exact same tuple object — cached


# --------------------------------------------------------------------------- #
# Timeouts
# --------------------------------------------------------------------------- #


def test_timeout_handled_cleanly(monkeypatch):
    """A timeout exception is converted to an error string, not a raise."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated timeout")

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://game.local/slow", "timeout_s": 0.1})
    payload = json.loads(raw)
    assert "error" in payload
    assert "timeout" in payload["error"].lower()


def test_negative_timeout_rejected(monkeypatch):
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://game.local/x", "timeout_s": -1})
    payload = json.loads(raw)
    assert "error" in payload
    assert "positive" in payload["error"]


def test_timeout_coerced_from_string_via_dispatch(monkeypatch):
    """The dispatch layer's coerce_tool_args turns ``"5"`` into 5 before us."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        # We can't observe the timeout inside the request directly, but we
        # can confirm the request actually went out (i.e. coercion didn't
        # send us to the "timeout_s must be a positive number" error).
        seen["fired"] = True
        return httpx.Response(200, json={"ok": True})

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {
        "url": "http://game.local/x",
        "timeout_s": "5",  # string, will be coerced to 5
    })
    payload = json.loads(raw)
    assert payload["status"] == 200
    assert seen.get("fired") is True


# --------------------------------------------------------------------------- #
# Oversized response
# --------------------------------------------------------------------------- #


def test_oversized_content_length_header_rejected(monkeypatch):
    """Server lies about Content-Length being > 1MB: we reject pre-stream."""

    def handler(request: httpx.Request) -> httpx.Response:
        # Tiny actual body but huge declared content-length.
        return httpx.Response(
            200,
            content=b"small",
            headers={"content-length": str(2 * 1_048_576)},
        )

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://game.local/big"})
    payload = json.loads(raw)
    assert "error" in payload
    assert "1MB" in payload["error"]


def test_oversized_streamed_body_rejected(monkeypatch):
    """Server doesn't declare Content-Length but body exceeds 1MB at stream time."""
    big_body = b"x" * (1_048_576 + 100)

    def handler(request: httpx.Request) -> httpx.Response:
        # No content-length header — force the streaming-cap path.
        return httpx.Response(200, content=big_body)

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://game.local/spam"})
    payload = json.loads(raw)
    assert "error" in payload
    assert "1MB" in payload["error"]


def test_response_just_under_cap_passes(monkeypatch):
    """Body of size 1MB-1 byte should pass through cleanly.

    Uses :meth:`registry.get_entry` to bump the max_result_size cap to inf
    for this one test — the goal is to verify the streaming body-cap allows
    1MB-1 bytes through, not to also test the dispatch-layer's JSON-output
    truncation (which legitimately fires because the JSON-encoded result is
    ``{"status": 200, "body": "<1MB-1 chars>", "headers": {...}}`` and the
    overhead pushes the encoded result over the 1MB result-cap registered
    on the tool entry).
    """
    body = b"x" * (1_048_576 - 1)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=body, headers={"content-type": "text/plain"}
        )

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)
    # Override the registered cap for this test — body cap (1MB) and result
    # cap (also 1MB) are intentionally aligned in production, but here we
    # only care about verifying the body cap. Set the result cap to inf so
    # the dispatch-layer truncator doesn't fire on the encoded envelope.
    registry.get_entry("http_call").max_result_size_chars = float("inf")

    raw = dispatch("http_call", {"url": "http://game.local/large"})
    payload = json.loads(raw)
    assert payload["status"] == 200
    assert len(payload["body"]) == 1_048_576 - 1


# --------------------------------------------------------------------------- #
# Argument validation
# --------------------------------------------------------------------------- #


def test_missing_url_returns_error(monkeypatch):
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {})
    payload = json.loads(raw)
    assert "error" in payload
    assert "url" in payload["error"].lower()


def test_headers_must_be_dict(monkeypatch):
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {
        "url": "http://game.local/x",
        "headers": ["x-foo: bar"],  # list, not dict
    })
    payload = json.loads(raw)
    assert "error" in payload
    assert "headers" in payload["error"]


def test_method_lowercased_is_uppercased(monkeypatch):
    """Common LLM mistake: lowercase method."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        return httpx.Response(200, json={})

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    dispatch("http_call", {"url": "http://game.local/x", "method": "post"})
    assert seen["method"] == "POST"


def test_default_method_is_get(monkeypatch):
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        return httpx.Response(200, json={})

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    dispatch("http_call", {"url": "http://game.local/x"})
    assert seen["method"] == "GET"


# --------------------------------------------------------------------------- #
# Error responses still flow back (4xx / 5xx aren't tool errors)
# --------------------------------------------------------------------------- #


def test_4xx_response_returned_to_caller(monkeypatch):
    """HTTP error status codes are surfaced; not treated as tool errors."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"error": "not found"},
            headers={"content-type": "application/json"},
        )

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://game.local/missing"})
    payload = json.loads(raw)
    assert payload["status"] == 404
    assert payload["body"] == {"error": "not found"}


def test_5xx_response_returned_to_caller(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503, text="server unavailable",
            headers={"content-type": "text/plain"},
        )

    _install_transport(monkeypatch, httpx.MockTransport(handler))
    config = _make_config(allowed=[r"^http://game\.local/"])
    register_http_tool(config)

    raw = dispatch("http_call", {"url": "http://game.local/svc"})
    payload = json.loads(raw)
    assert payload["status"] == 503
    assert payload["body"] == "server unavailable"

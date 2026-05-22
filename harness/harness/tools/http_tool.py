# Tier 3 (new code mirroring Hermes' approach).
# Hermes has no single generic ``http_call`` tool — its HTTP usage lives inside
# specific vendor adapters (firecrawl/tavily/exa via ``tools/web_tools.py``)
# or microsoft_graph_client / xai_http helpers. We deliberately don't vendor
# those because (a) they couple HTTP transport to a single vendor's API, and
# (b) the harness's single load-bearing tool for game actions is a *generic*
# HTTP client constrained by an allowlist — the agent should be able to call
# any endpoint the game's SKILL.md teaches it about without us baking in
# vendor-specific logic.
#
# Patterns borrowed where they apply:
#   - URL allowlist via config (mirrors the spirit of
#     hermes/tools/url_safety.py + website_policy.py; we deliberately use the
#     simpler regex-allowlist model rather than the IP-resolution-blocking
#     SSRF guard because (a) our agent only talks to game/messaging servers
#     and (b) per the role spec: "Don't add per-host rate limiting or
#     anything cute. Just the allowlist.").
#   - ``httpx.AsyncClient`` as the transport (already in deps).
#   - Response size cap (mirrors Hermes' max_result_size budget guidance —
#     we apply it pre-decode here so a giant response never lands in memory).
#   - Tool-error sanitization (the dispatch layer's ``_sanitize_tool_error``
#     handles attacker-shaped HTTP error bodies once they enter the LLM path).
"""Generic HTTP tool — ``http_call``.

The single load-bearing tool for game actions (per the role definition).
Implements ``http_call(url, method, body, headers, timeout_s)`` with:

* **URL allowlist:** Every outbound URL is matched against the regex
  patterns in :attr:`harness.config.Config.allowed_hosts`. Empty list =
  everything rejected. Patterns are compiled lazily and cached on the
  ``Config`` instance.
* **No HTTPS cert bypass.** The role explicitly forbids it.
* **1MB response cap.** Enforced via :meth:`httpx.Response.aiter_bytes`
  rather than a post-hoc truncation — a hostile / misconfigured endpoint
  never gets a chance to fill memory.
* **JSON auto-decode by Content-Type.** ``application/json`` and any
  ``application/<vendor>+json`` Content-Type → ``body`` is the decoded
  dict / list. Anything else → ``body`` is the raw text.

Schema lives in this file (per the no-schema-sanitization decision —
hand-written, single source of truth).

Registration is closure-based: :func:`register_http_tool(config)` captures
the :class:`Config` so the handler can read ``allowed_hosts`` at call time
without globals. Symmetric with :func:`register_memory_tool(provider)`.

Layer-2 amendment (2026-05-21): ``register_http_tool`` accepts optional
``agent_id`` and ``game_token_store`` parameters. When both are provided,
outbound calls whose URL origin (scheme + netloc) matches
``config.game_base_url`` automatically get an ``Authorization: Bearer
<agent_token>`` header attached via closure-on-registration, replacing
any caller-supplied Authorization. Missing token for the agent → tool
error with a clear message. URL origins that don't match the game
base URL pass through unchanged (so messaging/LLM/etc. are untouched).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from harness.config import Config
from harness.tools.registry import registry, tool_error, tool_result

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Limits + defaults
# ---------------------------------------------------------------------------
# 1MB response cap. Per role definition: "1MB body cap is strict — don't
# try to be helpful with truncation; just return error." A response larger
# than this is almost always pathological (a game endpoint replying with
# its entire state log instead of a JSON action result).
_MAX_RESPONSE_BYTES = 1_048_576  # 1 * 1024 * 1024

# Default per-call timeout. Game endpoints are local / LAN; messaging
# gateways are typically <1s. 10s is generous; callers override per-call.
_DEFAULT_TIMEOUT_S = 10.0

# JSON Content-Type detection. Covers ``application/json`` and the
# vendor-suffixed forms (``application/vnd.api+json``,
# ``application/problem+json``, etc.).
_JSON_CONTENT_TYPE_RE = re.compile(
    r"^\s*application/(?:[\w.+-]+\+)?json(?:\s*;|$)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
# Hand-written per the no-schema-sanitization decision. The dispatch layer's
# ``coerce_tool_args`` will turn ``timeout_s="5"`` into ``5.0`` automatically
# (open-weight LLMs frequently emit numeric args as strings), and
# ``body``/``headers`` as JSON-encoded strings will be parsed back.
HTTP_CALL_SCHEMA: dict[str, Any] = {
    "name": "http_call",
    "description": (
        "Make an HTTP request to one of the allowed hosts (configured per agent). "
        "Use this to call game endpoints, messaging gateways, or other approved "
        "services. Returns the response status, body (JSON-decoded if the "
        "Content-Type is application/json, otherwise raw text), and response "
        "headers. Requests to non-allowed hosts are rejected without dispatching. "
        "Responses larger than 1MB are rejected."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "Fully-qualified URL to call (must match the allowlist).",
            },
            "method": {
                "type": "string",
                "description": "HTTP method. Default GET.",
                "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
            },
            "body": {
                "type": ["object", "array", "null"],
                "description": (
                    "Request body. When provided, JSON-encoded with "
                    "Content-Type: application/json unless headers already "
                    "set a Content-Type."
                ),
            },
            "headers": {
                "type": "object",
                "description": "Additional request headers (string keys + string values).",
                "additionalProperties": {"type": "string"},
            },
            "timeout_s": {
                "type": "number",
                "description": "Per-call timeout in seconds. Default 10.",
            },
        },
        "required": ["url"],
    },
}


# ---------------------------------------------------------------------------
# Allowlist (compiled lazily)
# ---------------------------------------------------------------------------
# Cache keyed by the Config id() + the patterns tuple so a freshly-constructed
# Config (e.g. test_config_allowed_hosts_*) gets its own compiled set without
# us re-compiling on every call. The Config dataclass is frozen, so the
# patterns list never mutates after construction — we can safely cache.

_compiled_cache: dict[int, tuple[tuple[str, ...], tuple[re.Pattern[str], ...]]] = {}


def _compiled_allowlist(config: Config) -> tuple[re.Pattern[str], ...]:
    """Return the compiled regex patterns for ``config.allowed_hosts``.

    Compiles lazily — a bad regex surfaces here at the first ``http_call``
    rather than at config load. Per :mod:`harness.config`:
    "Regexes are NOT compiled here — the consumer (``http_call``) compiles
    lazily so a bad pattern surfaces at the use site rather than at
    config load."
    """
    key = id(config)
    patterns_tuple = tuple(config.allowed_hosts)
    cached = _compiled_cache.get(key)
    if cached is not None and cached[0] == patterns_tuple:
        return cached[1]
    compiled = tuple(re.compile(p) for p in patterns_tuple)
    _compiled_cache[key] = (patterns_tuple, compiled)
    return compiled


def _is_url_allowed(url: str, config: Config) -> bool:
    """Return True when ``url`` matches at least one allowlist pattern.

    Empty allowlist = everything rejected. Per role definition:
    "Empty allowlist = everything rejected."
    """
    if not config.allowed_hosts:
        return False
    for pattern in _compiled_allowlist(config):
        if pattern.search(url):
            return True
    return False


def _url_matches_game_origin(url: str, game_base_url: str) -> bool:
    """True iff the URL's scheme+netloc matches the game's base URL.

    Compares origins (scheme + lowercased netloc) per RFC 3986. Substring
    matching would be vulnerable to ``http://evil.example.com/?u=http://127.0.0.1:3000``
    style attacks.
    """
    if not game_base_url:
        return False
    try:
        a = urlsplit(url)
        b = urlsplit(game_base_url)
    except ValueError:
        return False
    return (
        a.scheme.lower() == b.scheme.lower()
        and a.netloc.lower() == b.netloc.lower()
    )


# ---------------------------------------------------------------------------
# Handler
# ---------------------------------------------------------------------------


async def _http_call_handler(
    args: dict[str, Any],
    *,
    config: Config,
    **_context: Any,
) -> str:
    """Async handler — dispatched through the registry's ``_run_async`` bridge.

    Returns a JSON string per the tool contract. Errors return as
    ``{"error": "..."}`` strings (sanitized at the dispatch layer).
    """
    url = args.get("url")
    if not url or not isinstance(url, str):
        return tool_error("http_call: 'url' is required and must be a string")

    method = (args.get("method") or "GET").upper()

    body = args.get("body")
    headers = args.get("headers") or {}
    if not isinstance(headers, dict):
        return tool_error("http_call: 'headers' must be a dict of string→string")

    timeout_s = args.get("timeout_s")
    if timeout_s is None:
        timeout_s = _DEFAULT_TIMEOUT_S
    if not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        return tool_error(
            "http_call: 'timeout_s' must be a positive number "
            f"(got {timeout_s!r})"
        )

    if not _is_url_allowed(url, config):
        return tool_error(
            f"http_call: URL {url!r} is not in the configured allowlist; "
            "set LLM_ALLOWED_HOSTS to permit it"
        )

    # JSON-encode the body unless the caller already set a Content-Type.
    # Mirrors the convention used by every HTTP client wrapper in Hermes
    # (e.g. tools/microsoft_graph_client.py:request_json).
    content: bytes | None = None
    if body is not None:
        has_content_type = any(k.lower() == "content-type" for k in headers)
        if not has_content_type:
            headers = {**headers, "Content-Type": "application/json"}
        try:
            content = json.dumps(body, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as e:
            return tool_error(f"http_call: body is not JSON-serializable: {e}")

    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            request = client.build_request(
                method, url, headers=headers, content=content
            )
            response = await client.send(request, stream=True)
            try:
                # Pre-flight check: Content-Length header lets us reject
                # oversized responses before reading the body. Servers can
                # lie (or omit the header for chunked transfers) so we also
                # enforce the cap during the stream below.
                declared_length = response.headers.get("content-length")
                if declared_length is not None:
                    try:
                        if int(declared_length) > _MAX_RESPONSE_BYTES:
                            return tool_error(
                                f"http_call: response exceeds 1MB cap "
                                f"(Content-Length: {declared_length})"
                            )
                    except ValueError:
                        # Malformed Content-Length — fall through to stream-cap.
                        pass

                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > _MAX_RESPONSE_BYTES:
                        return tool_error(
                            "http_call: response exceeds 1MB cap "
                            "(streamed bytes)"
                        )
                    chunks.append(chunk)
                raw_body = b"".join(chunks)
            finally:
                await response.aclose()
    except httpx.TimeoutException as e:
        return tool_error(f"http_call: timeout after {timeout_s}s: {e}")
    except httpx.HTTPError as e:
        return tool_error(f"http_call: HTTP error: {type(e).__name__}: {e}")

    content_type = response.headers.get("content-type", "")
    # Empty body short-circuit so a 204 No Content doesn't crash json.loads.
    if not raw_body:
        decoded_body: Any = ""
    elif _JSON_CONTENT_TYPE_RE.match(content_type):
        try:
            decoded_body = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            # Server claimed JSON but didn't deliver — fall back to text so
            # the agent can still see what came back.
            logger.warning(
                "http_call: Content-Type %r but body is not valid JSON: %s",
                content_type,
                e,
            )
            decoded_body = raw_body.decode("utf-8", errors="replace")
    else:
        decoded_body = raw_body.decode("utf-8", errors="replace")

    return tool_result(
        status=response.status_code,
        body=decoded_body,
        headers=dict(response.headers),
    )


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def register_http_tool(
    config: Config,
    agent_id: str | None = None,
    game_token_store: Any = None,
) -> None:
    """Register the ``http_call`` tool bound to *config*.

    The handler closes over *config* so it can read ``allowed_hosts`` at
    call time (the wiring layer — loop-builder — calls this once at boot).
    Symmetric with :func:`harness.tools.memory_tool.register_memory_tool`.

    Re-registering with a different config replaces the previous binding
    (logged at INFO by the registry).

    Layer-2 amendment: when ``agent_id`` and ``game_token_store`` are both
    provided, the handler injects an ``Authorization: Bearer <token>`` header
    on every outbound URL whose origin matches ``config.game_base_url``.
    See :class:`harness.loop.game_tokens.GameTokenStore`. Mirrors the
    closure-on-registration pattern in
    :func:`harness.tools.schedule_tool.register_schedule_tool`.

    The 1MB result-size cap is registered as ``max_result_size_chars``
    too so the dispatch layer's truncator kicks in if the tool ever
    returns a result larger than the body cap (e.g. a giant headers
    dict).
    """
    if config is None:
        raise ValueError("register_http_tool requires a Config")

    inject_auth = agent_id is not None and game_token_store is not None
    game_base_url = config.game_base_url if inject_auth else ""

    async def _handler(args: dict[str, Any], **context: Any) -> str:
        if not isinstance(args, dict):
            return tool_error("http_call requires a dict of arguments")

        if inject_auth:
            url = args.get("url", "")
            if isinstance(url, str) and _url_matches_game_origin(url, game_base_url):
                # Look up the agent's game token in the store.
                token = game_token_store.get_active(agent_id)
                if token is None:
                    return tool_error(
                        f"http_call: no game token configured for agent "
                        f"{agent_id!r}; mint one via `npm run action-token "
                        f"mint {agent_id}` on the game side and "
                        f"`python scripts/add_game_token.py {agent_id} "
                        f"<plaintext>` on the harness side"
                    )
                # Strip any caller-supplied Authorization (case-insensitive)
                # and inject ours. The harness's injection wins per contract §9.
                caller_headers = args.get("headers") or {}
                if isinstance(caller_headers, dict):
                    cleaned = {
                        k: v
                        for k, v in caller_headers.items()
                        if k.lower() != "authorization"
                    }
                else:
                    cleaned = {}
                cleaned["Authorization"] = f"Bearer {token.token}"
                args = {**args, "headers": cleaned}

        return await _http_call_handler(args, config=config, **context)

    registry.register(
        name="http_call",
        toolset="http",
        schema=HTTP_CALL_SCHEMA,
        handler=_handler,
        # No availability probe — the allowlist gate runs per-call. The
        # tool is "available" even on an empty allowlist; the call just
        # fails immediately. This is the right shape: the LLM should be
        # told the tool exists (so it doesn't hallucinate alternatives)
        # and the dispatch error explains why a specific URL is blocked.
        check_fn=None,
        is_async=True,
        emoji="🌐",
        # Cap result size at the same 1MB ceiling as the response body so
        # a long headers dict can't blow past the body limit.
        max_result_size_chars=_MAX_RESPONSE_BYTES,
    )


__all__ = ["HTTP_CALL_SCHEMA", "register_http_tool"]

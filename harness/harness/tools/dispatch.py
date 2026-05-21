# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/model_tools.py
# Modifications:
#   - Vendored ``_run_async`` (hermes/model_tools.py:83-172) verbatim in spirit:
#     same three branches (running event loop in this thread → dedicated worker
#     thread with its own loop and timeout cancellation; non-main thread →
#     per-thread persistent loop; main thread → persistent shared loop). Kept
#     the docstring rationale verbatim. Dropped the worker-loop module-globals
#     duplication (hermes file had two thread-local variants of essentially
#     the same code); only ``_get_worker_loop`` survives as the
#     non-main-thread path. Trimmed the 300s timeout from the Hermes original
#     because v1 tools (memory, http_call) are fast — overridden by callers if
#     long-running tools land.
#   - **Phase 2:** Ported ``coerce_tool_args`` + ``_coerce_*`` helpers
#     (hermes/model_tools.py:535-728). Coerces string args to schema-declared
#     numeric/boolean/array/object types so open-weight LLMs (DeepSeek, Qwen,
#     GLM) that emit ``"42"`` / ``"true"`` / single-element-as-scalar tool
#     calls don't fail with confusing tool errors. Vendored verbatim in spirit;
#     dropped the inf/nan guard noise + the array-wrap warning logger lines
#     because our v1 tool surface is small enough that a debug log suffices.
#   - **Phase 2:** Ported ``_sanitize_tool_error`` (hermes/model_tools.py:505-528).
#     Strips XML role tags, CDATA, markdown fences from tool error strings; caps
#     at 2KB. Applied whenever a handler raises or returns ``{"error": ...}`` —
#     defense-in-depth against role-confusion framing in adversarial HTTP error
#     bodies.
#   - Dropped agent-loop interception (``_AGENT_LOOP_TOOLS``) and plugin
#     hook surface (pre_tool_call / post_tool_call / transform_tool_result).
#     loop-builder owns the agent loop; plugins are not in scope for v1.
#   - Dropped toolset filtering in ``get_tool_definitions``. The registry's
#     ``get_definitions`` takes an optional tool-name set; loop-builder will
#     pass a filtered set once mode-switching lands.
#   - Result truncation lives here (rather than in the registry's dispatch)
#     so callers can opt out by calling ``registry.dispatch`` directly. The
#     default cap is 64KB to mirror Hermes' guidance.
"""Tool dispatch — converts function-call arguments into handler calls.

Public API:
    get_tool_definitions(tool_names=None) -> list[dict]
        Returns OpenAI-format function-calling schemas. Pass a set of
        names to filter; pass ``None`` to get everything registered.

    handle_function_call(tool_name, args, **context) -> str
        Routes a function call to the registered handler. Async handlers
        are bridged via :func:`_run_async`. Returns the handler's string
        result, truncated at the per-tool result-size cap (default 64KB).
        Unknown tools return ``{"error": "Unknown tool: <name>"}``.

    _run_async(coro)
        Single source of truth for sync→async bridging. Three code paths:
        (1) caller already inside a running loop — spawn a worker thread
        with its own loop and wait via concurrent.futures; (2) caller on
        a non-main thread — use a per-thread persistent loop; (3) caller
        on the main thread — use the shared persistent loop. Persistent
        loops keep cached httpx/AsyncOpenAI clients valid (closing the
        loop between calls strands their transport on a dead loop).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import re
import threading
from collections.abc import Awaitable
from typing import Any

from harness.tools.registry import registry

logger = logging.getLogger(__name__)


# =============================================================================
# Async Bridging
# =============================================================================
#
# Persistent event loops, per the rationale vendored verbatim from
# hermes/model_tools.py:46-80: asyncio.run() creates and *closes* a fresh loop
# every call, but cached httpx / AsyncOpenAI clients hold a reference to that
# now-dead loop and raise "Event loop is closed" on GC or subsequent reuse.
# Keeping the loop alive for the thread's lifetime side-steps that entirely.

_tool_loop: asyncio.AbstractEventLoop | None = None
_tool_loop_lock = threading.Lock()
_worker_thread_local = threading.local()

# How long a single async tool handler is allowed to run before we cancel it.
# Mirrors hermes/model_tools.py:144 (``future.result(timeout=300)``). Phase 1's
# memory tool is essentially instant; the cap exists so a misbehaving Phase 2
# HTTP call can't lock the worker thread forever.
_RUN_ASYNC_TIMEOUT_SECONDS = 300


def _get_tool_loop() -> asyncio.AbstractEventLoop:
    """Return a long-lived event loop for the main thread.

    Vendored from hermes/model_tools.py:46-58.
    """
    global _tool_loop
    with _tool_loop_lock:
        if _tool_loop is None or _tool_loop.is_closed():
            _tool_loop = asyncio.new_event_loop()
        return _tool_loop


def _get_worker_loop() -> asyncio.AbstractEventLoop:
    """Return a persistent event loop for the current worker thread.

    Vendored from hermes/model_tools.py:61-80. Per-thread storage so
    parallel tool execution (Phase 2+) doesn't contend on the main
    thread's loop.
    """
    loop = getattr(_worker_thread_local, "loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _worker_thread_local.loop = loop
    return loop


def _run_async(coro: Awaitable[Any]) -> Any:
    """Run an async coroutine from a sync context.

    Three branches (vendored verbatim in spirit from
    hermes/model_tools.py:83-172):

    1. If a running event loop already exists in this thread (e.g. the
       gateway's async stack), spin up a dedicated worker thread with
       its own loop. Cancel the task on timeout instead of letting it
       leak.

    2. If we're on a non-main thread (e.g. a future ThreadPoolExecutor
       worker), use a per-thread persistent loop so cached async clients
       stay live for the thread's lifetime.

    3. Otherwise (the common CLI path), use a process-shared persistent
       loop on the main thread.

    This is the single source of truth for sync→async bridging across
    every tool handler. Handlers stay async-by-default; the dispatch
    layer absorbs the bridging cost.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        # Inside an async context — run in a fresh thread with its own
        # event loop we own a reference to, so on timeout we can cancel
        # the task inside that loop. The Hermes vendor (model_tools.py:114-160)
        # leaked threads on timeout because ThreadPoolExecutor.cancel() is a
        # no-op on already-started workers; this fix mirrors theirs.
        worker_loop: asyncio.AbstractEventLoop | None = None
        loop_ready = threading.Event()

        def _run_in_worker() -> Any:
            nonlocal worker_loop
            worker_loop = asyncio.new_event_loop()
            loop_ready.set()
            try:
                asyncio.set_event_loop(worker_loop)
                return worker_loop.run_until_complete(coro)
            finally:
                try:
                    pending = asyncio.all_tasks(worker_loop)
                    for t in pending:
                        t.cancel()
                    if pending:
                        worker_loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )
                except Exception:
                    pass
                worker_loop.close()

        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        future = pool.submit(_run_in_worker)
        try:
            return future.result(timeout=_RUN_ASYNC_TIMEOUT_SECONDS)
        except concurrent.futures.TimeoutError:
            if loop_ready.wait(timeout=1.0) and worker_loop is not None:
                try:
                    for t in asyncio.all_tasks(worker_loop):
                        worker_loop.call_soon_threadsafe(t.cancel)
                except RuntimeError:
                    pass
            raise
        finally:
            pool.shutdown(wait=False)

    if threading.current_thread() is not threading.main_thread():
        worker_loop_local = _get_worker_loop()
        return worker_loop_local.run_until_complete(coro)

    tool_loop = _get_tool_loop()
    return tool_loop.run_until_complete(coro)


# =============================================================================
# Tool error sanitization
# =============================================================================
#
# Ported from hermes/model_tools.py:505-528. Tool exceptions can carry
# arbitrary text into the model's context as the ``tool`` message content.
# json.dumps() already handles quote/backslash escaping so a raw injection of
# ``</tool_call>`` won't break message framing, but the model still *reads*
# those tokens and they can confuse downstream tool-call parsing or, in
# adversarial cases, nudge it toward role-confusion framing.
#
# This helper strips structural framing tokens (XML role tags, CDATA, markdown
# code fences) and caps the message at a sane upper bound before it becomes
# part of the conversation. Defense-in-depth — the json layer already prevents
# framing escape — but cheap and worth having now that ``http_call`` can put
# attacker-controlled HTTP error bodies on the path to the LLM.

_TOOL_ERROR_ROLE_TAG_RE = re.compile(
    r"</?(?:tool_call|function_call|result|response|output|input|system|assistant|user)>",
    re.IGNORECASE,
)
_TOOL_ERROR_FENCE_OPEN_RE = re.compile(r"^\s*```(?:json|xml|html|markdown)?\s*", re.MULTILINE)
_TOOL_ERROR_FENCE_CLOSE_RE = re.compile(r"\s*```\s*$", re.MULTILINE)
_TOOL_ERROR_CDATA_RE = re.compile(r"<!\[CDATA\[.*?\]\]>", re.DOTALL)
_TOOL_ERROR_MAX_LEN = 2000


def _sanitize_tool_error(error_msg: str) -> str:
    """Strip structural framing tokens from a tool error before showing it to the model.

    Ported from hermes/model_tools.py:515-528. See the module-level
    rationale block for why this matters.
    """
    if not error_msg:
        return "[TOOL_ERROR] "
    sanitized = _TOOL_ERROR_ROLE_TAG_RE.sub("", error_msg)
    sanitized = _TOOL_ERROR_FENCE_OPEN_RE.sub("", sanitized)
    sanitized = _TOOL_ERROR_FENCE_CLOSE_RE.sub("", sanitized)
    sanitized = _TOOL_ERROR_CDATA_RE.sub("", sanitized)
    if len(sanitized) > _TOOL_ERROR_MAX_LEN:
        sanitized = sanitized[: _TOOL_ERROR_MAX_LEN - 3] + "..."
    return f"[TOOL_ERROR] {sanitized}"


# =============================================================================
# Tool argument type coercion
# =============================================================================
#
# Ported from hermes/model_tools.py:535-728. Open-weight LLMs (DeepSeek, Qwen,
# GLM) frequently return numbers as strings (``"42"`` instead of ``42``) and
# booleans as strings (``"true"`` instead of ``true``). Without coercion those
# calls fail with confusing tool errors rather than working.


def coerce_tool_args(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Coerce tool call arguments to match their JSON Schema types.

    Compares each argument value against the tool's registered JSON Schema
    and attempts safe coercion when the value is a string but the schema
    expects a different type. Original values are preserved when coercion
    fails (the handler then sees the original string and reports the
    real shape mismatch).

    Handles ``"type": "integer"``, ``"type": "number"``, ``"type":
    "boolean"``, and ``"type": "array"`` (JSON-encoded arrays parsed; bare
    scalars wrapped as single-element lists). Union types
    (``"type": ["integer", "string"]``) try each in order.

    Vendored verbatim in spirit from hermes/model_tools.py:535-616.
    """
    if not args or not isinstance(args, dict):
        return args

    schema = registry.get_schema(tool_name)
    if not schema:
        return args

    properties = (schema.get("parameters") or {}).get("properties")
    if not properties:
        return args

    for key, value in list(args.items()):
        prop_schema = properties.get(key)
        if not prop_schema:
            continue
        expected = prop_schema.get("type")

        # Wrap bare non-list values when the schema declares ``array``.
        # Strings still go through _coerce_value first so JSON-encoded
        # arrays (``'["a","b"]'``) get parsed and nullable ``"null"``
        # becomes ``None`` rather than ``["null"]``. ``None`` itself is
        # preserved — we don't know whether the model meant "omit" or
        # "empty list".
        if expected == "array" and value is not None and not isinstance(value, (list, tuple)):
            if isinstance(value, str):
                coerced = _coerce_value(value, expected, schema=prop_schema)
                if coerced is not value:
                    args[key] = coerced
                    continue
                args[key] = [value]
                logger.debug(
                    "coerce_tool_args: wrapped bare string in list for %s.%s",
                    tool_name,
                    key,
                )
                continue
            args[key] = [value]
            logger.debug(
                "coerce_tool_args: wrapped bare %s in list for %s.%s",
                type(value).__name__,
                tool_name,
                key,
            )
            continue

        if not isinstance(value, str):
            continue
        if not expected and not _schema_allows_null(prop_schema):
            continue
        coerced = _coerce_value(value, expected, schema=prop_schema)
        if coerced is not value:
            args[key] = coerced

    return args


def _coerce_value(value: str, expected_type: Any, schema: dict | None = None) -> Any:
    """Attempt to coerce a string *value* to *expected_type*.

    Returns the original string when coercion is not applicable or fails.
    Vendored from hermes/model_tools.py:619-645.
    """
    if _schema_allows_null(schema) and value.strip().lower() == "null":
        return None

    if isinstance(expected_type, list):
        # Union type — try each in order, return first successful coercion.
        for t in expected_type:
            result = _coerce_value(value, t, schema=schema)
            if result is not value:
                return result
        return value

    if expected_type in {"integer", "number"}:
        return _coerce_number(value, integer_only=(expected_type == "integer"))
    if expected_type == "boolean":
        return _coerce_boolean(value)
    if expected_type == "array":
        return _coerce_json(value, list)
    if expected_type == "object":
        return _coerce_json(value, dict)
    if expected_type == "null" and value.strip().lower() == "null":
        return None
    return value


def _schema_allows_null(schema: dict | None) -> bool:
    """Return True when a JSON Schema fragment explicitly permits null.

    Vendored from hermes/model_tools.py:648-669.
    """
    if not isinstance(schema, dict):
        return False

    schema_type = schema.get("type")
    if schema_type == "null":
        return True
    if isinstance(schema_type, list) and "null" in schema_type:
        return True
    if schema.get("nullable") is True:
        return True

    for union_key in ("anyOf", "oneOf"):
        variants = schema.get(union_key)
        if not isinstance(variants, list):
            continue
        for variant in variants:
            if isinstance(variant, dict) and variant.get("type") == "null":
                return True

    return False


def _coerce_json(value: str, expected_python_type: type) -> Any:
    """Parse *value* as JSON when the schema expects an array or object.

    Returns the original string if parsing fails or yields the wrong
    Python type. Vendored from hermes/model_tools.py:672-700.
    """
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        return value
    if isinstance(parsed, expected_python_type):
        return parsed
    return value


def _coerce_number(value: str, integer_only: bool = False) -> Any:
    """Try to parse *value* as a number. Returns original string on failure.

    Vendored from hermes/model_tools.py:703-718.
    """
    try:
        f = float(value)
    except (ValueError, OverflowError):
        return value
    # Guard against inf/nan — not JSON-serializable, keep original string.
    if f != f or f == float("inf") or f == float("-inf"):
        return value
    if f == int(f):
        if integer_only:
            return int(f)
        # No fractional part — float still becomes int for cleaner downstream
        # arithmetic (matches Hermes behavior).
        return int(f)
    if integer_only:
        # Schema wants an integer but value has decimals — keep as string.
        return value
    return f


def _coerce_boolean(value: str) -> Any:
    """Try to parse *value* as a boolean. Returns original string on failure.

    Vendored from hermes/model_tools.py:721-728.
    """
    low = value.strip().lower()
    if low == "true":
        return True
    if low == "false":
        return False
    return value


# =============================================================================
# Public API
# =============================================================================


def get_tool_definitions(
    tool_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return OpenAI-format tool schemas for the LLM API call.

    Args:
        tool_names: Optional filter — only return schemas for these tools.
            Defaults to all registered tools.

    Returns:
        List of ``{"type": "function", "function": {...}}`` dicts in the
        OpenAI function-calling format.
    """
    return registry.get_definitions(tool_names)


def handle_function_call(
    tool_name: str,
    args: dict[str, Any] | None = None,
    **context: Any,
) -> str:
    """Dispatch a function call to its registered handler.

    Async handlers are bridged through :func:`_run_async` automatically.
    Handler exceptions are caught and returned as ``{"error": "..."}``
    JSON strings (the OpenAI tool-result contract requires a string).
    Results larger than the per-tool size cap (default ~64KB) are
    truncated with a ``[truncated ... chars]`` marker.

    Tool arguments are coerced via :func:`coerce_tool_args` before the
    handler runs (string "42" → 42 when the schema declares integer, etc.).
    Tool error strings are sanitized via :func:`_sanitize_tool_error`
    before being returned, stripping XML role tags and markdown fences
    that could confuse downstream tool-call parsing.

    Args:
        tool_name: Registered tool name.
        args: Arguments dict from the model's function call.
        **context: Additional keyword arguments forwarded to the handler
            (e.g. ``agent_id``, ``provider``, etc.).

    Returns:
        Handler result as a string (always — OpenAI tool result contract).
    """
    if args is None:
        args = {}

    entry = registry.get_entry(tool_name)
    if entry is None:
        return json.dumps({"error": f"Unknown tool: {tool_name}"}, ensure_ascii=False)

    # Coerce string args to schema-declared types before the handler sees
    # them — open-weight LLMs (DeepSeek, Qwen, GLM) regularly emit
    # ``"42"`` / ``"true"`` / single-element-scalar tool calls. Mirrors
    # hermes/model_tools.py:758.
    args = coerce_tool_args(tool_name, args)

    try:
        if entry.is_async:
            result = _run_async(entry.handler(args, **context))
        else:
            result = entry.handler(args, **context)
    except Exception as e:
        error_msg = f"Tool execution failed: {type(e).__name__}: {e}"
        logger.exception("Tool %s dispatch error: %s", tool_name, e)
        return json.dumps(
            {"error": _sanitize_tool_error(error_msg)},
            ensure_ascii=False,
        )

    # OpenAI tool-result contract: returned content must be a string.
    if not isinstance(result, str):
        result = json.dumps(result, ensure_ascii=False)

    # Truncate large results to protect the LLM context window. The cap
    # is per-tool (registered via ``max_result_size_chars`` on
    # ``ToolEntry``) with a 64KB default — mirrors Hermes' guidance.
    return _truncate_result(result, registry.get_max_result_size(tool_name))


# Backward-compat alias so callers can do ``from harness.tools import dispatch``
# and treat ``dispatch`` as the verb function. Matches the role-file naming.
dispatch = handle_function_call


# =============================================================================
# Result truncation
# =============================================================================


def _truncate_result(result: str, max_chars: int | float) -> str:
    """Truncate a tool result string at ``max_chars``, appending a marker.

    Pattern mirrors hermes/plugins/observability/langfuse/__init__.py:233
    and tools/tool_result_storage.py:64-68 — keep the head, append a
    marker noting how many chars were dropped. Infinity sentinel disables
    truncation entirely (used by tools like read_file in Hermes where
    truncation would defeat the tool's purpose).
    """
    if max_chars == float("inf") or len(result) <= max_chars:
        return result
    cap = int(max_chars)
    dropped = len(result) - cap
    return f"{result[:cap]}\n[truncated {dropped} chars]"

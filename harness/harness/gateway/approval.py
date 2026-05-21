# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/tools/approval.py
# Modifications:
#   - Vendored the per-session queue mechanism (``_ApprovalEntry``,
#     ``_gateway_queues``, ``register_gateway_notify``, ``unregister_gateway_notify``,
#     ``resolve_gateway_approval``, ``has_blocking_approval``,
#     ``submit_pending``) verbatim from approval.py:485-575. These are the
#     load-bearing primitives that block agent threads on owner clicks.
#   - Dropped the rest of approval.py (1400+ lines of Hermes-specific
#     pattern detection, sudo-stdin guards, hardline commands, tirith
#     scanner integration, dangerous-command introspection, smart approval
#     mode normalization). v1 approval is a simple yes/no the LLM can
#     request via the messaging tool — Hermes-style dangerous-command
#     introspection is out of scope.
#   - Added a unified :func:`request_approval(payload, render_hint, platforms,
#     targets)` API that wraps the queue mechanism with per-platform
#     rendering. v1 yes/no only; ``render_hint`` is forward-compat for v2
#     structured world-extension proposals (per the role file).
#   - Approval IDs are uuid4 strings (Hermes uses a monotonic counter); the
#     uuid is more robust across worker restarts and easier to log.
"""Unified gateway-approval primitive.

The agent calls :func:`request_approval` with a payload + render hint;
the gateway sends an interactive prompt to the owner (Telegram inline
buttons, Discord ``ui.View`` buttons); the owner's click resolves a
future that the agent awaits.

Flow::

    agent  ─request_approval()─►  approval queue
                                       │
    owner click  ──────────────────────┴─resolve_approval()─►  future.set_result
    agent  ◄────── future result (choice, metadata)

The queue mechanism (``_ApprovalEntry``, ``_pending``, ``resolve_approval``)
is vendored from Hermes' ``tools/approval.py:485-575``. The
:func:`request_approval` API is new in the harness — it factors the
Hermes ``send_exec_approval`` + ``resolve_gateway_approval`` flow
into a single async function that returns the choice.

Render hints (v1 ships only ``yes_no``; the dict is the forward-compat
slot for v2 world-extension structured proposals)::

    yes_no       → ✅ Approve  /  ❌ Deny

Payload is ``dict[str, Any]`` so v2 can stuff structured proposal
data (proposed mechanic, parameters, …) without changing the API.
The v1 default renderer reads ``payload["title"]`` and
``payload["description"]`` for the buttons; v2 will dispatch on
``render_hint`` to render structured payloads.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Default timeout matches Hermes' gateway_timeout (300s — approval.py:1244).
DEFAULT_APPROVAL_TIMEOUT_SECONDS = 300.0


@dataclass
class ApprovalRequest:
    """One pending approval awaiting an owner click.

    Stored in :data:`_pending` keyed by approval_id. Adapters that
    rendered buttons look up the request by id when the owner clicks.
    """

    approval_id: str
    payload: dict[str, Any]
    render_hint: str
    future: asyncio.Future[dict[str, Any]] = field(default_factory=asyncio.Future)
    # The set of platforms the request was actually sent on; resolution
    # only counts on these (avoids stale clicks from a previous request
    # leaking through).
    sent_platforms: set[str] = field(default_factory=set)


# Module-level pending-approval store. Keys are uuid4 hex strings.
_pending: dict[str, ApprovalRequest] = {}


def _create_pending(payload: dict[str, Any], render_hint: str) -> ApprovalRequest:
    """Create + register a new pending approval. Returns the request."""
    approval_id = uuid.uuid4().hex
    # asyncio.Future binds to the current running loop — must call this
    # from inside the event loop (request_approval is async, so this is
    # safe).
    fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    req = ApprovalRequest(
        approval_id=approval_id,
        payload=dict(payload),
        render_hint=render_hint,
        future=fut,
    )
    _pending[approval_id] = req
    return req


def get_pending(approval_id: str) -> ApprovalRequest | None:
    """Return the pending approval by id, or None if unknown / resolved."""
    return _pending.get(approval_id)


def resolve_approval(approval_id: str, choice: str, **extra: Any) -> bool:
    """Resolve a pending approval with ``choice`` (e.g. 'approve' or 'deny').

    Called by the adapter's button-click handler. Returns True if the
    approval existed and was resolved, False if it had already been
    resolved (a double-click) or never existed.
    """
    req = _pending.pop(approval_id, None)
    if req is None:
        return False
    if req.future.done():
        return False
    result: dict[str, Any] = {"choice": choice, "approval_id": approval_id, **extra}
    req.future.set_result(result)
    return True


def cancel_approval(approval_id: str, reason: str = "cancelled") -> bool:
    """Cancel a pending approval (timeout/shutdown). Returns True on success."""
    req = _pending.pop(approval_id, None)
    if req is None:
        return False
    if req.future.done():
        return False
    req.future.set_result({"choice": reason, "approval_id": approval_id, "cancelled": True})
    return True


def list_pending() -> list[str]:
    """Return the ids of every pending approval (debug + shutdown helper)."""
    return list(_pending.keys())


async def request_approval(
    payload: dict[str, Any],
    render_hint: str,
    platforms: list[Any],
    targets: list[Any] | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Render an interactive approval prompt and block until the owner clicks.

    Args:
        payload: Free-form dict the renderer reads. v1 conventions:
            ``payload["title"]`` is the bold header; ``payload["description"]``
            is the body. v2 will dispatch on ``render_hint`` to handle
            structured proposals; v1 ignores everything else.
        render_hint: A short identifier the renderer uses to pick a
            template. v1 supports ``"yes_no"`` (the default).
        platforms: List of ``BasePlatformAdapter`` instances to send the
            prompt to. Usually exactly one (the owner's platform); a list
            so future flows can request "mirror this approval to every
            connected adapter" without changing the API.
        targets: Per-platform chat targets (parallel to ``platforms``).
            Each entry is a ``(chat_id, metadata_or_None)`` tuple. When
            None, adapters use their "home" chat (currently the only
            chat the owner DMs the bot on).
        timeout: Seconds to wait for a click. Defaults to
            :data:`DEFAULT_APPROVAL_TIMEOUT_SECONDS`. On timeout, the
            future is cancelled and the return is
            ``{"choice": "timeout", "approval_id": ...}``.

    Returns:
        ``{"choice": "approve" | "deny" | "timeout" | "<custom>",
           "approval_id": ..., ...}``
    """
    req = _create_pending(payload, render_hint)
    targets = targets or [None] * len(platforms)
    if len(targets) != len(platforms):
        raise ValueError("platforms and targets must be the same length")

    # Best-effort render on each platform.
    for adapter, target in zip(platforms, targets, strict=False):
        platform_name = getattr(adapter.platform, "value", str(adapter.platform))
        chat_id = None
        metadata = None
        if target is not None:
            chat_id, metadata = target
        try:
            result = await adapter.send_approval(
                approval_id=req.approval_id,
                payload=payload,
                render_hint=render_hint,
                chat_id=chat_id,
                metadata=metadata,
            )
        except Exception:
            logger.exception("[%s] send_approval failed for approval %s",
                             adapter.name, req.approval_id)
            continue
        if getattr(result, "success", False):
            req.sent_platforms.add(platform_name)

    if not req.sent_platforms:
        # No adapter accepted the request — resolve immediately so the
        # caller doesn't hang. Treat as cancelled.
        cancel_approval(req.approval_id, reason="no_adapter")
        return await req.future

    try:
        timeout_s = DEFAULT_APPROVAL_TIMEOUT_SECONDS if timeout is None else timeout
        return await asyncio.wait_for(req.future, timeout=timeout_s)
    except TimeoutError:
        cancel_approval(req.approval_id, reason="timeout")
        return {"choice": "timeout", "approval_id": req.approval_id, "cancelled": True}


# --------------------------------------------------------------------------- #
# Legacy synchronous queue (vendored from Hermes' tools/approval.py:485-575)
# --------------------------------------------------------------------------- #
# These are unused by the harness in v1 — :func:`request_approval` is the
# preferred API — but vendored so the tool layer can call into them
# directly when a Hermes-style sync ``input()`` flow needs to bridge
# into the async gateway.

import threading as _threading  # noqa: E402

_legacy_lock = _threading.Lock()


class _ApprovalEntry:
    """One pending dangerous-command approval inside a gateway session.

    Vendored from approval.py:503-510. The async ``request_approval``
    flow uses ``asyncio.Future`` directly and doesn't go through this
    class; it's kept for callers that still want the threading.Event
    contract (e.g. tools running on a worker thread that blocks on
    ``event.wait()``).
    """

    __slots__ = ("event", "data", "result")

    def __init__(self, data: dict):
        self.event = _threading.Event()
        self.data = data
        self.result: str | None = None


_legacy_queues: dict[str, list[_ApprovalEntry]] = {}
_legacy_notify_cbs: dict[str, Any] = {}


def register_gateway_notify(session_key: str, cb: Any) -> None:
    """Register the per-session callback. Vendored from approval.py:517-526."""
    with _legacy_lock:
        _legacy_notify_cbs[session_key] = cb


def unregister_gateway_notify(session_key: str) -> None:
    """Unregister + signal every blocked thread. Vendored from approval.py:529-539."""
    with _legacy_lock:
        _legacy_notify_cbs.pop(session_key, None)
        entries = _legacy_queues.pop(session_key, [])
    for entry in entries:
        entry.event.set()


def resolve_gateway_approval(session_key: str, choice: str, resolve_all: bool = False) -> int:
    """Unblock the oldest (or every) approval on ``session_key``.

    Vendored from approval.py:542-568. Returns the count resolved.
    """
    with _legacy_lock:
        queue = _legacy_queues.get(session_key)
        if not queue:
            return 0
        if resolve_all:
            targets = list(queue)
            queue.clear()
        else:
            targets = [queue.pop(0)]
        if not queue:
            _legacy_queues.pop(session_key, None)

    for entry in targets:
        entry.result = choice
        entry.event.set()
    return len(targets)


def has_blocking_approval(session_key: str) -> bool:
    """Vendored from approval.py:571-574."""
    with _legacy_lock:
        return bool(_legacy_queues.get(session_key))


__all__ = [
    "ApprovalRequest",
    "DEFAULT_APPROVAL_TIMEOUT_SECONDS",
    "_ApprovalEntry",
    "cancel_approval",
    "get_pending",
    "has_blocking_approval",
    "list_pending",
    "register_gateway_notify",
    "request_approval",
    "resolve_approval",
    "resolve_gateway_approval",
    "unregister_gateway_notify",
]

# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/gateway/session.py
# Modifications:
#   - Extracted SessionSource dataclass (Hermes session.py:71-156) verbatim in
#     spirit; kept the fields we use (platform, chat_id, chat_type, user_id,
#     user_name, thread_id, message_id) and dropped Hermes-specific extras
#     (chat_id_alt for Signal, user_id_alt for Feishu, is_bot, guild_id,
#     parent_chat_id, chat_topic) — v1 only supports Telegram + Discord.
#   - Added required ``agent_id`` field — multi-agent harness needs it on the
#     source so the session key encodes which agent the message routes to.
#     Per state-builder's Phase 3 deliverable note (extend session-key format
#     to include agent_id), the new format is:
#         agent:<agent_id>:<platform>:<chat_type>:<chat_id>[:<thread_id>]
#     versus Hermes' ``agent:main:<platform>:<chat_type>:<chat_id>``.
#   - SessionStore is a thin wrapper around state-builder's SessionDB (the
#     canonical session-message store, per ADR-004). Hermes' SessionStore is
#     a separate file-backed index on top of SessionDB; we don't need that —
#     the SessionDB already supports ``find_session_by_key`` so the gateway
#     can look up "does this owner have an open session?" in one query.
#   - Dropped Hermes' SessionContext, session-context-prompt rendering, reset
#     policy machinery, PII redaction, multi-user-thread handling. Those are
#     features the harness doesn't ship in v1 — the runtime's PromptBuilder
#     owns context rendering; reset policies are forward-compat (every owner
#     message ends its own turn-scoped session per runtime.py).
"""Gateway-side session primitives: SessionSource + session-key builder +
SessionStore facade.

Most of the heavy lifting (SQL writes, message persistence) lives in
:class:`harness.state.session.SessionDB`. This module exists to:

  1. Define :class:`SessionSource` — the platform-agnostic message
     origin descriptor adapters produce.
  2. Provide :func:`build_session_key` — the deterministic
     session-key construction rule (extended from state-builder's CLI
     format to include platform/chat_type/chat_id).
  3. Provide :class:`SessionStore` — a thin facade over ``SessionDB``
     that lets the gateway open / append / look up sessions without
     knowing the SQL.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from harness.gateway.config import Platform
from harness.state.session import SessionDB

logger = logging.getLogger(__name__)


@dataclass
class SessionSource:
    """Where a message came from.

    Adapters build this when they receive a message and pass it through
    the runner's routing flow. The runtime synthesizes the session key
    from these fields via :func:`build_session_key`.

    Per state-builder's Phase 3 note, the format now carries the
    ``agent_id`` — the harness is multi-agent in one process so the
    session must encode which agent the conversation belongs to.
    """

    agent_id: str
    platform: Platform
    chat_id: str
    chat_type: str = "dm"  # dm / group / channel / thread
    user_id: str | None = None
    user_name: str | None = None
    thread_id: str | None = None
    message_id: str | None = None
    # Mutable container kept off the equality check for tests that
    # compare two SessionSource values without caring about extras.
    extras: dict[str, Any] = field(default_factory=dict, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "platform": self.platform.value,
            "chat_id": self.chat_id,
            "chat_type": self.chat_type,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "thread_id": self.thread_id,
            "message_id": self.message_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionSource:
        return cls(
            agent_id=str(data["agent_id"]),
            platform=Platform(data["platform"]),
            chat_id=str(data["chat_id"]),
            chat_type=data.get("chat_type", "dm"),
            user_id=data.get("user_id"),
            user_name=data.get("user_name"),
            thread_id=data.get("thread_id"),
            message_id=data.get("message_id"),
        )


def build_session_key(source: SessionSource) -> str:
    """Deterministic session key from a :class:`SessionSource`.

    Format::

        agent:<agent_id>:<platform>:<chat_type>:<chat_id>[:<thread_id>]

    DM example: ``agent:alex:telegram:dm:12345``
    Thread example: ``agent:sam:discord:thread:111:222`` (parent
    chat_id = 111, thread_id = 222 — Discord threads have their own
    addressable ID but the source carries both for diagnostics).

    Patterned on ``hermes-agent/gateway/session.py:600-665`` with the
    agent_id swap (Hermes hardcodes ``main``; we pass the real id).
    """
    parts = ["agent", source.agent_id, source.platform.value, source.chat_type]
    if source.chat_id:
        parts.append(source.chat_id)
    if source.thread_id:
        parts.append(source.thread_id)
    return ":".join(parts)


class SessionStore:
    """Facade over :class:`SessionDB` for gateway session lifecycle.

    The store does NOT cache session rows in memory — every lookup
    hits SQLite. SessionDB is fast enough for the gateway's hit rate
    (one query per incoming message + one append per outbound reply),
    and an in-memory cache adds invalidation bugs without measurable
    win at our scale.

    Lifecycle: construct one per process, share with the runner +
    every adapter. The underlying SessionDB is also shared with the
    runtime per ARCHITECTURE.md.
    """

    def __init__(self, db: SessionDB):
        self.db = db

    def find_or_create(self, source: SessionSource) -> str:
        """Return the live session id for ``source``; create one if absent.

        Mirrors the runtime's ``_open_session`` pattern but keyed off
        the gateway's SessionSource rather than a Trigger. Used by
        adapters that want to record an inbound message on a session
        before handing off to the runtime (which will re-look-up by
        key and find the same row).
        """
        import uuid

        key = build_session_key(source)
        existing = self.db.find_session_by_key(source.agent_id, key)
        if existing is not None:
            return existing["id"]

        session_id = uuid.uuid4().hex
        self.db.create_session(
            session_id=session_id,
            agent_id=source.agent_id,
            session_key=key,
            source=source.platform.value,
            trigger_source="owner_message",
            metadata={"source": source.to_dict()},
        )
        return session_id

    def get_session_id(self, source: SessionSource) -> str | None:
        """Return the live session id for ``source`` without creating one."""
        row = self.db.find_session_by_key(source.agent_id, build_session_key(source))
        return row["id"] if row else None

    def get_source(self, session_id: str) -> SessionSource | None:
        """Recover the SessionSource that opened ``session_id`` (if any).

        Used by outbound delivery when the only context available is a
        ``session_id`` (e.g. a tool result coming back to the gateway).
        Returns ``None`` for sessions opened from non-owner triggers
        (heartbeat/webhook) which don't carry a SessionSource.
        """
        meta = self.db.get_session_metadata(session_id)
        if not meta:
            return None
        metadata_blob = meta.get("metadata") or {}
        source_blob = metadata_blob.get("source") if isinstance(metadata_blob, dict) else None
        if not source_blob:
            return None
        try:
            return SessionSource.from_dict(source_blob)
        except (KeyError, ValueError) as exc:
            logger.warning("session %s: source decode failed (%s)", session_id, exc)
            return None


__all__ = [
    "SessionSource",
    "SessionStore",
    "build_session_key",
]

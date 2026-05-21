# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/agent/conversation_loop.py
# Modifications:
#   - Hermes' ``run_conversation`` (file:187-3900) is a 3,900-line reactive loop
#     driven by a single user message. The harness loop is proactive — driven
#     by a :class:`Trigger` of any of four types — so we collapse the per-turn
#     machinery to ~250 lines:
#         build prompt → LLM call → parse → dispatch tools → append → repeat.
#   - The four trigger types differ only in the synthesized user-side message
#     (see :meth:`_synthesize_user_message`). The context-loading, prompt
#     assembly, and tool loop are identical regardless of trigger source.
#     Mirrors ADR-005's "same agent context regardless of trigger" rule.
#   - Drops Hermes' prefix-cache restore / streaming / fork-and-review /
#     signal-handling machinery. Streaming is a Phase 3 followup
#     (gateway-builder needs token UX); fork is a primitive in
#     :mod:`harness.loop.fork`, not a periodic curator.
#   - Compression: persists across-turn OWNER_MESSAGE sessions (no auto-end),
#     replays the prior message history for those sessions, and runs
#     :class:`harness.compression.ContextCompressor` when ``should_compress``
#     fires. In-memory per-turn: compression is recomputed from raw history
#     each turn (no schema migration, no compressed_at_message_id column).
#     See ``docs/HERMES_MAPPING.md`` § compression for the persistence
#     decision rationale.
#   - Per-turn iteration cap via :class:`IterationBudget` (default 25 — Hermes'
#     parent default is 90, ours is tighter because trigger-driven turns are
#     short).
#   - Tool-error sanitization rides on the dispatch layer
#     (``harness.tools.dispatch.handle_function_call`` already calls
#     ``_sanitize_tool_error``); we don't duplicate the regex here.
"""The agent runtime — single entry point that processes any :class:`Trigger`.

One :class:`AgentRuntime` per agent. The runtime is stateless beyond its
bound dependencies; per-trigger state lives in the session DB.

Per-trigger flow (ADR-005):
  1. Resolve / create the session from the trigger's session key.
  2. Call ``memory_manager.on_turn_start`` lifecycle hook.
  3. Build the system prompt via :class:`PromptBuilder.build`.
  4. Synthesize a user-side message tailored to the trigger type.
  5. Persist the initial system + user messages.
  6. Inner tool-call loop:
       - get tool definitions
       - call LLM (non-streaming for v1)
       - if tool calls: dispatch each, append assistant + tool result
       - if text response: append, exit
       - if budget exhausted: log + exit
  7. ``memory_manager.sync_all`` to persist memory writes.
  8. End session if the trigger is turn-scoped (owner/peer); else leave open
     (heartbeat/webhook sessions persist across turns).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any

from harness.compression import ContextCompressor
from harness.config import Config
from harness.llm.client import LLMClient
from harness.loop.budget import DEFAULT_MAX_ITERATIONS, IterationBudget
from harness.loop.triggers import Trigger, TriggerType
from harness.memory.manager import MemoryManager
from harness.memory.store import MemoryStore
from harness.prompt.builder import PromptBuilder
from harness.skills.registry import SkillRegistry
from harness.state.session import SessionDB, build_session_key
from harness.tools.dispatch import get_tool_definitions, handle_function_call

logger = logging.getLogger(__name__)

# Sessions opened for PEER_MESSAGE triggers are turn-scoped (one session per
# peer-pair, ended at end-of-turn). OWNER_MESSAGE sessions now persist across
# turns — the agent has an ongoing conversation with its owner and needs to
# remember what was said two messages ago. Heartbeat and webhook triggers also
# open a persistent session per agent that is left open across turns (matches
# the Hermes "cli session continues until explicit end" pattern).
_TURN_SCOPED_TYPES = frozenset({TriggerType.PEER_MESSAGE})

# OWNER_MESSAGE triggers replay the prior message history into the LLM
# context so the agent remembers the in-progress owner conversation. Other
# trigger types keep their fresh-context behavior (heartbeat is a poll;
# game webhook is a stateless event; peer message is one-shot).
_REPLAY_HISTORY_TYPES = frozenset({TriggerType.OWNER_MESSAGE})

# Synthesized user-side messages for non-OWNER_MESSAGE triggers. The OWNER
# path uses the literal owner text from ``payload["content"]``. Keep these
# short and deterministic so the prefix cache stays warm.
_HEARTBEAT_USER_MESSAGE = (
    "It's time to check in. Use your tools to assess the current state "
    "and decide what to do."
)


class AgentRuntime:
    """Per-agent trigger handler.

    Construct once per agent (the wiring layer — :mod:`harness.agent` —
    builds one). Every trigger for the agent flows through
    :meth:`handle_trigger`. Reuse: yes — the runtime holds no per-turn
    state, only the bound dependencies (config, LLM client, memory
    manager, prompt builder, session DB, skill registry).
    """

    def __init__(
        self,
        agent_id: str,
        config: Config,
        llm_client: LLMClient,
        memory_manager: MemoryManager,
        memory_store: MemoryStore,
        prompt_builder: PromptBuilder,
        session_db: SessionDB,
        skill_registry: SkillRegistry,
        budget_factory: type[IterationBudget] | None = None,
        compressor: ContextCompressor | None = None,
        *,
        agent_context: str = "primary",
    ):
        if not agent_id:
            raise ValueError("agent_id is required")
        self.agent_id = agent_id
        self.config = config
        self.llm_client = llm_client
        self.memory_manager = memory_manager
        self.memory_store = memory_store
        self.prompt_builder = prompt_builder
        self.session_db = session_db
        self.skill_registry = skill_registry
        # ``budget_factory`` lets a fork (or per-trigger override later)
        # inject a custom IterationBudget subclass / pre-configured cap.
        self._budget_factory = budget_factory or IterationBudget
        # Per-runtime ContextCompressor — cheap, holds threshold +
        # anti-thrash state. One per agent. Compresses in memory each
        # turn (no schema migration; raw history stays untouched).
        self.compressor = compressor or ContextCompressor(config)
        # Per the memory-builder followup "agent-context-aware writes":
        # ``primary`` is the default for top-level agents; fork sets
        # ``subagent`` on its child runtime so memory providers can gate
        # writes on context (e.g. skip writes for cron/subagent contexts).
        self.agent_context = agent_context
        # Per-session-key locks serialize concurrent triggers on the same
        # conversation so a fast double-send from the same owner doesn't
        # produce out-of-order replies, interleaved SessionDB writes, or
        # racing in-memory compression state. Different sessions still
        # run in parallel. Locks are created lazily on first hit.
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._locks_mutex = asyncio.Lock()

    async def _lock_for(self, session_key: str) -> asyncio.Lock:
        async with self._locks_mutex:
            lock = self._session_locks.get(session_key)
            if lock is None:
                lock = asyncio.Lock()
                self._session_locks[session_key] = lock
            return lock

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    async def handle_trigger(self, trigger: Trigger) -> dict[str, Any]:
        """Process one trigger end-to-end.

        Returns a small summary dict for tests and logs::

            {
                "trigger_type": "heartbeat",
                "iterations_used": 2,
                "session_id": "...",
                "final_message_id": <int or None>,
                "exit_reason": "text_response" | "budget_exhausted" | "empty_response",
            }
        """
        # 1. Resolve / open the session.
        session_id, session_key = self._open_session(trigger)

        # Serialize concurrent triggers on the same session_key. Without
        # this, two quick-fire owner messages on the same chat would run
        # in parallel, race the SessionDB, and double-bill the LLM.
        lock = await self._lock_for(session_key)
        async with lock:
            return await self._run_turn(trigger, session_id, session_key)

    async def _run_turn(
        self, trigger: Trigger, session_id: str, session_key: str
    ) -> dict[str, Any]:
        """Actual per-turn body. Always called inside the session-key lock."""
        # 2. Memory lifecycle hook — cheap; routes to providers. Pass
        #    ``agent_context`` per the memory-builder followup so
        #    providers can gate writes by context (primary vs subagent).
        try:
            self.memory_manager.on_turn_start(
                turn_number=1,
                message="",
                agent_id=self.agent_id,
                agent_context=self.agent_context,
                trigger_type=trigger.type.value,
            )
        except TypeError:
            # Older providers that don't accept the extra kwargs — fall
            # back to the minimal call shape.
            self.memory_manager.on_turn_start(turn_number=1, message="")

        # 3. Load skills + assemble system prompt. The prompt builder
        #    closes over the memory store + skill list at construction;
        #    we refresh the loaded-skills list before each turn so a
        #    webhook-driven skill refresh between turns shows up.
        try:
            loaded_skills = self.skill_registry.list_loaded(self.agent_id)
        except Exception as exc:
            logger.warning("skill_registry.list_loaded failed for %s: %s",
                           self.agent_id, exc)
            loaded_skills = []
        self.prompt_builder.loaded_skills = loaded_skills

        trigger_context = self._build_trigger_context(trigger)
        system_prompt = self.prompt_builder.build(trigger_context=trigger_context)

        # 4. Synthesize the user-side payload for this trigger type.
        user_message = self._synthesize_user_message(trigger)

        # 5. Build the messages list. For OWNER_MESSAGE we replay the
        #    prior conversation history so the agent remembers the
        #    in-progress chat with its owner. Other trigger types keep
        #    their fresh-context behavior.
        if trigger.type in _REPLAY_HISTORY_TYPES:
            prior = self._replay_prior_history(session_id)
        else:
            prior = []
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            *prior,
            {"role": "user", "content": user_message},
        ]
        # If the replayed history pushed us over the compression
        # threshold (e.g. a very long owner conversation), compress
        # before the first LLM call.
        if prior and self.compressor.should_compress():
            messages = self.compressor.compress(messages, system_prompt=system_prompt)

        # 6. Persist the new system + user messages. The replayed prior
        #    history is NOT re-persisted (it's already in the DB); only
        #    the freshly-synthesized rows are written. The compressed
        #    shape lives in memory only — next turn rebuilds from raw
        #    history.
        self.session_db.append_message(
            session_id=session_id,
            agent_id=self.agent_id,
            role="system",
            content=system_prompt,
        )
        self.session_db.append_message(
            session_id=session_id,
            agent_id=self.agent_id,
            role="user",
            content=user_message,
        )

        # 7. Optional log-the-assembled-prompt gate (resolves the
        #    context-builder followup). Default off — memory blocks may
        #    contain sensitive owner info.
        if self.config.log_prompts:
            logger.debug(
                "assembled system prompt for agent=%s session=%s (%d chars):\n%s",
                self.agent_id, session_id, len(system_prompt), system_prompt,
            )

        # 8. Inner tool-call loop. Subclasses (fork) may override
        #    ``_tool_names_filter`` to constrain which tools are exposed.
        budget = self._budget_factory(DEFAULT_MAX_ITERATIONS)
        exit_reason, final_message_id = await self._inner_loop(
            messages=messages,
            session_id=session_id,
            budget=budget,
            tool_names=self._tool_names_filter(),
            system_prompt=system_prompt,
        )

        # 9. Memory sync — best-effort flush of any pending memory writes.
        #    We pass the last user/assistant text to mirror Hermes'
        #    sync_turn contract. Pulls the most recent assistant content
        #    from the messages list (or empty string if the loop exited
        #    before any assistant message).
        assistant_content = _last_assistant_text(messages)
        try:
            self.memory_manager.sync_all(
                user_content=user_message,
                assistant_content=assistant_content,
                session_id=session_id,
            )
        except Exception as exc:
            logger.warning("memory_manager.sync_all failed: %s", exc)

        # 10. End the session if it's turn-scoped (peer-message only);
        #     leave persistent agent sessions open for heartbeat / webhook
        #     / owner-message so the next turn can replay the history.
        if trigger.type in _TURN_SCOPED_TYPES:
            self.session_db.end_session(session_id, end_reason=trigger.type.value)

        return {
            "trigger_type": trigger.type.value,
            "session_id": session_id,
            "session_key": session_key,
            "iterations_used": budget.used,
            "final_message_id": final_message_id,
            "exit_reason": exit_reason,
        }

    # ------------------------------------------------------------------ #
    # Inner loop
    # ------------------------------------------------------------------ #

    def _tool_names_filter(self) -> set[str] | None:
        """Optional toolset filter applied per trigger. Default: None (all).

        Forks override this to restrict the fork's tool surface to a
        named subset.
        """
        return None

    async def _inner_loop(
        self,
        messages: list[dict[str, Any]],
        session_id: str,
        budget: IterationBudget,
        tool_names: set[str] | None = None,
        system_prompt: str | None = None,
    ) -> tuple[str, int | None]:
        """Drive the LLM tool-call loop. Returns (exit_reason, last_msg_id).

        The reactive Hermes pattern collapsed:
          - get_tool_definitions() once at the top (Phase 2 — tools are
            static for the duration of a trigger);
          - while budget remains:
              - if compression threshold breached → compress
                (Hermes pattern: ``conversation_compression.py:251``);
              - call LLM (non-streaming);
              - update token tracker from response.usage;
              - if response has tool_calls: dispatch + append + continue;
              - else: append the text response + exit.
        """
        tool_defs = get_tool_definitions(tool_names)
        last_message_id: int | None = None

        while True:
            if not budget.consume():
                return "budget_exhausted", last_message_id

            # Compression check fires per-iteration (after the first LLM
            # response sets last_prompt_tokens). Mirrors Hermes' "every
            # turn" compression pattern at
            # ``conversation_compression.py:251`` — the compressor itself
            # decides whether the threshold has actually been breached.
            if self.compressor.should_compress():
                messages = self.compressor.compress(
                    messages, system_prompt=system_prompt,
                )

            try:
                response = self.llm_client.complete(
                    messages=messages,
                    tools=tool_defs or None,
                    model=self.config.llm_model,
                )
            except Exception as exc:
                # The LLMClient already handled retries; bubble out as a
                # graceful exit. We don't propagate — the loop being a
                # fatal exception every time a transient outage happens
                # would defeat the proactive design.
                logger.error(
                    "LLM call failed for agent=%s session=%s: %s",
                    self.agent_id, session_id, exc,
                )
                return "llm_error", last_message_id

            # Update the compressor's token tracker from response.usage.
            # OpenAI SDK exposes a Pydantic-like usage object with
            # prompt_tokens / completion_tokens attrs; mocks pass plain
            # dicts. ``update_from_response`` handles both shapes.
            self.compressor.update_from_response(getattr(response, "usage", None))

            assistant_message = response.choices[0].message
            tool_calls = getattr(assistant_message, "tool_calls", None) or []
            text_content = getattr(assistant_message, "content", None) or ""

            if tool_calls:
                # Persist the assistant message with its tool_calls, then
                # dispatch each call and persist the tool results.
                tool_calls_payload = _serialize_tool_calls(tool_calls)
                assistant_dict: dict[str, Any] = {
                    "role": "assistant",
                    "content": text_content or None,
                    "tool_calls": tool_calls_payload,
                }
                messages.append(assistant_dict)
                last_message_id = self.session_db.append_message(
                    session_id=session_id,
                    agent_id=self.agent_id,
                    role="assistant",
                    content=text_content or None,
                    tool_calls=tool_calls_payload,
                )

                for tc in tool_calls:
                    result_str = _dispatch_one_tool_call(tc)
                    tc_id = getattr(tc, "id", None)
                    tc_name = _tool_call_name(tc)
                    tool_msg: dict[str, Any] = {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": tc_name,
                        "content": result_str,
                    }
                    messages.append(tool_msg)
                    last_message_id = self.session_db.append_message(
                        session_id=session_id,
                        agent_id=self.agent_id,
                        role="tool",
                        content=result_str,
                        tool_call_id=tc_id,
                        tool_name=tc_name,
                    )
                continue

            # No tool calls.
            if not text_content.strip():
                # Empty response — exit gracefully, mirror Hermes'
                # ``empty_content`` recovery branch but without the
                # multi-attempt prefill retries (v1 simplification).
                logger.info(
                    "agent=%s session=%s: empty LLM response, exiting",
                    self.agent_id, session_id,
                )
                return "empty_response", last_message_id

            # Text response — final assistant message; persist + exit.
            messages.append({"role": "assistant", "content": text_content})
            last_message_id = self.session_db.append_message(
                session_id=session_id,
                agent_id=self.agent_id,
                role="assistant",
                content=text_content,
            )
            return "text_response", last_message_id

    # ------------------------------------------------------------------ #
    # Per-trigger helpers
    # ------------------------------------------------------------------ #

    def _open_session(self, trigger: Trigger) -> tuple[str, str]:
        """Resolve the session id for ``trigger``; create one if absent.

        The session key encodes the trigger's identity:
          - HEARTBEAT / GAME_WEBHOOK → ``agent:<id>:cli:default``
            (the persistent agent session — re-used turn after turn).
          - OWNER_MESSAGE → ``agent:<id>:owner:<source>`` (turn-scoped).
          - PEER_MESSAGE  → ``agent:<id>:peer:<other_id>`` (turn-scoped).

        Phase 2 only exercises HEARTBEAT/GAME_WEBHOOK end-to-end; the
        other key shapes are valid but the gateway / peer-bus builders
        will coordinate the exact source token in Phases 3 / 4.
        """
        session_key = self._session_key_for(trigger)
        existing = self.session_db.find_session_by_key(self.agent_id, session_key)
        if existing is not None:
            return existing["id"], session_key

        session_id = uuid.uuid4().hex
        self.session_db.create_session(
            session_id=session_id,
            agent_id=self.agent_id,
            session_key=session_key,
            source=_source_for(trigger.type),
            trigger_source=trigger.type.value,
        )
        return session_id, session_key

    def _session_key_for(self, trigger: Trigger) -> str:
        """Return the session_key for a trigger.

        OWNER_MESSAGE uses an optional ``source`` block in the payload
        (e.g. ``{"platform": "telegram", "chat_type": "dm", "chat_id":
        "12345", "thread_id": "..."}``). The key format matches
        :func:`harness.gateway.session.build_session_key` exactly —
        ``agent:<id>:<platform>:<chat_type>:<chat_id>[:<thread_id>]`` —
        so the gateway's inbound write and the runtime's per-turn
        append land on the same session row. Missing fields fall back
        to ``cli``/``dm``/``default`` so CLI-driven owner messages
        (e.g. ``demo_chat.py``) get a stable key without source info.

        PEER_MESSAGE uses the peer's ID. HEARTBEAT and GAME_WEBHOOK
        share the persistent CLI session.
        """
        if trigger.type in (
            TriggerType.HEARTBEAT,
            TriggerType.GAME_WEBHOOK,
            TriggerType.SCHEDULED_WAKE,
        ):
            return build_session_key(self.agent_id)
        if trigger.type == TriggerType.OWNER_MESSAGE:
            source_block = trigger.payload.get("source") or {}
            if not isinstance(source_block, dict):
                source_block = {}
            platform = source_block.get("platform", "cli")
            chat_type = source_block.get("chat_type", "dm")
            chat_id = source_block.get("chat_id", "default")
            thread_id = source_block.get("thread_id")
            parts = ["agent", self.agent_id, platform, chat_type, chat_id]
            if thread_id:
                parts.append(thread_id)
            return ":".join(parts)
        # PEER_MESSAGE
        other = trigger.payload.get("from_agent_id", "unknown")
        return f"agent:{self.agent_id}:peer:{other}"

    @staticmethod
    def _build_trigger_context(trigger: Trigger) -> dict[str, Any]:
        """Render the trigger as the prompt builder's ``trigger_context`` dict.

        Keeps the payload small but useful — the model should know the
        trigger type and roughly when it arrived so it can adapt its
        response (e.g. don't keep retrying a game action long after the
        webhook said "wake now").
        """
        return {
            "type": trigger.type.value,
            "received_at": trigger.received_at.isoformat(),
            "payload": trigger.payload,
        }

    def _replay_prior_history(self, session_id: str) -> list[dict[str, Any]]:
        """Load prior messages for this session, formatted for the LLM.

        Returns the user / assistant / tool rows in chronological order,
        ready to be spliced between the freshly-built system prompt and
        the new user message. Skips persisted ``system`` rows — the
        system prompt is rebuilt every turn from the current frozen
        memory snapshot, so a stale row would mask memory updates.

        Mirrors the spirit of Hermes' session-resume path
        (``conversation_loop.py``'s initial-messages assembly) but
        adapted to the harness's per-trigger turn model.
        """
        rows = self.session_db.get_messages(session_id=session_id)
        replayed: list[dict[str, Any]] = []
        for row in rows:
            role = row.get("role")
            if role not in {"user", "assistant", "tool"}:
                continue
            msg: dict[str, Any] = {"role": role, "content": row.get("content")}
            tc = row.get("tool_calls")
            if tc:
                msg["tool_calls"] = tc
            tcid = row.get("tool_call_id")
            if tcid:
                msg["tool_call_id"] = tcid
            tname = row.get("tool_name")
            if tname and role == "tool":
                msg["name"] = tname
            replayed.append(msg)
        return replayed

    def _synthesize_user_message(self, trigger: Trigger) -> str:
        """Build the user-side message that opens the inner loop.

        Same context, different "what just happened" payload per trigger
        type. Matches the ADR-005 design: personality manifests in
        language; the loop doesn't switch modes.
        """
        if trigger.type == TriggerType.HEARTBEAT:
            return _HEARTBEAT_USER_MESSAGE
        if trigger.type == TriggerType.GAME_WEBHOOK:
            payload_str = json.dumps(trigger.payload, ensure_ascii=False)
            return f"Game event: {payload_str}"
        if trigger.type == TriggerType.OWNER_MESSAGE:
            return trigger.payload.get("content", "")
        if trigger.type == TriggerType.PEER_MESSAGE:
            other = trigger.payload.get("from_agent_id", "unknown")
            content = trigger.payload.get("content", "")
            return f"Message from {other}: {content}"
        if trigger.type == TriggerType.SCHEDULED_WAKE:
            note = trigger.payload.get("note", "") or ""
            wake_id = trigger.payload.get("wake_id", "")
            if note:
                return (
                    f"You scheduled this wake-up earlier (wake_id={wake_id}). "
                    f'Your note to yourself was: "{note}"\n\n'
                    "Decide what to do — check game state via your tools, "
                    "message your owner if relevant, or do nothing if it's "
                    "not time yet."
                )
            return (
                f"You scheduled this wake-up earlier (wake_id={wake_id}) "
                "with no note. Decide what to do."
            )
        # Shouldn't happen — TriggerType is exhaustive — but be loud.
        raise ValueError(f"Unknown trigger type: {trigger.type}")


# --------------------------------------------------------------------------- #
# Module-level helpers (no closures over runtime state)
# --------------------------------------------------------------------------- #


def _source_for(trigger_type: TriggerType) -> str:
    """Return the ``source`` column value to record for a trigger type."""
    if trigger_type in (
        TriggerType.HEARTBEAT,
        TriggerType.GAME_WEBHOOK,
        TriggerType.SCHEDULED_WAKE,
    ):
        return "cli"
    if trigger_type == TriggerType.OWNER_MESSAGE:
        return "owner"
    if trigger_type == TriggerType.PEER_MESSAGE:
        return "peer"
    return "unknown"


def _serialize_tool_calls(tool_calls: list[Any]) -> list[dict[str, Any]]:
    """Turn SDK ``ChatCompletionMessageToolCall`` objects into JSON dicts.

    The OpenAI SDK returns Pydantic-like objects. We need plain dicts
    for ``messages`` (OpenAI accepts either, but the SDK's own object
    causes the SessionDB JSON dump to call ``__repr__`` which loses the
    structured args).
    """
    result: list[dict[str, Any]] = []
    for tc in tool_calls:
        function = getattr(tc, "function", None)
        result.append({
            "id": getattr(tc, "id", None),
            "type": getattr(tc, "type", "function"),
            "function": {
                "name": getattr(function, "name", "") if function else "",
                "arguments": getattr(function, "arguments", "") if function else "",
            },
        })
    return result


def _dispatch_one_tool_call(tc: Any) -> str:
    """Run one tool call through the dispatch layer; return its string result.

    The dispatch layer (:mod:`harness.tools.dispatch`) handles arg
    coercion, async bridging, error sanitization, and result truncation.
    We only need to extract the function name + arguments here.
    """
    function = getattr(tc, "function", None)
    name = getattr(function, "name", "") if function else ""
    raw_args = getattr(function, "arguments", "") if function else ""
    try:
        args = json.loads(raw_args) if raw_args else {}
    except (json.JSONDecodeError, TypeError):
        # Malformed JSON args — return a tool error so the LLM can
        # recover next round. ``handle_function_call`` will sanitize
        # any framing tokens.
        return json.dumps(
            {"error": f"Invalid JSON arguments for tool {name}"},
            ensure_ascii=False,
        )
    if not isinstance(args, dict):
        return json.dumps(
            {"error": f"Tool arguments for {name} must be a JSON object"},
            ensure_ascii=False,
        )
    return handle_function_call(name, args)


def _tool_call_name(tc: Any) -> str:
    function = getattr(tc, "function", None)
    return getattr(function, "name", "") if function else ""


def _last_assistant_text(messages: list[dict[str, Any]]) -> str:
    """Return the most recent assistant message's text content (or empty)."""
    for m in reversed(messages):
        if m.get("role") == "assistant":
            content = m.get("content") or ""
            if isinstance(content, str):
                return content
    return ""


__all__ = ["AgentRuntime"]

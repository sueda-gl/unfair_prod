"""Drive ONE Su'Claw turn so the LLM autonomously creates a game entity.

Builds Su'Claw's runtime with the ``http_call`` tool ENABLED (unlike
demo_chat.py which disables it), injects an owner-message trigger, and runs
the agent loop. The model decides on a domain + profile and issues the
``http_call`` POST to /api/dev/create-entity itself.

Run from the harness project root:
    .venv/bin/python scripts/demo_generate.py
    .venv/bin/python scripts/demo_generate.py "It's your turn, commander."

Requires:
    - .env with LLM_* + LLM_ALLOWED_HOSTS=^https?://127\\.0\\.0\\.1:3000
    - ~/.tilegame/agents/suclaw/SOUL.md (+ STRATEGY.md creation skill)
    - the game server running at http://127.0.0.1:3000
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

from harness.agent import build_runtime
from harness.loop.game_tokens import GameTokenStore
from harness.loop.triggers import Trigger, TriggerType
from harness.state.session import SessionDB

AGENT_ID = "suclaw"
DEFAULT_MSG = "It's your turn, commander. Strengthen the civ."


async def main(message: str) -> int:
    # register_http=True wires the http_call tool against config.allowed_hosts.
    # Passing a GameTokenStore enables auth-header injection so the agent can
    # read its real state from the authed GET /api/agent/<id>/world (the
    # /api/dev/create-entity endpoint is unauthenticated and ignores the header).
    runtime = build_runtime(
        AGENT_ID, register_http=True, game_token_store=GameTokenStore()
    )

    trigger = Trigger(
        type=TriggerType.OWNER_MESSAGE,
        agent_id=AGENT_ID,
        payload={"content": message, "source": {"platform": "cli", "chat_id": "demo"}},
        received_at=datetime.now(timezone.utc),
    )

    print(f"\n>>> owner -> {AGENT_ID}: {message}\n")
    summary = await runtime.handle_trigger(trigger)
    print(
        f"--- exit_reason={summary['exit_reason']} "
        f"iterations={summary['iterations_used']} "
        f"session_id={summary['session_id']}"
    )

    # Dump the full message trail for this session so we can SEE the agent's
    # tool call (domain + profile) and the tool result row.
    db = SessionDB()
    msgs = db.get_messages(session_id=summary["session_id"])
    print("\n===== SESSION MESSAGE TRAIL =====")
    for m in msgs:
        role = m["role"]
        if role == "system":
            continue  # skip the long system prompt
        content = m.get("content")
        tool_calls = m.get("tool_calls")
        if role == "assistant" and tool_calls:
            print(f"\n[assistant -> TOOL CALL(S)]")
            for tc in tool_calls:
                fn = tc.get("function", {})
                print(f"  tool: {fn.get('name')}")
                print(f"  args: {fn.get('arguments')}")
            if content:
                print(f"  (also said: {content})")
        elif role == "tool":
            print(f"\n[tool result name={m.get('tool_name')}]")
            print(f"  {content}")
        elif role == "assistant":
            print(f"\n[assistant text]\n  {content}")
        elif role == "user":
            print(f"\n[user]\n  {content}")
    print("\n===== END TRAIL =====")
    return 0


if __name__ == "__main__":
    msg = " ".join(sys.argv[1:]).strip() or DEFAULT_MSG
    raise SystemExit(asyncio.run(main(msg)))

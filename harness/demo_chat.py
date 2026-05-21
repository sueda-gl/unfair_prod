"""Tiny smoke driver — boots an agent and sends one OWNER_MESSAGE.

Run from the project root:
    .venv/bin/python demo_chat.py "your message here"

The agent reads ``.env`` for credentials and uses ``~/.tilegame/agents/alex/``
for its SOUL/MEMORY. Each invocation is one turn (owner-message sessions end
after one turn by design); state persists in MEMORY.md/OWNER.md across runs.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

from harness.agent import build_runtime
from harness.loop.triggers import Trigger, TriggerType
from harness.state.session import SessionDB


async def main(message: str) -> int:
    runtime = build_runtime("alex", register_http=False)

    trigger = Trigger(
        type=TriggerType.OWNER_MESSAGE,
        agent_id="alex",
        payload={"content": message, "source": {"platform": "cli", "chat_id": "demo"}},
        received_at=datetime.now(timezone.utc),
    )

    print(f"\n>>> owner: {message}\n")
    summary = await runtime.handle_trigger(trigger)
    print(f"--- exit_reason={summary['exit_reason']} iterations={summary['iterations_used']}")

    # Pull the assistant's final message back out of SessionDB and print it.
    db = SessionDB()
    msgs = db.get_messages(session_id=summary["session_id"])
    assistant_text = next(
        (m["content"] for m in reversed(msgs) if m["role"] == "assistant" and m["content"]),
        None,
    )
    if assistant_text:
        print(f"\n<<< alex:\n{assistant_text}\n")
    else:
        print("\n<<< alex: (no text response — check session messages)")
        for m in msgs:
            print(f"  [{m['role']}] {m.get('content') or m.get('tool_calls') or ''!r}")
    return 0


if __name__ == "__main__":
    msg = " ".join(sys.argv[1:]).strip() or "Hi Alex — introduce yourself in two sentences."
    raise SystemExit(asyncio.run(main(msg)))

"""CLI helper: pair a new WhatsApp account for an agent via QR code.

Usage::

    python scripts/pair_whatsapp.py --agent-id sue_alex
    python scripts/pair_whatsapp.py --agent-id sue_alex --bridge-dir scripts/whatsapp-bridge

What it does:

1. Validates the agent directory exists at ``<TILEGAME_HOME>/agents/<agent_id>/``.
2. Validates Node.js >=18 is on PATH.
3. Adds a :class:`WhatsAppAccountPool` entry for ``agent_id`` if absent
   (account_id == agent_id in v1 — 1:1).
4. Resolves session_dir to ``<TILEGAME_HOME>/whatsapp/sessions/<agent_id>``
   and creates it.
5. Spawns ``node bridge.js --pair-only --account-id <agent_id> --session
   <session_dir>`` as a foreground subprocess. The bridge prints the QR
   code to stderr; this script tees stderr to its own stderr so the user
   sees the QR.
6. Waits for the subprocess to exit. Exit code 0 = paired; non-zero = failed.
7. On success: marks the pool entry as paired + assigns to the agent.
8. On failure: cleans up the session dir.

Restart the gateway after pairing so the new account is picked up.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

# Allow running from a fresh checkout: ensure the repo root is on sys.path.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from harness.gateway.whatsapp_pool import WhatsAppAccountPool  # noqa: E402
from harness.state.db import get_tilegame_home  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Pair a new WhatsApp account for an agent via QR code."
    )
    parser.add_argument(
        "--agent-id",
        required=True,
        help="Agent identifier — used as both the directory name under agents/ "
        "and the WhatsApp account_id (1:1 in v1).",
    )
    parser.add_argument(
        "--bridge-dir",
        default=None,
        help="Override the WhatsApp bridge directory. Defaults to "
        "the repo's scripts/whatsapp-bridge.",
    )
    args = parser.parse_args(argv)

    agent_id = args.agent_id.strip()
    if not agent_id:
        print("ERROR: --agent-id must not be empty", file=sys.stderr)
        return 2

    # Node.js >=18 check — fail cleanly with install guidance.
    node_check = _check_node_version()
    if node_check is not None:
        print(f"ERROR: {node_check}", file=sys.stderr)
        return 1

    home = get_tilegame_home()

    # 1. Validate agent directory.
    agent_dir = home / "agents" / agent_id
    if not agent_dir.exists():
        print(
            f"ERROR: agent directory {agent_dir} not found.\n"
            f"Run `scripts/add_owner.py --platform whatsapp --user-id <phone> "
            f"--agent-id {agent_id}` first to create the agent.",
            file=sys.stderr,
        )
        return 1

    # 2. Resolve / create the session directory.
    session_dir = home / "whatsapp" / "sessions" / agent_id
    session_dir.mkdir(parents=True, exist_ok=True)

    # 3. Resolve the bridge dir + bridge.js script.
    bridge_dir = (
        Path(args.bridge_dir).expanduser()
        if args.bridge_dir
        else _REPO_ROOT / "scripts" / "whatsapp-bridge"
    )
    bridge_script = bridge_dir / "bridge.js"
    if not bridge_script.exists():
        print(f"ERROR: bridge.js not found at {bridge_script}", file=sys.stderr)
        return 1
    if not (bridge_dir / "node_modules").exists():
        print(
            f"ERROR: {bridge_dir}/node_modules is missing. Install bridge "
            f"dependencies first:\n  cd {bridge_dir} && npm install",
            file=sys.stderr,
        )
        return 1

    # 4. Add an entry to the WhatsApp pool if absent.
    pool = WhatsAppAccountPool()
    existing = pool.lookup(agent_id)
    if existing is None:
        pool.add_account(agent_id, session_dir=session_dir)
        print(f"OK added {agent_id} to whatsapp pool")
    elif existing.paired:
        print(
            f"WARN {agent_id} is already paired (since {existing.paired_at}). "
            "Re-pairing will overwrite the existing creds."
        )

    # 5. Spawn the bridge in pair-only mode. The bridge writes the QR to
    #    stderr; we don't capture — let the user see it on their terminal.
    print(
        f"Spawning bridge for pairing. Scan the QR code with WhatsApp "
        f"on your phone (Linked Devices → Link a Device).",
        flush=True,
    )
    cmd = [
        "node",
        str(bridge_script),
        "--pair-only",
        "--account-id", agent_id,
        "--session", str(session_dir),
    ]
    try:
        result = subprocess.run(cmd, check=False)
    except KeyboardInterrupt:
        print("\nPairing cancelled by user.", file=sys.stderr)
        _cleanup_failed_session(session_dir)
        return 1

    if result.returncode != 0:
        print(
            f"\nERROR: pairing failed (bridge exited with code "
            f"{result.returncode}).",
            file=sys.stderr,
        )
        _cleanup_failed_session(session_dir)
        return result.returncode or 1

    # 6. On success: mark paired + assign to the agent.
    pool.mark_paired(agent_id)
    pool.assign(agent_id, agent_id)

    print(f"\nOK {agent_id} is paired and assigned.")
    print(
        "WARN restart the gateway for the new WhatsApp adapter to come online."
    )
    return 0


def _check_node_version() -> str | None:
    """Return None when Node >=18 is available, else an error message."""
    node = shutil.which("node")
    if not node:
        return (
            "Node.js is not on PATH. Install Node.js >=18 (e.g. via nvm: "
            "`nvm install 18 && nvm use 18`) and re-run this script."
        )
    try:
        result = subprocess.run(
            [node, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"could not run `node --version`: {exc}"
    if result.returncode != 0:
        return f"`node --version` exited {result.returncode}: {result.stderr.strip()}"
    raw = result.stdout.strip().lstrip("v")
    try:
        major = int(raw.split(".")[0])
    except (ValueError, IndexError):
        return f"could not parse Node version: {result.stdout.strip()!r}"
    if major < 18:
        return (
            f"Node {raw} is too old (need >=18). Upgrade via nvm: "
            "`nvm install 18 && nvm use 18`."
        )
    return None


def _cleanup_failed_session(session_dir: Path) -> None:
    """Remove a half-paired session dir so the next attempt is clean.

    Best-effort — if removal fails (open file handles, permissions), log
    and continue. The session dir is per-agent so a stale one only
    affects the same agent's next pairing.
    """
    try:
        if session_dir.exists():
            shutil.rmtree(session_dir, ignore_errors=True)
    except OSError as exc:
        print(
            f"warning: could not remove {session_dir}: {exc}",
            file=sys.stderr,
        )


if __name__ == "__main__":  # pragma: no cover — CLI entrypoint
    raise SystemExit(main())

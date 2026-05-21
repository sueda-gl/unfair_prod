# Adapted from: /Users/suedagul/hermes investigation/hermes-agent/gateway/platforms/whatsapp.py
# Modifications:
#   - Hermes' adapter is 1,282 lines because it owns voice transcription,
#     media caching (image/audio/video/document), document content injection,
#     pidfile management, port-killing fallbacks, group policy gymnastics,
#     mention-pattern compilation, forum topic handling, reply-prefix
#     per-chat overrides, npm-install auto-bootstrap, and managed-bridge
#     exit detection across many platforms. v1 harness adapter is < 250
#     lines: connect → probe /health → start poll task; disconnect →
#     cancel poll task; send → POST /accounts/<id>/send; long-poll →
#     GET /accounts/<id>/messages. The bridge spawn is delegated to
#     WhatsAppBridgeManager (one bridge process for the whole harness,
#     not one per adapter — the architectural win documented in the
#     ADR-012 proposal).
#   - DM allowlist enforcement preserved from Hermes' _should_process_message
#     (hermes whatsapp.py:454-486), simplified: dropped group policy,
#     mention-pattern detection, forum topic handling, broadcast-chat
#     detection. v1 is DMs only; groups are silently dropped at the bridge
#     layer.
#   - _effective_reply_prefix preserved from Hermes (whatsapp.py:281-291)
#     because the bridge consumes this via WHATSAPP_REPLY_PREFIX env var
#     and we want the same prefix logic across Python ↔ Node.
#   - UTF-16-safe chunking inherited from BasePlatformAdapter.truncate_message.
#   - bound_agent_id mode mirrors TelegramAdapter / DiscordAdapter exactly.
"""WhatsApp platform adapter — talks HTTP to the shared multi-account bridge.

Per ADR-012 (proposed): the bridge is one Node process running N Baileys
sockets behind one HTTP port. Each Python ``WhatsAppAdapter`` instance
serves exactly one WhatsApp account and hits ``/accounts/<account_id>/*``
endpoints on the shared bridge.

Lifecycle:

  - ``connect()`` probes ``/health`` and checks that *our* account's
    status is ``"connected"``. Spawns the long-poll task.
  - ``disconnect()`` cancels the poll task. Does NOT tear down the
    bridge (other adapters share it).
  - ``send()`` POSTs to ``/accounts/<account_id>/send`` with a chunked
    payload. Returns :class:`SendResult`.

DM allowlist: each adapter holds the allowlist resolved per agent from
the owner registry (the canonical "which phone numbers reach this
agent" surface). Non-allowlisted senders are silently dropped before
``handle_message`` fires. Group messages are dropped at the bridge.

The bridge process itself is owned by :class:`WhatsAppBridgeManager`
(single instance per process). The runner constructs the manager once
at boot and passes the bridge URL to each adapter.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

from harness.gateway.config import Platform
from harness.gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)
from harness.gateway.session import SessionSource

logger = logging.getLogger(__name__)

# Self-chat mode injects a prefix on outbound text so the user can
# distinguish their own typed messages from the agent's replies (both
# arrive in the same WhatsApp chat). Pattern + default from
# hermes-agent/gateway/platforms/whatsapp.py:245. Re-branded for
# tilegame-harness; the env var override keeps Hermes parity.
DEFAULT_REPLY_PREFIX = "⚕ *tilegame agent*\n────────────\n"

# WhatsApp's practical UX limit on a single message — the protocol max
# is ~65K but mobile clients render anything past ~4K as a "tap to view"
# spoiler. Same value as Hermes (whatsapp.py:244).
MAX_MESSAGE_LENGTH = 4096


# --------------------------------------------------------------------- #
# WhatsAppAdapter
# --------------------------------------------------------------------- #


class WhatsAppAdapter(BasePlatformAdapter):
    """HTTP-only WhatsApp adapter — one per agent, all sharing one bridge.

    Construct with the agent's WhatsApp account_id, the URL of the shared
    bridge, the agent's bound_agent_id, and the agent's DM allowlist.
    Call :meth:`set_message_handler` to wire the runner's inbound handler
    before :meth:`connect`.

    Attributes:
        account_id: The WhatsApp account this adapter serves. Sent in
            every request path (``/accounts/<account_id>/*``).
        bridge_url: Base URL of the shared bridge HTTP server
            (e.g. ``http://127.0.0.1:3001``).
        allowed_owners: Set of phone numbers (or full WhatsApp JIDs)
            allowed to DM this agent. Empty = no one (fail-closed).
    """

    MAX_MESSAGE_LENGTH = MAX_MESSAGE_LENGTH

    def __init__(
        self,
        account_id: str,
        bridge_url: str,
        bound_agent_id: str | None = None,
        allowed_owners: list[str] | None = None,
    ):
        if not account_id:
            raise ValueError("account_id is required")
        if not bridge_url:
            raise ValueError("bridge_url is required")
        super().__init__(Platform.WHATSAPP, bound_agent_id=bound_agent_id)
        self.account_id = account_id
        self.bridge_url = bridge_url.rstrip("/")
        self.allowed_owners: set[str] = set(allowed_owners or [])
        # Per-message-source agent resolution: matches Telegram/Discord
        # shape so the runner wires the same callback. In bound-agent
        # mode it's bypassed.
        self.resolve_agent: Any = None
        # Lazy: created on connect, closed on disconnect.
        self._http_session: aiohttp.ClientSession | None = None
        self._poll_task: asyncio.Task | None = None

    @property
    def name(self) -> str:
        return f"WhatsApp:{self.account_id}"

    def _effective_reply_prefix(self) -> str:
        """Return the prefix the Node bridge prepends in self-chat mode.

        The adapter doesn't actually USE the prefix when chunking outgoing
        text — the bridge takes care of that — but the runtime needs to
        account for the prefix length so chunks fit under WhatsApp's UX
        cap after the bridge adds the prefix. Pattern from
        hermes-agent/gateway/platforms/whatsapp.py:281-291.
        """
        whatsapp_mode = os.getenv("WHATSAPP_MODE", "self-chat")
        if whatsapp_mode != "self-chat":
            return ""
        env_prefix = os.getenv("WHATSAPP_REPLY_PREFIX")
        if env_prefix is not None:
            return env_prefix.replace("\\n", "\n")
        return DEFAULT_REPLY_PREFIX

    def _outgoing_chunk_limit(self) -> int:
        """Reserve room for the bridge-side prefix so final WhatsApp text fits."""
        prefix_len = len(self._effective_reply_prefix())
        return max(1024, MAX_MESSAGE_LENGTH - prefix_len)

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def connect(self) -> bool:
        """Probe ``/health`` and start the long-poll task.

        Returns True when the bridge reports our account as
        ``"connected"``. Returns False (without raising) when the bridge
        is unreachable, our account isn't in the bridge's roster, or our
        account's status isn't ``"connected"``. The runner logs + skips
        on False.
        """
        self._http_session = aiohttp.ClientSession()
        try:
            async with self._http_session.get(
                f"{self.bridge_url}/health",
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status != 200:
                    logger.warning("[%s] bridge /health returned %d", self.name, resp.status)
                    await self._http_session.close()
                    self._http_session = None
                    return False
                data = await resp.json()
        except Exception as exc:
            logger.warning("[%s] bridge /health unreachable: %s", self.name, exc)
            await self._http_session.close()
            self._http_session = None
            return False

        # `accounts` is the per-account dict the bridge returns. If our
        # account_id isn't in it the bridge didn't load us — likely a
        # config-file mismatch.
        bridge_accounts = data.get("accounts", {})
        my_state = (bridge_accounts.get(self.account_id) or {}).get("status")
        if my_state != "connected":
            logger.warning(
                "[%s] bridge has account in state %r (expected 'connected')",
                self.name, my_state,
            )
            # Don't tear down the session — we keep the adapter "ready"
            # so the poll task can pick up when the bridge reconnects.
            # But the runner sees a False here and skips registering us.
            await self._http_session.close()
            self._http_session = None
            return False

        self._poll_task = asyncio.create_task(self._poll_messages())
        self._running = True
        logger.info("[%s] connected via bridge", self.name)
        return True

    async def disconnect(self) -> None:
        """Cancel the poll task and close the HTTP session.

        Does NOT stop the bridge process — that's :class:`WhatsAppBridgeManager`'s
        job. Multiple adapters share the bridge; tearing it down here would
        break the others.
        """
        if not self._running:
            return
        if self._poll_task and not self._poll_task.done():
            self._poll_task.cancel()
            try:
                await self._poll_task
            except (asyncio.CancelledError, Exception):
                pass
        self._poll_task = None
        if self._http_session and not self._http_session.closed:
            await self._http_session.close()
        self._http_session = None
        self._running = False
        logger.info("[%s] disconnected", self.name)

    # ------------------------------------------------------------------ #
    # Outbound
    # ------------------------------------------------------------------ #

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """POST a (possibly chunked) message to ``/accounts/<account_id>/send``.

        The bridge takes care of self-chat-mode prefix injection +
        per-chunk delivery delay. We chunk on this side as well so the
        adapter's UTF-16-safe truncation kicks in for long replies.
        """
        if not self._running or self._http_session is None:
            return SendResult(success=False, error="Not connected")
        if not content or not content.strip():
            return SendResult(success=True)

        try:
            chunks = self.truncate_message(content, self._outgoing_chunk_limit())
            last_message_id: str | None = None
            for idx, chunk in enumerate(chunks):
                payload: dict[str, Any] = {"chatId": chat_id, "message": chunk}
                # Only the first chunk replies to the original message.
                if reply_to and idx == 0:
                    payload["replyTo"] = reply_to

                async with self._http_session.post(
                    f"{self.bridge_url}/accounts/{self.account_id}/send",
                    json=payload,
                    timeout=aiohttp.ClientTimeout(total=30),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        last_message_id = data.get("messageId")
                    else:
                        text = await resp.text()
                        return SendResult(success=False, error=text)
        except Exception as exc:
            return SendResult(success=False, error=str(exc))
        return SendResult(success=True, message_id=last_message_id)

    async def send_typing(self, chat_id: str) -> None:
        """Send the typing indicator to ``chat_id``. Best-effort, no result."""
        if not self._running or self._http_session is None:
            return
        try:
            async with self._http_session.post(
                f"{self.bridge_url}/accounts/{self.account_id}/typing",
                json={"chatId": chat_id},
                timeout=aiohttp.ClientTimeout(total=5),
            ):
                pass
        except Exception:
            pass  # Typing indicators are non-essential.

    # ------------------------------------------------------------------ #
    # Inbound — long-poll
    # ------------------------------------------------------------------ #

    async def _poll_messages(self) -> None:
        """Loop forever pulling from ``/accounts/<account_id>/messages``.

        The bridge's endpoint is short-polled (60s timeout) and returns
        the full pending queue on each call. We sleep 1s between polls
        to bound the rate.
        """
        while self._running:
            if self._http_session is None:
                break
            try:
                async with self._http_session.get(
                    f"{self.bridge_url}/accounts/{self.account_id}/messages",
                    timeout=aiohttp.ClientTimeout(total=60),
                ) as resp:
                    if resp.status == 200:
                        messages = await resp.json()
                        for raw in messages:
                            event = self._build_event(raw)
                            if event is not None:
                                await self.handle_message(event)
                    elif resp.status == 404:
                        # Bridge doesn't know our account_id — bail; we'll
                        # be reconnected by the runner.
                        logger.warning(
                            "[%s] bridge returned 404 for /messages (account dropped)",
                            self.name,
                        )
                        return
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("[%s] poll error: %s", self.name, exc)
                await asyncio.sleep(5)
            await asyncio.sleep(1)

    def _should_process_message(self, data: dict[str, Any]) -> bool:
        """DM allowlist + group rejection (v1 is DMs only).

        Adapted from hermes-agent/gateway/platforms/whatsapp.py:454-486
        but stripped of group_policy, mention_patterns, forum-topic,
        free-response-chats, and broadcast-chat detection. The bridge
        already drops group messages so this is defense-in-depth.
        """
        if data.get("isGroup"):
            return False  # bridge should have dropped already, belt-and-braces
        # Allowlist empty = nobody (fail-closed, mirrors the Hermes
        # allowlist.js posture).
        if not self.allowed_owners:
            # In self-chat mode the bridge accepts only fromMe; the
            # owner IS the sender so we still need them in the allowlist.
            # An empty allowlist means "no one allowed", which would
            # drop self-chat too — that's intentional fail-closed.
            return False
        sender_id = str(data.get("senderId") or "")
        if not sender_id:
            return False
        # Normalize the sender to bare phone number for allowlist match.
        normalized = sender_id.replace(":", "@", 1).split("@", 1)[0].lstrip("+")
        if normalized in self.allowed_owners or sender_id in self.allowed_owners:
            return True
        if "*" in self.allowed_owners:
            return True
        return False

    def _build_event(self, data: dict[str, Any]) -> MessageEvent | None:
        """Normalize a bridge message dict into a :class:`MessageEvent`."""
        if not self._should_process_message(data):
            return None

        # Bound-agent mode: skip resolve_agent. Otherwise call into the
        # runner's owner_registry. Same pattern as Telegram/Discord.
        if self.bound_agent_id is not None:
            agent_id: str | None = self.bound_agent_id
        else:
            agent_id = None
            if self.resolve_agent is not None:
                try:
                    agent_id = self.resolve_agent(str(data.get("senderId") or ""))
                except Exception:
                    agent_id = None
        if not agent_id:
            logger.debug(
                "[%s] sender %s not mapped to any agent; dropping",
                self.name, data.get("senderId"),
            )
            return None

        chat_id = str(data.get("chatId") or "")
        sender_id = str(data.get("senderId") or "")
        message_id = data.get("messageId")
        body = str(data.get("body") or "")

        # Classify the message type. v1 surfaces a coarse type so the
        # runtime can later decide what to do; the runtime currently
        # only consumes ``text``.
        media_type = str(data.get("mediaType") or "").lower()
        if data.get("hasMedia"):
            if "image" in media_type:
                msg_type = MessageType.PHOTO
            elif media_type in {"audio", "ptt"}:
                msg_type = MessageType.VOICE
            elif "document" in media_type:
                msg_type = MessageType.DOCUMENT
            else:
                msg_type = MessageType.TEXT
        else:
            msg_type = MessageType.TEXT

        source = SessionSource(
            agent_id=agent_id,
            platform=Platform.WHATSAPP,
            chat_id=chat_id,
            chat_type="dm",  # v1 DMs only
            user_id=sender_id or None,
            user_name=str(data.get("senderName") or "") or None,
            message_id=str(message_id) if message_id else None,
        )

        return MessageEvent(
            text=body,
            source=source,
            message_type=msg_type,
            message_id=str(message_id) if message_id else None,
        )


# --------------------------------------------------------------------- #
# WhatsAppBridgeManager — owns the Node bridge process
# --------------------------------------------------------------------- #


@dataclass(frozen=True)
class WhatsAppAccountConfig:
    """Input to :meth:`WhatsAppBridgeManager.start` — one row per account.

    The manager serializes a list of these to a tmp JSON file and passes
    its path to the bridge via ``--accounts-config``.
    """

    account_id: str
    session_dir: str


class WhatsAppBridgeManager:
    """Owns the lifecycle of the shared Node bridge process.

    One instance per process. Construct with the bridge directory + port;
    call :meth:`start` to spawn ``node bridge.js`` and wait for it to
    report healthy. Call :meth:`stop` on shutdown.

    The manager is intentionally narrow:
      - One bridge process. If you need to add accounts at runtime
        you stop + start (or send SIGHUP — followup, not v1).
      - No node_modules auto-install. The bridge directory must already
        have ``node_modules/``; we document the ``npm install`` step.
      - No PID file management. If we crash, the bridge dies with us
        because it's a child process; orphaned bridges are an operator
        concern (a stray bridge holding the port surfaces clearly via
        the start-time port-conflict error).

    Per role spec: if Node isn't available or the bridge fails to start,
    we log a clear warning and return False — the gateway continues
    running with Telegram/Discord only.
    """

    def __init__(
        self,
        bridge_dir: Path,
        port: int = 3001,
        reply_prefix: str | None = None,
    ):
        self.bridge_dir = bridge_dir
        self.port = port
        self.reply_prefix = reply_prefix
        self._process: subprocess.Popen | None = None
        self._config_tmp: Path | None = None
        self._log_fh = None

    @property
    def bridge_url(self) -> str:
        """Base URL the adapters use to reach this bridge."""
        return f"http://127.0.0.1:{self.port}"

    async def start(self, accounts: list[WhatsAppAccountConfig]) -> bool:
        """Spawn the Node bridge process and wait for it to report healthy.

        ``accounts`` is the list of WhatsApp accounts to wire up. The
        bridge will create one Baileys socket per entry; an entry whose
        session directory has no ``creds.json`` is logged as
        ``needs_pairing`` and skipped by the bridge — other accounts
        keep working.

        Returns True if the bridge started AND at least one account is
        connected. False on any failure path (Node missing, bridge script
        missing, port conflict, /health unreachable after 30s).
        """
        if self._process is not None:
            logger.warning("whatsapp bridge manager: already running")
            return True
        if not accounts:
            logger.info("whatsapp bridge manager: no accounts to load; skipping start")
            return False

        if not shutil.which("node"):
            logger.warning(
                "whatsapp bridge manager: 'node' not on PATH — install Node.js >=18 "
                "or remove WhatsApp accounts from the pool"
            )
            return False

        bridge_script = self.bridge_dir / "bridge.js"
        if not bridge_script.exists():
            logger.warning(
                "whatsapp bridge manager: bridge.js not found at %s",
                bridge_script,
            )
            return False

        # Write the accounts config to a tmp JSON file. We keep the path
        # so :meth:`stop` can clean it up.
        config_payload = {
            "accounts": [
                {"account_id": a.account_id, "session_dir": a.session_dir}
                for a in accounts
            ]
        }
        fd, tmp_path = tempfile.mkstemp(prefix="whatsapp-accounts-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(config_payload, f)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        self._config_tmp = Path(tmp_path)

        # Route bridge stderr to a log so QR codes / errors are recoverable
        # via tail -f. Per ARCHITECTURE.md the operator inspects the log
        # when an account fails to pair.
        log_path = self.bridge_dir / "bridge.log"
        try:
            self._log_fh = open(log_path, "a", encoding="utf-8")
        except OSError:
            self._log_fh = None

        env = os.environ.copy()
        if self.reply_prefix is not None:
            env["WHATSAPP_REPLY_PREFIX"] = self.reply_prefix

        try:
            self._process = subprocess.Popen(
                [
                    "node",
                    str(bridge_script),
                    "--port", str(self.port),
                    "--accounts-config", str(self._config_tmp),
                ],
                stdout=self._log_fh or subprocess.DEVNULL,
                stderr=self._log_fh or subprocess.DEVNULL,
                env=env,
                # New session so SIGTERM doesn't propagate to the parent.
                start_new_session=True,
            )
        except OSError as exc:
            logger.warning("whatsapp bridge manager: spawn failed: %s", exc)
            self._cleanup_tmp()
            return False

        # Poll /health for up to 30s. The bridge sometimes needs a few
        # seconds to bind the port + initialize each Baileys socket.
        ready = False
        async with aiohttp.ClientSession() as session:
            for _ in range(30):
                await asyncio.sleep(1)
                if self._process.poll() is not None:
                    logger.warning(
                        "whatsapp bridge manager: bridge process exited early "
                        "(code %d). See %s for details.",
                        self._process.returncode, log_path,
                    )
                    self._cleanup_tmp()
                    self._process = None
                    return False
                try:
                    async with session.get(
                        f"{self.bridge_url}/health",
                        timeout=aiohttp.ClientTimeout(total=2),
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            accounts_state = data.get("accounts", {})
                            # Ready if at least one account is connected.
                            if any(
                                (acc or {}).get("status") == "connected"
                                for acc in accounts_state.values()
                            ):
                                ready = True
                                break
                            # /health is up but no accounts connected yet —
                            # wait for Baileys to finish handshaking.
                            continue
                except Exception:
                    continue

        if not ready:
            logger.warning(
                "whatsapp bridge manager: no account reached 'connected' "
                "within 30s. Check %s and re-pair via scripts/pair_whatsapp.py.",
                log_path,
            )
            await self.stop()
            return False
        logger.info(
            "whatsapp bridge manager: ready (port %d, accounts=%d)",
            self.port, len(accounts),
        )
        return True

    async def stop(self) -> None:
        """SIGTERM the bridge, wait up to 10s, then SIGKILL if needed."""
        if self._process is None:
            return
        try:
            self._process.send_signal(signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        for _ in range(10):
            if self._process.poll() is not None:
                break
            await asyncio.sleep(1)
        if self._process.poll() is None:
            logger.warning("whatsapp bridge manager: SIGTERM ignored; SIGKILL")
            try:
                self._process.kill()
            except (ProcessLookupError, PermissionError, OSError):
                pass
        self._process = None
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None
        self._cleanup_tmp()

    async def health(self) -> dict[str, Any]:
        """Fetch and return the parsed ``/health`` response. {} on error."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{self.bridge_url}/health",
                    timeout=aiohttp.ClientTimeout(total=2),
                ) as resp:
                    if resp.status != 200:
                        return {}
                    return await resp.json()
        except Exception:
            return {}

    def _cleanup_tmp(self) -> None:
        """Best-effort delete of the accounts-config tmp JSON file."""
        if self._config_tmp is not None:
            try:
                self._config_tmp.unlink(missing_ok=True)
            except OSError:
                pass
            self._config_tmp = None


__all__ = [
    "DEFAULT_REPLY_PREFIX",
    "WhatsAppAccountConfig",
    "WhatsAppAdapter",
    "WhatsAppBridgeManager",
]

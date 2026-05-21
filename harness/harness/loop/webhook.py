# Tier 4 (greenfield).
# Hermes has webhook infrastructure scattered across gateway adapters
# (telegram_webhook.py, discord webhook handlers) — each one platform-
# specific. Our webhook surface is unified for the trigger-routing loop:
# three endpoints (game / owner / peer) all enqueue a :class:`Trigger`.
# No Hermes equivalent to vendor; pattern is generic aiohttp.
"""HTTP webhook listener for the agent runtime.

Three endpoints accept POSTs and convert each into a :class:`Trigger`
that's handed to the injected ``trigger_handler``:

  - ``POST /hooks/game/{agent_id}``  → ``TriggerType.GAME_WEBHOOK``
  - ``POST /hooks/owner/{agent_id}`` → ``TriggerType.OWNER_MESSAGE``
  - ``POST /hooks/peer/{from_id}/{to_id}`` → ``TriggerType.PEER_MESSAGE``

Auth: a single shared secret in the ``X-Tilegame-Token`` header. The
token comes from ``Config`` (preferred) or the
``TILEGAME_WEBHOOK_TOKEN`` env var. If neither is set, every webhook
request is rejected (fail-closed). This is intentional — the harness
should refuse to listen until the operator explicitly configures the
secret.

The HTTP server binds to ``localhost:8765`` by default. The Phase 3
gateway-builder will register adapters that call
:meth:`inject_owner_message` / :meth:`inject_peer_message` in-process
rather than over HTTP — those bypass the auth check entirely (they're
not over the wire). Designed as thin wrappers around the same
trigger-construction code so the in-process path and the HTTP path
agree on shape.
"""

from __future__ import annotations

import hmac
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from harness.loop.triggers import Trigger, TriggerType

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
AUTH_HEADER = "X-Tilegame-Token"
TOKEN_ENV = "TILEGAME_WEBHOOK_TOKEN"

TriggerHandler = Callable[[Trigger], Awaitable[Any]]


class WebhookListener:
    """aiohttp-backed webhook server that enqueues triggers.

    Construct, then ``await start()`` once at process boot. The server
    runs on its own asyncio resources; ``await stop()`` on shutdown.

    The constructor takes the trigger handler — the runtime's
    ``handle_trigger`` coroutine in production. Tests pass an async
    spy that captures triggers without running the runtime.
    """

    def __init__(
        self,
        trigger_handler: TriggerHandler,
        *,
        token: str | None = None,
        token_store: Any = None,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
    ):
        if trigger_handler is None:
            raise ValueError("trigger_handler is required")
        self._handler = trigger_handler
        # Token precedence: constructor arg > env var > unset (fail-closed).
        # ``token=""`` from a caller is treated the same as unset.
        env_token = os.environ.get(TOKEN_ENV, "").strip()
        self._token = (token or env_token) or None
        # Optional per-agent token store. When set, ``_check_auth`` consults
        # it FIRST (keyed by the URL's agent_id); falls back to the shared
        # ``self._token`` if no active per-agent token matches. Lets
        # operators migrate gradually from single-token to per-agent.
        self._token_store = token_store
        self.host = host
        self.port = port
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """Bind and start serving. Idempotent — second call is a no-op."""
        if self._runner is not None:
            return
        self._app = self._build_app()
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        logger.info("webhook listener started on %s:%d", self.host, self.port)

    async def stop(self) -> None:
        """Tear down the server."""
        if self._runner is None:
            return
        try:
            await self._runner.cleanup()
        finally:
            self._runner = None
            self._site = None
            self._app = None

    # ------------------------------------------------------------------ #
    # In-process injection (for Phase 3 gateway / Phase 4 peer bus)
    # ------------------------------------------------------------------ #

    async def inject_owner_message(
        self,
        agent_id: str,
        content: str,
        source_metadata: dict[str, Any] | None = None,
    ) -> Any:
        """Build an OWNER_MESSAGE trigger in-process and dispatch it.

        Phase 3 hook: gateway-builder's Telegram/Discord adapters run in
        the same process as the runtime, so they call this directly
        rather than POSTing to ``/hooks/owner``. No auth check — these
        callers are inside the trust boundary.
        """
        payload: dict[str, Any] = {"content": content}
        if source_metadata:
            payload["source"] = dict(source_metadata)
        trigger = Trigger(
            type=TriggerType.OWNER_MESSAGE,
            agent_id=agent_id,
            payload=payload,
        )
        return await self._handler(trigger)

    async def inject_peer_message(
        self,
        from_agent_id: str,
        to_agent_id: str,
        content: str,
    ) -> Any:
        """Build a PEER_MESSAGE trigger in-process and dispatch it.

        Phase 4 hook: peer-bus-builder's in-process bus calls this when
        a peer message arrives for an agent on this process.
        """
        trigger = Trigger(
            type=TriggerType.PEER_MESSAGE,
            agent_id=to_agent_id,
            payload={"from_agent_id": from_agent_id, "content": content},
        )
        return await self._handler(trigger)

    # ------------------------------------------------------------------ #
    # Internal: route table + auth
    # ------------------------------------------------------------------ #

    def _build_app(self) -> web.Application:
        app = web.Application()
        app.router.add_post("/hooks/game/{agent_id}", self._handle_game)
        app.router.add_post("/hooks/owner/{agent_id}", self._handle_owner)
        app.router.add_post(
            "/hooks/peer/{from_agent_id}/{to_agent_id}", self._handle_peer
        )
        # CLAWQUEST / OpenClaw-spec game integrations POST to
        # ``{webhook_url}/hooks/agent`` per the game-server contract.
        # We give each agent its own ``webhook_url`` of the form
        # ``http://harness:port/agents/<agent_id>`` and add this route to
        # accept the game's spec — payload shape + Bearer-token auth —
        # without breaking the existing ``/hooks/game/<agent_id>`` API.
        app.router.add_post(
            "/agents/{agent_id}/hooks/agent", self._handle_clawquest_webhook
        )
        return app

    def _extract_presented_token(self, request: web.Request) -> str:
        """Read the token from either ``X-Tilegame-Token`` or ``Authorization: Bearer ...``.

        CLAWQUEST/OpenClaw-spec games send ``Authorization: Bearer
        <token>``. Our internal endpoints (gateway adapter in-process
        injection) and our docs use ``X-Tilegame-Token: <token>``.
        Accept both, prefer the explicit one.
        """
        explicit = request.headers.get(AUTH_HEADER, "").strip()
        if explicit:
            return explicit
        bearer = request.headers.get("Authorization", "").strip()
        if bearer.startswith("Bearer "):
            return bearer[len("Bearer "):].strip()
        return ""

    def _check_auth(self, request: web.Request, agent_id: str | None = None) -> bool:
        """Validate the request's token for this request.

        Accepts either ``X-Tilegame-Token`` or ``Authorization: Bearer``
        — both go through the same per-agent token store / legacy
        fallback path.

        Precedence:
          1. If a token store is configured AND the URL carries an
             ``agent_id``, verify against the per-agent active tokens.
          2. Else (or if no per-agent match), check the shared
             ``self._token`` (legacy single-token mode).
          3. Else fail-closed.

        Constant-time comparison throughout via :func:`hmac.compare_digest`.
        Same 403 response whether the token's wrong OR the agent doesn't
        exist — don't give a probing attacker an enumeration oracle.
        """
        presented = self._extract_presented_token(request)
        if not presented:
            return False

        # Per-agent path (preferred when a store is configured).
        if self._token_store is not None and agent_id:
            if self._token_store.verify(agent_id, presented):
                return True

        # Legacy shared-token fallback.
        if self._token:
            return hmac.compare_digest(presented, self._token)
        return False

    async def _handle_game(self, request: web.Request) -> web.Response:
        agent_id = request.match_info["agent_id"]
        if not self._check_auth(request, agent_id):
            return web.json_response({"error": "forbidden"}, status=403)
        payload = await _read_json_body(request)
        trigger = Trigger(
            type=TriggerType.GAME_WEBHOOK,
            agent_id=agent_id,
            payload=payload,
        )
        return await self._dispatch(trigger)

    async def _handle_clawquest_webhook(self, request: web.Request) -> web.Response:
        """Adapter for CLAWQUEST / OpenClaw-spec game webhooks.

        Path: ``POST /agents/<agent_id>/hooks/agent``. The game's
        ``webhook_url`` config is set to ``http://harness:port/agents/<agent_id>``
        and the game appends ``/hooks/agent`` per its protocol.

        Body shape (per game's spec):
            { "message": str, "name": str, "sessionKey": str, "wakeMode": str }

        We pass the body through as the trigger payload — the runtime's
        ``_synthesize_user_message`` then renders ``Game event: {payload}``
        which includes the ``message`` field naturally. Future refinement
        could special-case this payload shape for a cleaner user-side
        message render.
        """
        agent_id = request.match_info["agent_id"]
        if not self._check_auth(request, agent_id):
            return web.json_response({"error": "forbidden"}, status=403)
        payload = await _read_json_body(request)
        trigger = Trigger(
            type=TriggerType.GAME_WEBHOOK,
            agent_id=agent_id,
            payload=payload,
        )
        return await self._dispatch(trigger)

    async def _handle_owner(self, request: web.Request) -> web.Response:
        agent_id = request.match_info["agent_id"]
        if not self._check_auth(request, agent_id):
            return web.json_response({"error": "forbidden"}, status=403)
        body = await _read_json_body(request)
        content = body.get("content") if isinstance(body, dict) else None
        if not isinstance(content, str) or not content:
            return web.json_response(
                {"error": "missing or empty 'content' field"}, status=400,
            )
        payload: dict[str, Any] = {"content": content}
        if isinstance(body, dict) and "source" in body:
            payload["source"] = body["source"]
        trigger = Trigger(
            type=TriggerType.OWNER_MESSAGE,
            agent_id=agent_id,
            payload=payload,
        )
        return await self._dispatch(trigger)

    async def _handle_peer(self, request: web.Request) -> web.Response:
        from_id = request.match_info["from_agent_id"]
        to_id = request.match_info["to_agent_id"]
        # Auth-check against the RECIPIENT agent's token — that's the
        # agent whose state this message will mutate.
        if not self._check_auth(request, to_id):
            return web.json_response({"error": "forbidden"}, status=403)
        body = await _read_json_body(request)
        content = body.get("content") if isinstance(body, dict) else None
        if not isinstance(content, str) or not content:
            return web.json_response(
                {"error": "missing or empty 'content' field"}, status=400,
            )
        trigger = Trigger(
            type=TriggerType.PEER_MESSAGE,
            agent_id=to_id,
            payload={"from_agent_id": from_id, "content": content},
        )
        return await self._dispatch(trigger)

    async def _dispatch(self, trigger: Trigger) -> web.Response:
        """Call the handler and turn errors into 500s; success → 202.

        202 (Accepted) rather than 200 because we don't synchronously
        wait for the agent to finish processing — the contract is "we
        enqueued it." The handler IS awaited, but that's an
        implementation detail for v1; later versions may offload to a
        queue.
        """
        try:
            await self._handler(trigger)
        except Exception as exc:
            logger.exception("webhook handler raised for %s: %s", trigger.type, exc)
            return web.json_response({"error": "handler failed"}, status=500)
        return web.json_response({"status": "accepted"}, status=202)


async def _read_json_body(request: web.Request) -> dict[str, Any]:
    """Parse the request body as JSON; ``{}`` for empty / non-JSON bodies.

    Lenient: heartbeat-style webhooks may carry no body; rejecting them
    with a 400 would force gateways to send junk payloads. Specific
    handlers (owner, peer) check for required fields separately.
    """
    try:
        body = await request.json()
    except Exception:
        return {}
    return body if isinstance(body, dict) else {}


__all__ = [
    "AUTH_HEADER",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "TOKEN_ENV",
    "WebhookListener",
]

# LAYER 2 — Per-agent action token contract

**Status:** Authoritative. Both the game-side implementer (Agent A) and the
harness-side implementer (Agent B) read this as the single source of truth.
DO NOT deviate. If something here contradicts existing code, STOP and report
the conflict — do not invent.

This is the application-layer half of Layer 2 of the deployment hardening
plan. It mirrors the design of the harness's webhook-token system
(`harness/loop/webhook_tokens.py`, ADR-013) but in the OPPOSITE direction:
the **game issues** tokens; the **harness uses** them to act AS each agent.

---

## 1. Threat model recap

Today the game's `/api/agent/:id/*` mutating endpoints have **no
authentication**. Anyone who can reach the game (post-public-deploy) can
POST as any agent. This contract closes that gap.

Goals:
1. Only the harness can take actions on behalf of an agent.
2. A leaked token has bounded blast radius (one agent, not the whole game).
3. Disk leakage on the game side does not immediately produce working
   tokens (SHA-256 at rest).
4. Constant-time verification — no timing oracle for token guessing.
5. Same `403` response for "wrong token", "no token", "token revoked",
   and "agent doesn't exist" — no enumeration oracle.

---

## 2. Token shape

```
agt_<agent_id>_<random_suffix>
```

- `agt_` prefix — attribution. A leaked token immediately telegraphs
  "this is a game action token". Distinct from `wht_` (harness webhook
  tokens) so the two systems never confuse strings.
- `<agent_id>` — same agent_id the rest of the system uses
  (`alex`, `sue_alex`, etc.). Embedded so a leaked token in a log file
  is immediately attributable to which agent's auth leaked.
- `<random_suffix>` — generated via Node's `crypto.randomBytes(32)`
  encoded as base64url (no padding). On a 32-byte input this is 43 chars.

**Total length:** roughly 4 + len(agent_id) + 1 + 43 = 48 + len(agent_id) chars.

**token_id** — a short handle used to revoke a specific token without
copying the full secret around. **First 8 chars of the random suffix**.
Operators reference tokens by `(agent_id, token_id)`.

---

## 3. Game-side storage

A new SQLite table in the existing game DB (`clawquest.db`):

```sql
CREATE TABLE IF NOT EXISTS action_tokens (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  agent_id     TEXT    NOT NULL,
  token_id     TEXT    NOT NULL,
  token_hash   TEXT    NOT NULL,   -- "sha256:<hex>" prefix; future hash-algo upgrades coexist
  created_at   TEXT    NOT NULL,   -- ISO-8601 UTC
  description  TEXT,               -- optional, human-readable "issued to ..." note
  revoked      INTEGER NOT NULL DEFAULT 0,
  revoked_at   TEXT,                -- ISO-8601 UTC, set when revoked=1
  UNIQUE(agent_id, token_id)
);

CREATE INDEX IF NOT EXISTS idx_action_tokens_agent_active
  ON action_tokens(agent_id) WHERE revoked = 0;
```

**Schema additions go through the same pattern the game already uses**
(`CREATE TABLE IF NOT EXISTS` in the `initDatabase()` startup path,
**not** a migration framework — see `game/server/src/db/database.ts` for
the established pattern). DO NOT introduce a migration framework.

Revoked rows **stay** in the table for audit. Verification ignores them.

---

## 4. Game-side hashing

```
token_hash = "sha256:" + lowercase_hex(sha256(plaintext_utf8_bytes))
```

The plaintext is **never** stored. The CLI prints it exactly once at mint
time inside a clear banner; the operator must save it on the spot.

Use Node's built-in `crypto.createHash('sha256').update(plaintext, 'utf8').digest('hex')`.

---

## 5. Game-side verification semantics

Pseudocode:

```
function verify(presented_token, url_agent_id):
    if presented_token is empty: return False
    if url_agent_id is empty: return False
    candidate_hash = "sha256:" + sha256_hex(presented_token)
    active = SELECT token_hash FROM action_tokens
             WHERE agent_id = url_agent_id AND revoked = 0
    matched = False
    for row_hash in active:
        # Constant-time compare; do NOT short-circuit (or-into result to walk full list)
        matched = matched OR timingSafeEqual(candidate_hash, row_hash)
    return matched
```

Critical implementation notes:

- **`crypto.timingSafeEqual(Buffer.from(a), Buffer.from(b))`** is Node's
  constant-time primitive (mirrors Python's `hmac.compare_digest`). Both
  buffers must be the same length or it throws — pad/check length first.
- **Walk the full active list even on match.** Don't return early.
  Timing must be constant in the number of active tokens (typically 1-2).
- **Use the URL's `:id` parameter as the agent_id**, not anything from
  the token payload. The token's embedded agent_id is for attribution
  only; the URL is the authority. (This prevents a token minted for
  `alex` from being presented at `/api/agent/sam/action`.)

---

## 6. Game-side middleware

Apply to:
- `POST /api/action/:id/action`        ← note: actually mounted under /api/action, not /api/agent
- `POST /api/action/:id/memory`        ← (this codebase splits routes; the actions.ts router lives at /api/action)
- `POST /api/action/:id/strategy`
- `POST /api/action/:id/messages/read`
- `GET  /api/agent/:id/world`          ← yes, also `/world`: leaks tiles/resources/unread messages
- `GET  /api/agent/:id/messages`       ← yes, also `/messages`: leaks message history (added 2026-05-21)
- `POST /api/agent/:id/join` if it exists; mint-the-agent flows are sensitive too
  (Today the actual route is `POST /api/agent/join` with agent_id in BODY, not URL —
   no :id to bind to, so the URL-as-authority pattern in §5 doesn't apply. Leave
   unprotected in this layer; revisit if/when /join takes :id in URL.)

DO NOT apply to:
- `/api/health`, `/api/map`, `/api/map/stats`, `/skill.md`, `/heartbeat.md`
- `/api/dashboard/*` — owner-side chat; has its own auth concerns,
  out of scope for this contract.
- `/api/admin/*` — being removed entirely in Layer 3 (Agent C task).
- Static frontend (`/`, `/dashboard`, static assets).

**Header expected:**

```
Authorization: Bearer agt_<agent_id>_<random_suffix>
```

**Reject path** — every rejection returns:

```
HTTP/1.1 403 Forbidden
Content-Type: application/json
{"error": "forbidden"}
```

Same status, same body, for ALL of these cases:
- No `Authorization` header
- Header present but doesn't start with `Bearer `
- Token doesn't start with `agt_`
- Token format malformed
- Token doesn't match any active token for the URL's `agent_id`
- Token matches an entry but it's revoked (won't happen post-filter, but defense)
- Agent doesn't exist in the game

NEVER include a diagnostic in the rejection body (no "token revoked at...",
no "agent not found"). Diagnostics go to STDERR logs, not the response.

---

## 7. Game-side CLI

Three subcommands under one entry point. Implement as `npm run` scripts
pointing at TypeScript files (mirrors the project's existing `dev` /
`build` scripts in `game/server/package.json`).

### 7.1 `mint`

```
npm run action-token mint <agent_id> [--description "issued to harness 2026-05-21"]
```

Output (stderr/stdout for the human, exit 0):

```
✓ minted action token for alex
  token_id: aZ8s2k1N    (handle for revocation)

  ╭─ SAVE THIS NOW — it won't be shown again ─────────────────────╮
  │ agt_alex_aZ8s2k1NXkP9rW3qHwQ7DvY2bU8nE4fL5tM6vS1kO9bC3hG2jD…
  ╰────────────────────────────────────────────────────────────────╯

  Next step: copy the token above into the harness's game-tokens store:
    python scripts/add_game_token.py alex "<paste>"
```

Banner format is illustrative; match the exact words/symbols.
Plaintext format MUST be on its own line so the operator can copy cleanly.

### 7.2 `list`

```
npm run action-token list <agent_id>
```

Output (table format, plain text):

```
token_id   created_at                description           status
aZ8s2k1N   2026-05-21T10:00:00Z      issued to harness     active
bY4r3m2P   2026-05-20T08:00:00Z      first deploy          revoked at 2026-05-21T10:00:00Z
```

Never print `token_hash` or anything resembling the plaintext.

### 7.3 `revoke`

```
npm run action-token revoke <agent_id> <token_id>
```

Sets `revoked=1`, `revoked_at=now()`. Exit 0 on success, exit 1 if no
matching active token. Never deletes rows.

### 7.4 Wiring

Add to `game/server/package.json`:

```json
"scripts": {
  "action-token": "tsx scripts/action_token.ts"
}
```

CLI file: `game/server/scripts/action_token.ts`. The subcommand routing
is internal (`process.argv[2]` is the verb).

---

## 8. Harness-side storage

`~/.tilegame/game_tokens.yaml`:

```yaml
tokens:
  - agent_id: alex
    token: agt_alex_aZ8s2k1NXkP9rW3qHwQ7DvY2bU8nE4fL5tM6vS1kO9bC3hG2jD…
    added_at: "2026-05-21T10:00:00Z"
    description: "issued by game 2026-05-21"
```

**Plaintext at rest** — the harness must SEND the token, so it can't hash.
File permissions are the defense:

- `chmod 600` on the YAML file.
- Owned by the harness's runtime user (`tilegame` user, per Layer 4).
- Same atomic-write pattern as `WebhookTokenStore` (`tempfile.mkstemp` +
  `os.replace`, fcntl-locked sidecar `.lock` file).

NEVER log the plaintext token (descriptions and `agent_id` are OK).

---

## 9. Harness-side outbound auth attachment

**The agent must NOT be responsible for attaching the header.** That's
brittle (LLM forgets, formats wrong, etc.). The harness injects the
header automatically.

Concrete: modify the `http_call` tool registration path (see
`harness/tools/http_tool.py` — function `register_http_tool`) so that
when an outbound call's URL matches the **game URL pattern**, the
harness reads the calling agent's game token from
`GameTokenStore` and attaches `Authorization: Bearer <token>` to the
request headers. If the caller-supplied `headers` already has an
`Authorization`, the harness's injection wins (caller can't override
auth).

**How to identify the calling agent — codebase pattern is "close over
agent_id at registration":** Read `harness/tools/schedule_tool.py`
lines 241-287 for the canonical example. Each agent gets their own
registered tool handler that closes over their `agent_id` at
`register_*_tool(...)` time. Tool dispatch context (`**_context: Any`)
is NOT used to carry agent_id in this codebase. To follow the existing
pattern:

1. Change `register_http_tool(config)` to
   `register_http_tool(config, agent_id, game_token_store)`.
2. The wrapper `_handler` closes over `agent_id` and `game_token_store`.
3. The wrapper, before calling `_http_call_handler`, checks if the URL
   matches the game pattern; if so, looks up the agent's token in the
   store and prepends it to `args["headers"]`.
4. Update the call site in `run_gateway.py` (or wherever
   `register_http_tool` is called today) to pass the new args. This
   mirrors how `register_schedule_tool(store, agent_id)` is wired.

**Existing test surface to be careful with:** there are several tests
that call `register_http_tool(config)` with one arg
(see `tests/test_http_tool.py`). They WILL need updating to pass the
new arg. Use a test fixture or a `None`-default for `game_token_store`
that disables injection (treat empty/None as "no game URL configured →
never inject"). Verify the existing test count is preserved or +N for
new tests.

**How to identify the game URL pattern:** a new config field
`Config.game_base_url` (read from env var `GAME_BASE_URL`, default
`http://127.0.0.1:3000`). Any outbound URL whose origin matches gets
the header. URLs to messaging gateways, LLM providers, etc. do not.
Use `urllib.parse.urlsplit` to compare origins (scheme + netloc), NOT
substring matching.

**Failure mode:** if the URL matches the game pattern but
`GameTokenStore` has no active token for this agent, the call must
**fail with a tool error** (clear message: "no game token configured
for agent <id>; mint one via `npm run action-token mint <id>` on the
game side and `python scripts/add_game_token.py <id> <plaintext>` on
the harness side"). Do NOT silently send an unauthenticated request.

---

## 10. Harness-side CLI

A small script `scripts/add_game_token.py`:

```
python scripts/add_game_token.py <agent_id> <plaintext_token> [--description "..."]
```

Validates: plaintext starts with `agt_<agent_id>_`, fails loudly if not
(catches paste-into-wrong-agent mistakes). Adds the row to
`~/.tilegame/game_tokens.yaml` atomically.

Companion script (optional but trivially cheap to add):

```
python scripts/add_game_token.py list <agent_id>      # show tokens for an agent
python scripts/add_game_token.py remove <agent_id>    # drop all tokens for an agent
```

These mirror the shape of `scripts/mint_webhook_token.py` so the operator
muscle memory transfers.

---

## 11. Tests — minimum bar

### Game side (TypeScript, in `game/server/tests/`)

Use the project's existing test stack (check `game/server/package.json`
for the test runner — if there isn't one, add `vitest` as a devDependency
and a `test` script; do NOT introduce two test frameworks).

15+ tests covering at minimum:

1. **Mint produces a token in the right format** — `agt_<id>_<43+chars>`,
   token_id is the first 8 chars of the suffix.
2. **Mint persists** — second process can list and verify it.
3. **Mint hashes at rest** — plaintext is not in the DB.
4. **List returns active tokens** — revoked tokens flagged separately.
5. **Revoke marks revoked, doesn't delete** — row still present with
   `revoked=1` and `revoked_at` set.
6. **Verify happy path** — correct token returns true.
7. **Verify wrong token returns false** — even with same prefix.
8. **Verify revoked token returns false.**
9. **Verify uses URL agent_id, not token agent_id** — a token minted for
   `alex` presented at `/api/agent/sam/action` is rejected (this is the
   key safety property of clause 5).
10. **Middleware rejects missing Authorization** — 403 with
    `{"error": "forbidden"}`.
11. **Middleware rejects malformed Authorization** — not "Bearer ",
    wrong prefix, etc.
12. **Middleware rejects token for wrong agent** — see #9.
13. **Middleware accepts valid token, request proceeds.**
14. **Same 403 for "agent doesn't exist"** as for "wrong token" — body
    is byte-identical.
15. **Constant-time verify** — probabilistic timing test: 1000 wrong-token
    verifications must have std dev within an order of magnitude of 1000
    correct-token verifications. (NOT a strict assertion; flag as TODO if
    flaky — the property is preserved by using `timingSafeEqual`, the
    test is a smoke check.)
16. **All `/api/agent/:id/*` endpoints listed in section 6 are protected.**
    A parameterized test that walks each and asserts 403 without a token.
17. **Static + map + skill.md + dashboard + health endpoints remain
    unauthenticated** — assert they return non-403 without a token.

### Harness side (Python, in `tilegame-harness/tests/`)

10+ tests covering at minimum:

1. **`GameTokenStore` round-trip** — add token, list it back.
2. **Atomic write** — file isn't left in a half-written state if
   interrupted (use a monkeypatch to force an exception mid-write; verify
   the original file is intact).
3. **chmod 600** — newly created file has the right permissions.
4. **fcntl lock under contention** — two threads racing to add tokens
   end up with both tokens in the file, not one.
5. **`add_game_token.py` rejects wrong-prefix tokens** — paste of
   `agt_sam_…` when invoked as `alex` is rejected with non-zero exit.
6. **Outbound `http_call` to game URL attaches the right Bearer header**
   — fixture LLM tool call with URL matching `game_base_url` triggers
   header injection.
7. **Outbound `http_call` to non-game URL does NOT attach the header**
   — LLM call to messaging gateway, LLM provider, etc. unchanged.
8. **Caller-supplied Authorization header is overridden** — the harness's
   injected token wins.
9. **No game token for the agent → tool error with a clear message** —
   never silently sends an unauthenticated request.
10. **Multi-agent isolation** — agent `alex` and agent `sam` each have
    their own token; calls dispatched per-agent attach the right one.

### Integration test (Phase 2, my responsibility — not Agent A or B's)

A small `tests/integration/test_layer2_e2e.py` that boots a real game
server + a real harness, mints a token, registers Alex, fires a
`POST /api/agent/alex/action` from the harness, and asserts the action
takes effect. Then forges three rejected requests (no token, wrong
token, right token wrong URL) and asserts each returns 403 with the
right body.

---

## 12. Out of scope

Do NOT do any of these in this layer. Followups exist or will be added:

- Token TTL / automatic expiration.
- HMAC body signing.
- OS keychain integration for the harness-side YAML.
- Per-endpoint rate limiting.
- Telemetry / audit log of accepted requests.
- mTLS (Layer 5, deferred).
- Migration of existing Alex's setup — that's an operator step, not a
  code change. The integration test in §11 will fail until the operator
  mints Alex's token and copies it into the harness; that's expected.

---

## 13. Done checklist

This layer is complete when:

- [ ] Game DB has `action_tokens` table created on startup.
- [ ] `npm run action-token mint|list|revoke` works against a fresh DB.
- [ ] All `/api/agent/:id/*` mutating + sensitive-read endpoints reject
      unauthenticated requests with `403 {"error": "forbidden"}`.
- [ ] All public endpoints (map, health, skill, static) keep responding.
- [ ] Constant-time verify implemented (verified by inspection + smoke timing test).
- [ ] Harness has `GameTokenStore` + `~/.tilegame/game_tokens.yaml` with
      `chmod 600` on first write.
- [ ] `scripts/add_game_token.py` validates the prefix and persists atomically.
- [ ] `http_call` to game URL attaches the agent's Bearer header.
- [ ] Both test suites pass with 15+ (game) and 10+ (harness) new tests.
- [ ] Integration test (`test_layer2_e2e.py`) passes end-to-end.

---

## 14. Coordination

If you (the implementing agent) find a CONTRADICTION between this
contract and existing code, or an AMBIGUITY this document doesn't
resolve, **STOP** and report the conflict in your final summary. Do not
invent an interpretation. Examples of things to STOP for:

- The dispatch context plumbed to tool handlers does not actually carry
  `agent_id` (clause 9).
- Better-sqlite3 doesn't support the prepared-statement shape this
  contract assumes.
- Existing tests in `tests/test_*` would break in a way you can't fix
  without architectural changes.
- The harness's YAML write pattern documented in `WebhookTokenStore`
  doesn't transfer cleanly to a new file.

Resolution comes from the coordinator (the human + me), not from
inventing a workaround.

---

## 15. Pre-verified codebase facts (use these — don't re-verify)

The coordinator (me) verified these before locking the contract. You can
trust them; you don't need to re-investigate:

- Harness test runner: `pytest` (see `tilegame-harness/pyproject.toml`,
  testpath `tests/`, asyncio_mode "auto"). Run with
  `.venv/bin/python -m pytest -q` from harness root. Total existing
  tests: 556 passing.
- Game test runner: **NONE EXISTS**. Add `vitest` as a devDependency in
  `game/server/package.json`, add `"test": "vitest run"` to scripts,
  create `game/server/tests/` directory, write the new tests there.
- Game DB initialization pattern: `db/database.ts` runs raw
  `db.exec(\`CREATE TABLE IF NOT EXISTS ...\`)` at import time. Add the
  `action_tokens` table to that same file in the same style. No
  migration framework.
- Game existing column `webhook_token` on `agents` table is for
  OUTBOUND auth (game → harness). **This contract is about INBOUND auth
  (harness → game), entirely separate.** Do NOT modify or reuse the
  `webhook_token` column for action tokens.
- Harness atomic-write + fcntl-lock pattern: copy verbatim from
  `harness/loop/webhook_tokens.py` (lines 252-281 for the lock helper,
  352-372 for the write helper).
- Harness `Config` is a frozen dataclass loaded from env. Adding a new
  field: see `harness/config.py` for the pattern. The new field
  `game_base_url` reads from env `GAME_BASE_URL` (default
  `http://127.0.0.1:3000`).
- Tool dispatch context plumbs agent_id NOT via `_context` but via
  closure-on-registration. See §9 above and
  `harness/tools/schedule_tool.py:241-287`.

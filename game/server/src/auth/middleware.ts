// =============================================================================
// LAYER 2: Express middleware for action-token verification
// =============================================================================
//
// Implements contract §6: protect `/api/agent/:id/*` mutating + sensitive
// reads (`/world`) and the mutating endpoints in `actions.ts` (`/:id/action`,
// `/:id/memory`, `/:id/strategy`, `/:id/messages/read`).
//
// Reject path uses ONE response for all failure modes (contract §6):
//
//     HTTP/1.1 403 Forbidden
//     Content-Type: application/json
//     {"error": "forbidden"}
//
// No diagnostic strings leak: not "agent not found", not "token revoked",
// not "missing header". All diagnostics go to STDERR for the operator.

import type { Request, Response, NextFunction } from 'express';
import type { Database as DatabaseType } from 'better-sqlite3';
import { ActionTokenStore } from './action_tokens.js';

// -----------------------------------------------------------------------------
// Constants
// -----------------------------------------------------------------------------

const BEARER_PREFIX = 'Bearer ';
const TOKEN_PREFIX = 'agt_';

// Single canonical reject body. Tests assert this is byte-identical
// for every failure case (contract §6, §11.1 test 14).
export const FORBIDDEN_BODY = { error: 'forbidden' };

// -----------------------------------------------------------------------------
// Pure helpers
// -----------------------------------------------------------------------------

/**
 * Extract the bearer token from an `Authorization` header.
 * Returns null if the header is missing, malformed, or doesn't start with
 * `Bearer ` followed by a token starting with `agt_`.
 */
export function extractBearerToken(authHeader: string | undefined): string | null {
  if (!authHeader || typeof authHeader !== 'string') return null;
  if (!authHeader.startsWith(BEARER_PREFIX)) return null;
  const token = authHeader.slice(BEARER_PREFIX.length);
  if (!token.startsWith(TOKEN_PREFIX)) return null;
  return token;
}

/** True iff an agent row exists for this id. */
function agentExists(db: DatabaseType, agent_id: string): boolean {
  const row = db.prepare('SELECT 1 FROM agents WHERE id = ?').get(agent_id);
  return row !== undefined;
}

/**
 * Send the canonical 403 + log the (non-leaking) reason to STDERR.
 * `reason` is for the operator; it MUST NOT appear in the response.
 */
function reject(res: Response, reason: string, agent_id?: string): void {
  // Logging style mirrors existing project logs (e.g.
  // `console.error('Error creating agent:', error)` in routes/agent.ts:198).
  console.error(`[auth] reject: ${reason}${agent_id ? ` agent=${agent_id}` : ''}`);
  res.status(403).json(FORBIDDEN_BODY);
}

// -----------------------------------------------------------------------------
// Middleware factory
// -----------------------------------------------------------------------------

/**
 * Build the action-token middleware bound to a specific DB + token store.
 *
 * The DB is needed for the agent-existence check (so that "agent doesn't
 * exist" returns the same 403 as "wrong token", per contract §6).
 *
 * The middleware reads `req.params.id` — this is the URL-authoritative
 * agent_id used by `verify()` (contract §5).
 */
export function makeActionTokenMiddleware(
  db: DatabaseType,
  store: ActionTokenStore,
) {
  return function actionTokenMiddleware(
    req: Request,
    res: Response,
    next: NextFunction,
  ): void {
    // Express 5 types `req.params.id` as `string | string[]`; we only
    // want a single string.
    const rawId = req.params.id;
    const url_agent_id = typeof rawId === 'string' ? rawId : '';
    if (!url_agent_id) {
      reject(res, 'missing url :id parameter');
      return;
    }

    // Agent must exist — but the rejection looks the same as a bad token.
    if (!agentExists(db, url_agent_id)) {
      reject(res, 'unknown agent', url_agent_id);
      return;
    }

    // Node's IncomingHttpHeaders types `authorization` as
    // `string | undefined`; the express @types add `| string[]` for
    // multi-valued headers. Coerce to a string before parsing.
    const rawAuth = req.headers.authorization;
    const authHeader = typeof rawAuth === 'string' ? rawAuth : undefined;

    const presented = extractBearerToken(authHeader);
    if (presented === null) {
      reject(res, 'missing or malformed Authorization header', url_agent_id);
      return;
    }

    if (!store.verify(presented, url_agent_id)) {
      reject(res, 'token verification failed', url_agent_id);
      return;
    }

    next();
  };
}

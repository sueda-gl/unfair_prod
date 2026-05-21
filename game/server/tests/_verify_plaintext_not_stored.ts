// Operator verification script — NOT a test. Run via tsx to confirm by
// hand that minted tokens are stored only as hashes. Run with:
//
//   cd "<game/server>" && npx tsx tests/_verify_plaintext_not_stored.ts
//
// Prints:
//   1. The plaintext minted (so you can grep for it below).
//   2. The full contents of the action_tokens table (no plaintext should
//      appear anywhere).
//   3. A grep result confirming the plaintext IS NOT in the table dump.

import Database from 'better-sqlite3';
import { ActionTokenStore } from '../src/auth/action_tokens.js';

const db = new Database(':memory:');
db.exec(`
  CREATE TABLE action_tokens (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id     TEXT    NOT NULL,
    token_id     TEXT    NOT NULL,
    token_hash   TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    description  TEXT,
    revoked      INTEGER NOT NULL DEFAULT 0,
    revoked_at   TEXT,
    UNIQUE(agent_id, token_id)
  )
`);

const store = new ActionTokenStore(db);
const { plaintext, token } = store.mint('alex', 'verification mint');

console.log('=== Plaintext minted (NOT stored in DB) ===');
console.log(plaintext);
console.log();

console.log('=== action_tokens table contents ===');
const rows = db.prepare('SELECT * FROM action_tokens').all();
for (const row of rows) {
  console.log(JSON.stringify(row, null, 2));
}
console.log();

console.log('=== Plaintext absent from table dump? ===');
const dump = JSON.stringify(rows);
const contained = dump.includes(plaintext);
console.log(`contains plaintext? ${contained}`);
if (contained) {
  console.error('FAIL: plaintext leaked into DB row');
  process.exit(2);
} else {
  console.log('OK: plaintext is NOT in any column.');
}

console.log();
console.log('=== Random suffix beyond token_id absent? ===');
const suffix = plaintext.slice('agt_alex_'.length);
const restOfSuffix = suffix.slice(8);
console.log(`token_id (visible in DB):   ${token.token_id}`);
console.log(`restOfSuffix (must NOT be in DB): ${restOfSuffix.slice(0, 12)}...`);
console.log(`restOfSuffix appears in dump? ${dump.includes(restOfSuffix)}`);

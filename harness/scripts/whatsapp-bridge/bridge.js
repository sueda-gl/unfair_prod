#!/usr/bin/env node
/**
 * tilegame-harness WhatsApp Bridge — multi-account variant.
 *
 * Refactored from hermes-agent/scripts/whatsapp-bridge/bridge.js (single-
 * account, single sock global). Each account here gets its own Baileys
 * socket + auth-state directory + inbound message queue. One Node process
 * holds N sockets behind one HTTP port.
 *
 * Per-account endpoints (mounted by accountId):
 *   GET  /accounts/<id>/messages   - Long-poll for new incoming messages
 *   POST /accounts/<id>/send       - Send a message { chatId, message, replyTo? }
 *   POST /accounts/<id>/typing     - Send typing indicator { chatId }
 *   GET  /accounts/<id>/chat/<cid> - Get chat info
 *
 * Global endpoint:
 *   GET  /health                   - Returns per-account connection status
 *
 * Usage:
 *   node bridge.js --port 3001 --accounts-config /tmp/accounts.json
 *   node bridge.js --pair-only --account-id alex --session ~/.tilegame/whatsapp/sessions/alex
 */

import { makeWASocket, useMultiFileAuthState, DisconnectReason, fetchLatestBaileysVersion } from '@whiskeysockets/baileys';
import express from 'express';
import { Boom } from '@hapi/boom';
import pino from 'pino';
import path from 'path';
import { mkdirSync, readFileSync, existsSync } from 'fs';
import qrcode from 'qrcode-terminal';
import { matchesAllowedUser, parseAllowedUsers } from './allowlist.js';

// --------------------------------------------------------------------- //
// CLI args
// --------------------------------------------------------------------- //
const args = process.argv.slice(2);
function getArg(name, defaultVal) {
  const idx = args.indexOf(`--${name}`);
  return idx !== -1 && args[idx + 1] ? args[idx + 1] : defaultVal;
}

const WHATSAPP_DEBUG =
  typeof process !== 'undefined' &&
  process.env &&
  typeof process.env.WHATSAPP_DEBUG === 'string' &&
  ['1', 'true', 'yes', 'on'].includes(process.env.WHATSAPP_DEBUG.toLowerCase());

const PORT = parseInt(getArg('port', '3001'), 10);
const ACCOUNTS_CONFIG_PATH = getArg('accounts-config', '');
const PAIR_ONLY = args.includes('--pair-only');
const PAIR_ACCOUNT_ID = getArg('account-id', '');
const PAIR_SESSION = getArg('session', '');
const WHATSAPP_MODE = getArg('mode', process.env.WHATSAPP_MODE || 'self-chat'); // "bot" or "self-chat"
const ALLOWED_USERS = parseAllowedUsers(process.env.WHATSAPP_ALLOWED_USERS || '');
const DEFAULT_REPLY_PREFIX = '⚕ *tilegame agent*\n────────────\n';
const REPLY_PREFIX = process.env.WHATSAPP_REPLY_PREFIX === undefined
  ? DEFAULT_REPLY_PREFIX
  : process.env.WHATSAPP_REPLY_PREFIX.replace(/\\n/g, '\n');
const MAX_MESSAGE_LENGTH = parseInt(process.env.WHATSAPP_MAX_MESSAGE_LENGTH || '4096', 10);
const CHUNK_DELAY_MS = parseInt(process.env.WHATSAPP_CHUNK_DELAY_MS || '300', 10);
const SEND_TIMEOUT_MS = parseInt(process.env.WHATSAPP_SEND_TIMEOUT_MS || '60000', 10);
const MAX_QUEUE_SIZE = 100;
const MAX_RECENT_IDS = 50;

// --------------------------------------------------------------------- //
// Utilities — vendored verbatim in shape from hermes bridge.js
// --------------------------------------------------------------------- //
function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function formatOutgoingMessage(message) {
  // In bot mode, messages come from a different number so the prefix is
  // redundant — the sender identity is already clear. Only prepend in
  // self-chat mode where bot and user share the same number.
  if (WHATSAPP_MODE !== 'self-chat') return message;
  return REPLY_PREFIX ? `${REPLY_PREFIX}${message}` : message;
}

function splitLongMessage(message, maxLength = MAX_MESSAGE_LENGTH) {
  const text = String(message || '');
  if (!text) return [];
  if (!Number.isFinite(maxLength) || maxLength < 1 || text.length <= maxLength) {
    return [text];
  }

  const chunks = [];
  let remaining = text;
  while (remaining.length > maxLength) {
    let splitAt = remaining.lastIndexOf('\n', maxLength);
    if (splitAt < Math.floor(maxLength / 2)) {
      splitAt = remaining.lastIndexOf(' ', maxLength);
    }
    if (splitAt < 1) splitAt = maxLength;

    chunks.push(remaining.slice(0, splitAt).trimEnd());
    remaining = remaining.slice(splitAt).trimStart();
  }
  if (remaining) chunks.push(remaining);
  return chunks;
}

function normalizeWhatsAppId(value) {
  if (!value) return '';
  return String(value).replace(':', '@');
}

function getMessageContent(msg) {
  const content = msg?.message || {};
  if (content.ephemeralMessage?.message) return content.ephemeralMessage.message;
  if (content.viewOnceMessage?.message) return content.viewOnceMessage.message;
  if (content.viewOnceMessageV2?.message) return content.viewOnceMessageV2.message;
  if (content.documentWithCaptionMessage?.message) return content.documentWithCaptionMessage.message;
  if (content.templateMessage?.hydratedTemplate) return content.templateMessage.hydratedTemplate;
  if (content.buttonsMessage) return content.buttonsMessage;
  if (content.listMessage) return content.listMessage;
  return content;
}

function getContextInfo(messageContent) {
  if (!messageContent || typeof messageContent !== 'object') return {};
  for (const value of Object.values(messageContent)) {
    if (value && typeof value === 'object' && value.contextInfo) {
      return value.contextInfo;
    }
  }
  return {};
}

const logger = pino({ level: 'warn' });

// --------------------------------------------------------------------- //
// Account record — one per Baileys socket.
// --------------------------------------------------------------------- //
/**
 * Per-account state. Each WhatsApp account gets its own:
 *  - sock           : the Baileys socket instance
 *  - sessionDir     : auth-state directory (creds + lid mappings live here)
 *  - state          : "disconnected" | "connecting" | "connected" | "logged_out" | "needs_pairing"
 *  - messageQueue   : inbound events not yet polled by the Python adapter
 *  - recentlySentIds: dedupe ids so the agent doesn't echo-back its own replies
 *  - reconnectTimer : guards a scheduled reconnect from being doubled up
 */
class Account {
  constructor(accountId, sessionDir) {
    this.accountId = accountId;
    this.sessionDir = sessionDir;
    this.sock = null;
    this.state = 'disconnected';
    this.messageQueue = [];
    this.recentlySentIds = new Set();
    this.reconnectTimer = null;
    this.lidToPhone = {};
  }
}

const accounts = new Map(); // accountId -> Account

function trackSentMessageId(account, sent) {
  if (sent?.key?.id) {
    account.recentlySentIds.add(sent.key.id);
    if (account.recentlySentIds.size > MAX_RECENT_IDS) {
      account.recentlySentIds.delete(account.recentlySentIds.values().next().value);
    }
  }
}

function sendWithTimeout(account, chatId, payload, timeoutMs = SEND_TIMEOUT_MS) {
  let timer;
  const timeoutPromise = new Promise((_, reject) => {
    timer = setTimeout(
      () => reject(new Error(`sendMessage timed out after ${timeoutMs / 1000}s`)),
      timeoutMs,
    );
  });
  return Promise.race([account.sock.sendMessage(chatId, payload), timeoutPromise])
    .finally(() => clearTimeout(timer));
}

// --------------------------------------------------------------------- //
// Per-account socket lifecycle
// --------------------------------------------------------------------- //
async function startSocketForAccount(account) {
  account.state = 'connecting';
  mkdirSync(account.sessionDir, { recursive: true });

  let authBundle;
  try {
    authBundle = await useMultiFileAuthState(account.sessionDir);
  } catch (err) {
    console.error(`[bridge:${account.accountId}] Failed to load auth state from ${account.sessionDir}: ${err.message}`);
    account.state = 'needs_pairing';
    return;
  }
  const { state, saveCreds } = authBundle;
  const { version } = await fetchLatestBaileysVersion();

  // Pre-pairing sanity: a never-paired session has no creds.json. We still
  // build the sock (so PAIR_ONLY can pair via QR) but tag the state so the
  // /health endpoint surfaces "needs_pairing" for non-pair-only callers.
  const credsPath = path.join(account.sessionDir, 'creds.json');
  const credsPresent = existsSync(credsPath);
  if (!credsPresent && !PAIR_ONLY) {
    console.warn(`[bridge:${account.accountId}] No creds.json at ${account.sessionDir} — account needs re-pairing. Skipping.`);
    account.state = 'needs_pairing';
    return;
  }

  account.sock = makeWASocket({
    version,
    auth: state,
    logger,
    printQRInTerminal: false,
    browser: ['tilegame agent', 'Chrome', '120.0'],
    syncFullHistory: false,
    markOnlineOnConnect: false,
    // Required for Baileys 7.x: without this, incoming messages that need
    // E2EE session re-establishment are silently dropped (msg.message === null).
    getMessage: async (_key) => ({ conversation: '' }),
  });

  account.sock.ev.on('creds.update', () => { saveCreds(); });

  account.sock.ev.on('connection.update', (update) => {
    const { connection, lastDisconnect, qr } = update;

    if (qr) {
      // QR is written to stderr so callers tee'ing stderr (the pair script
      // does this) see the code, while stdout can stay machine-readable.
      console.error(`\n[bridge:${account.accountId}] Scan this QR code with WhatsApp on your phone:\n`);
      qrcode.generate(qr, { small: true }, (text) => process.stderr.write(text + '\n'));
      console.error(`\n[bridge:${account.accountId}] Waiting for scan...\n`);
    }

    if (connection === 'close') {
      const reason = new Boom(lastDisconnect?.error)?.output?.statusCode;
      account.state = 'disconnected';

      if (reason === DisconnectReason.loggedOut) {
        console.error(`[bridge:${account.accountId}] Logged out. Delete session and re-pair.`);
        account.state = 'logged_out';
        // Don't auto-reconnect; the user has to re-scan the QR. But don't
        // crash the bridge — other accounts may still be connected.
        if (PAIR_ONLY) {
          process.exit(1);
        }
        return;
      }

      // Per-account reconnect — does NOT ripple to other accounts.
      const restartFast = reason === 515; // Baileys "restart requested" code (common after pairing).
      const delayMs = restartFast ? 1000 : 3000;
      console.error(`[bridge:${account.accountId}] Connection closed (reason: ${reason}). Reconnecting in ${delayMs / 1000}s...`);
      if (account.reconnectTimer) {
        clearTimeout(account.reconnectTimer);
      }
      account.reconnectTimer = setTimeout(() => {
        account.reconnectTimer = null;
        startSocketForAccount(account).catch((err) => {
          console.error(`[bridge:${account.accountId}] Reconnect failed: ${err.message}`);
        });
      }, delayMs);
    } else if (connection === 'open') {
      account.state = 'connected';
      console.error(`[bridge:${account.accountId}] WhatsApp connected`);
      if (PAIR_ONLY) {
        console.error(`[bridge:${account.accountId}] Pairing complete. Credentials saved.`);
        // Give Baileys a moment to flush creds, then exit cleanly.
        setTimeout(() => process.exit(0), 2000);
      }
    }
  });

  account.sock.ev.on('messages.upsert', async ({ messages, type }) => {
    // In self-chat mode, your own messages commonly arrive as 'append'
    // rather than 'notify'. Accept both and filter agent echo-backs below.
    if (type !== 'notify' && type !== 'append') return;

    const botIds = Array.from(new Set([
      normalizeWhatsAppId(account.sock.user?.id),
      normalizeWhatsAppId(account.sock.user?.lid),
    ].filter(Boolean)));

    for (const msg of messages) {
      if (!msg.message) continue;

      const chatId = msg.key.remoteJid;
      if (WHATSAPP_DEBUG) {
        try {
          console.log(JSON.stringify({
            event: 'upsert',
            account: account.accountId,
            type,
            fromMe: !!msg.key.fromMe,
            chatId,
            senderId: msg.key.participant || chatId,
            messageKeys: Object.keys(msg.message || {}),
          }));
        } catch {}
      }
      const senderId = msg.key.participant || chatId;
      const isGroup = chatId.endsWith('@g.us');
      const senderNumber = senderId.replace(/@.*/, '');

      // Drop group messages silently — DMs only in v1 (per role spec).
      // Self-chat-mode DMs survive because chatId there is the user's own
      // contact (not @g.us), so we never silently drop them here.
      if (isGroup) {
        if (WHATSAPP_DEBUG) {
          try { console.log(JSON.stringify({ event: 'ignored', account: account.accountId, reason: 'group_unsupported_v1', chatId })); } catch {}
        }
        continue;
      }

      // Self-chat mode + fromMe gating (Hermes pattern).
      if (msg.key.fromMe) {
        if (chatId.includes('status')) continue;

        if (WHATSAPP_MODE === 'bot') {
          // Bot mode: separate number. ALL fromMe are echo-backs of our own replies — skip.
          continue;
        }

        // Self-chat mode: only allow messages in the user's own self-chat.
        const myNumber = (account.sock.user?.id || '').replace(/:.*@/, '@').replace(/@.*/, '');
        const myLid = (account.sock.user?.lid || '').replace(/:.*@/, '@').replace(/@.*/, '');
        const chatNumber = chatId.replace(/@.*/, '');
        const isSelfChat = (myNumber && chatNumber === myNumber) || (myLid && chatNumber === myLid);
        if (!isSelfChat) continue;
      }

      // Non-fromMe gating: self-chat mode rejects strangers; bot mode uses
      // the allowlist.
      if (!msg.key.fromMe) {
        if (WHATSAPP_MODE === 'self-chat') {
          // Multi-device quirk: messages YOU sent from your primary
          // phone arrive at the linked-device bridge sometimes with
          // ``fromMe: false`` (instead of true) — Baileys reports the
          // sync event with the sender's perspective rather than the
          // account's. Fall back to "sender JID matches the bot's own
          // account JID" as the source of truth for self-chat detection.
          const normalizedSender = normalizeWhatsAppId(senderId);
          const normalizedChat = normalizeWhatsAppId(chatId);
          const isFromSelf = (
            (normalizedSender && botIds.includes(normalizedSender)) ||
            (normalizedChat && botIds.includes(normalizedChat))
          );
          if (!isFromSelf) {
            try {
              console.log(JSON.stringify({
                event: 'ignored',
                account: account.accountId,
                reason: 'self_chat_mode_rejects_non_self',
                chatId,
                senderId,
              }));
            } catch {}
            continue;
          }
          // Fall through — this IS a self-chat message; accept.
        } else {
          if (!matchesAllowedUser(senderId, ALLOWED_USERS, account.sessionDir)) {
            try {
              console.log(JSON.stringify({
                event: 'ignored',
                account: account.accountId,
                reason: 'allowlist_mismatch',
                chatId,
                senderId,
              }));
            } catch {}
            continue;
          }
        }
      }

      const messageContent = getMessageContent(msg);
      const contextInfo = getContextInfo(messageContent);
      const quotedMessageId = contextInfo?.stanzaId || null;
      const quotedParticipant = normalizeWhatsAppId(contextInfo?.participant || '') || null;
      const quotedRemoteJid = normalizeWhatsAppId(contextInfo?.remoteJid || '') || null;
      const hasQuotedMessage = !!contextInfo?.quotedMessage;

      // Extract message body. Media is NOT downloaded in v1 — DMs/text only.
      // If the user sends an image / voice / document, we surface a
      // placeholder so the queue isn't empty, and the Python adapter
      // builds a text-typed MessageEvent.
      let body = '';
      let hasMedia = false;
      let mediaType = '';

      if (messageContent.conversation) {
        body = messageContent.conversation;
      } else if (messageContent.extendedTextMessage?.text) {
        body = messageContent.extendedTextMessage.text;
      } else if (messageContent.imageMessage) {
        body = messageContent.imageMessage.caption || '[image received]';
        hasMedia = true;
        mediaType = 'image';
      } else if (messageContent.videoMessage) {
        body = messageContent.videoMessage.caption || '[video received]';
        hasMedia = true;
        mediaType = 'video';
      } else if (messageContent.audioMessage || messageContent.pttMessage) {
        hasMedia = true;
        mediaType = messageContent.pttMessage ? 'ptt' : 'audio';
        body = '[audio received]';
      } else if (messageContent.documentMessage) {
        body = messageContent.documentMessage.caption || '[document received]';
        hasMedia = true;
        mediaType = 'document';
      }

      // Ignore our own reply messages in self-chat mode to avoid loops.
      if (msg.key.fromMe && ((REPLY_PREFIX && body.startsWith(REPLY_PREFIX)) || account.recentlySentIds.has(msg.key.id))) {
        if (WHATSAPP_DEBUG) {
          try { console.log(JSON.stringify({ event: 'ignored', account: account.accountId, reason: 'agent_echo', chatId, messageId: msg.key.id })); } catch {}
        }
        continue;
      }

      // Skip empty messages.
      if (!body && !hasMedia) {
        if (WHATSAPP_DEBUG) {
          try {
            console.log(JSON.stringify({ event: 'ignored', account: account.accountId, reason: 'empty', chatId, messageKeys: Object.keys(msg.message || {}) }));
          } catch (err) {
            console.error('Failed to log empty message event:', err);
          }
        }
        continue;
      }

      const event = {
        messageId: msg.key.id,
        chatId,
        senderId,
        senderName: msg.pushName || senderNumber,
        chatName: msg.pushName || senderNumber,
        isGroup: false,
        body,
        hasMedia,
        mediaType,
        quotedMessageId,
        quotedParticipant,
        quotedRemoteJid,
        hasQuotedMessage,
        botIds,
        timestamp: msg.messageTimestamp,
      };

      account.messageQueue.push(event);
      if (account.messageQueue.length > MAX_QUEUE_SIZE) {
        account.messageQueue.shift();
      }
    }
  });
}

// --------------------------------------------------------------------- //
// Account config loader
// --------------------------------------------------------------------- //
function loadAccountsConfig(configPath) {
  if (!configPath) {
    return [];
  }
  if (!existsSync(configPath)) {
    console.error(`[bridge] accounts-config path does not exist: ${configPath}`);
    return [];
  }
  let raw;
  try {
    raw = JSON.parse(readFileSync(configPath, 'utf8'));
  } catch (err) {
    console.error(`[bridge] accounts-config is not valid JSON: ${err.message}`);
    return [];
  }
  const list = Array.isArray(raw?.accounts) ? raw.accounts : [];
  const result = [];
  for (const row of list) {
    const accountId = String(row?.account_id || '').trim();
    const sessionDir = String(row?.session_dir || '').trim();
    if (!accountId || !sessionDir) {
      console.error(`[bridge] skipping malformed accounts-config row: ${JSON.stringify(row)}`);
      continue;
    }
    result.push({ accountId, sessionDir });
  }
  return result;
}

// --------------------------------------------------------------------- //
// HTTP server — single port, per-account routes
// --------------------------------------------------------------------- //
const app = express();
app.use(express.json());

// Host-header validation — defends against DNS rebinding.
// The bridge binds loopback-only (127.0.0.1) but a victim browser on the
// same machine could be tricked into fetching from an attacker hostname
// that TTL-flips to 127.0.0.1. Reject any request whose Host header
// doesn't resolve to a loopback alias. See GHSA-ppp5-vxwm-4cf7.
const _ACCEPTED_HOST_VALUES = new Set([
  'localhost',
  '127.0.0.1',
  '[::1]',
  '::1',
]);

app.use((req, res, next) => {
  const raw = (req.headers.host || '').trim();
  if (!raw) {
    return res.status(400).json({ error: 'Missing Host header' });
  }
  const hostOnly = (raw.includes(':')
    ? raw.substring(0, raw.lastIndexOf(':'))
    : raw
  ).replace(/^\[|\]$/g, '').toLowerCase();
  if (!_ACCEPTED_HOST_VALUES.has(hostOnly)) {
    return res.status(400).json({
      error: 'Invalid Host header. Bridge accepts loopback hosts only.',
    });
  }
  next();
});

function getAccountOr404(req, res) {
  const accountId = req.params.account_id;
  const account = accounts.get(accountId);
  if (!account) {
    res.status(404).json({ error: `Unknown account_id: ${accountId}` });
    return null;
  }
  return account;
}

// Long-poll for new messages on this account's queue.
app.get('/accounts/:account_id/messages', (req, res) => {
  const account = getAccountOr404(req, res);
  if (!account) return;
  const msgs = account.messageQueue.splice(0, account.messageQueue.length);
  res.json(msgs);
});

// Send a message via this account's socket.
app.post('/accounts/:account_id/send', async (req, res) => {
  const account = getAccountOr404(req, res);
  if (!account) return;
  if (!account.sock || account.state !== 'connected') {
    return res.status(503).json({ error: `Account ${account.accountId} not connected (state: ${account.state})` });
  }

  const { chatId, message, replyTo } = req.body;
  if (!chatId || !message) {
    return res.status(400).json({ error: 'chatId and message are required' });
  }

  try {
    const chunks = splitLongMessage(formatOutgoingMessage(message));
    const messageIds = [];
    for (let i = 0; i < chunks.length; i += 1) {
      const payload = { text: chunks[i] };
      // First chunk replies to the original message if replyTo was given.
      if (replyTo && i === 0) {
        payload.quoted = {
          key: { id: replyTo, fromMe: false, remoteJid: chatId },
          message: { conversation: '' },
        };
      }
      const sent = await sendWithTimeout(account, chatId, payload);
      trackSentMessageId(account, sent);
      if (sent?.key?.id) messageIds.push(sent.key.id);
      if (chunks.length > 1 && i < chunks.length - 1) {
        await sleep(CHUNK_DELAY_MS);
      }
    }

    res.json({
      success: true,
      messageId: messageIds[messageIds.length - 1],
      messageIds,
    });
  } catch (err) {
    res.status(500).json({ error: err.message });
  }
});

// Typing indicator.
app.post('/accounts/:account_id/typing', async (req, res) => {
  const account = getAccountOr404(req, res);
  if (!account) return;
  if (!account.sock || account.state !== 'connected') {
    return res.status(503).json({ error: 'Not connected' });
  }

  const { chatId } = req.body;
  if (!chatId) return res.status(400).json({ error: 'chatId required' });

  try {
    await account.sock.sendPresenceUpdate('composing', chatId);
    res.json({ success: true });
  } catch (err) {
    res.json({ success: false });
  }
});

// Chat info — DMs only in v1, so we return a minimal shape.
app.get('/accounts/:account_id/chat/:chat_id', async (req, res) => {
  const account = getAccountOr404(req, res);
  if (!account) return;
  const chatId = req.params.chat_id;
  const isGroup = chatId.endsWith('@g.us');

  res.json({
    name: chatId.replace(/@.*/, ''),
    isGroup,
    participants: [],
  });
});

// Global health — returns per-account status so the Python adapter can
// gate its connect() on its own account being "connected".
app.get('/health', (req, res) => {
  const summary = {};
  for (const [accountId, account] of accounts.entries()) {
    summary[accountId] = {
      status: account.state,
      queueLength: account.messageQueue.length,
    };
  }
  res.json({
    bridge: 'ok',
    uptime: process.uptime(),
    accounts: summary,
  });
});

// --------------------------------------------------------------------- //
// Boot
// --------------------------------------------------------------------- //
if (PAIR_ONLY) {
  // Pair-only mode: open ONE Baileys socket for the named account,
  // print QR to stderr, save creds, exit. No HTTP server.
  if (!PAIR_ACCOUNT_ID || !PAIR_SESSION) {
    console.error('--pair-only requires --account-id and --session');
    process.exit(2);
  }
  console.error(`[bridge] pair-only mode for account ${PAIR_ACCOUNT_ID}`);
  console.error(`[bridge] session: ${PAIR_SESSION}`);
  const account = new Account(PAIR_ACCOUNT_ID, PAIR_SESSION);
  accounts.set(PAIR_ACCOUNT_ID, account);
  startSocketForAccount(account).catch((err) => {
    console.error(`[bridge] pair start failed: ${err.message}`);
    process.exit(1);
  });
} else {
  const configured = loadAccountsConfig(ACCOUNTS_CONFIG_PATH);
  if (configured.length === 0) {
    console.error('[bridge] No accounts to load. Pass --accounts-config <path> with at least one entry, or --pair-only.');
    process.exit(2);
  }

  app.listen(PORT, '127.0.0.1', async () => {
    console.error(`[bridge] HTTP listening on 127.0.0.1:${PORT} (mode: ${WHATSAPP_MODE}, accounts: ${configured.length})`);

    // Spin up each account. We do this sequentially-but-non-blocking:
    // each call to startSocketForAccount returns once it's kicked off
    // the async setup; the per-account socket then drives its own
    // connection-update lifecycle.
    for (const cfg of configured) {
      const account = new Account(cfg.accountId, cfg.sessionDir);
      accounts.set(cfg.accountId, account);
      try {
        await startSocketForAccount(account);
        console.error(`[bridge:${cfg.accountId}] started (state: ${account.state})`);
      } catch (err) {
        console.error(`[bridge:${cfg.accountId}] start failed: ${err.message}`);
        // Don't crash — other accounts may still come up.
      }
    }
  });
}

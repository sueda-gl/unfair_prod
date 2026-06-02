import 'dotenv/config';
import express from 'express';
import cors from 'cors';
import { WebSocketServer, WebSocket } from 'ws';
import { createServer } from 'http';
import path from 'path';
import { fileURLToPath } from 'url';

// Import routes
import agentRoutes from './routes/agent.js';
import mapRoutes from './routes/map.js';
import actionRoutes from './routes/actions.js';
import dashboardRoutes from './routes/dashboard.js';
import devRoutes from './routes/dev.js';
import realtimeRoutes from './routes/realtime.js';
import demoRoutes from './routes/demo.js';

// Import database to initialize it
import './db/database.js';

// Import broadcast handler registration
import { setBroadcastHandler } from './game/broadcast.js';

// Import tick scheduler
// Layer 3: triggerTickManually + getSchedulerStatus are now invoked by
// `scripts/admin/{trigger-tick,status}.ts`, not over HTTP. Only startScheduler
// is needed at server boot.
import { startScheduler } from './tick/scheduler.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const app = express();
const PORT = process.env.PORT || 3000;
// Default to loopback per the Layer 1 hardening posture — the game's
// public surface should reach the internet only through a reverse proxy
// (Caddy) per docs/DEPLOYMENT.md, not via a direct internet bind. Set
// HOST=0.0.0.0 explicitly only when you genuinely want to bypass the
// proxy (development, internal-network deployments). Docker bridge
// networks need 0.0.0.0 too; the docker-compose.yml sets it explicitly.
const HOST = process.env.HOST || '127.0.0.1';

// Trust proxy headers (needed for correct HTTPS URLs behind Railway/Fly/Render reverse proxies)
app.set('trust proxy', 1);

// Middleware
app.use(cors());
app.use(express.json());

// Serve static files from parent directory (where index.html and main.js are)
const staticPath = path.join(__dirname, '../..');
app.use(express.static(staticPath));

// Serve dashboard at /dashboard
app.get('/dashboard', (req, res) => {
  res.sendFile(path.join(staticPath, 'dashboard.html'));
});

// Serve skill files (SKILL.md, HEARTBEAT.md) with dynamic BASE_URL
const publicPath = path.join(__dirname, '../public');
import fs from 'fs';

// Helper to get base URL from request
function getBaseUrl(req: express.Request): string {
  const protocol = req.protocol;
  const host = req.get('host');
  return `${protocol}://${host}`;
}

// Serve SKILL.md with dynamic URLs
app.get('/skill.md', (req, res) => {
  const baseUrl = getBaseUrl(req);
  const filePath = path.join(publicPath, 'SKILL.md');
  
  try {
    let content = fs.readFileSync(filePath, 'utf-8');
    content = content.replace(/\{BASE_URL\}/g, baseUrl);
    res.type('text/markdown').send(content);
  } catch (error) {
    res.status(404).send('SKILL.md not found');
  }
});

// Serve HEARTBEAT.md with dynamic URLs
app.get('/heartbeat.md', (req, res) => {
  const baseUrl = getBaseUrl(req);
  const filePath = path.join(publicPath, 'HEARTBEAT.md');
  
  try {
    let content = fs.readFileSync(filePath, 'utf-8');
    content = content.replace(/\{BASE_URL\}/g, baseUrl);
    res.type('text/markdown').send(content);
  } catch (error) {
    res.status(404).send('HEARTBEAT.md not found');
  }
});

// Request logging (skip static files)
app.use((req, res, next) => {
  if (req.path.startsWith('/api') || req.path === '/ws') {
    console.log(`${new Date().toISOString()} ${req.method} ${req.path}`);
  }
  next();
});

// Routes
app.use('/api/agent', agentRoutes);
app.use('/api/map', mapRoutes);
app.use('/api/action', actionRoutes);
app.use('/api/dashboard', dashboardRoutes);
// Dev-only: on-demand entity creation (no auth — local/demo use only).
app.use('/api/dev', devRoutes);
// Demo-only: realtime voice call session minting (no auth — local/demo use only).
app.use('/api/realtime', realtimeRoutes);
// Demo-only: voice-call tool calls → real game side effects (no auth — local/demo use only).
app.use('/api/demo', demoRoutes);

// Health check
app.get('/api/health', (req, res) => {
  res.json({ status: 'ok', game: 'CLAWQUEST', version: '2.0.0' });
});

// Layer 3: admin HTTP endpoints (reset, trigger-tick, status) were removed.
// They now live as CLI scripts under `scripts/admin/` invoked via:
//   npm run admin:status
//   npm run admin:trigger-tick
//   npm run admin:reset -- --yes [--keep-agents ...] [--food N] [--metal N]
// See docs/security/LAYER2-CONTRACT.md §6 and the Layer 3 deployment plan.

// Create HTTP server
const server = createServer(app);

// WebSocket server for real-time updates
const wss = new WebSocketServer({ server, path: '/ws' });

// Track connected clients
const clients = new Set<WebSocket>();

wss.on('connection', (ws) => {
  console.log('WebSocket client connected');
  clients.add(ws);

  ws.on('close', () => {
    console.log('WebSocket client disconnected');
    clients.delete(ws);
  });

  ws.on('error', (error) => {
    console.error('WebSocket error:', error);
    clients.delete(ws);
  });

  // Send welcome message
  ws.send(JSON.stringify({
    type: 'connected',
    message: 'Welcome to CLAWQUEST v2.0 - OpenClaw Agent MMO',
  }));
});

// Broadcast function for game events
function broadcast(event: object) {
  const message = JSON.stringify(event);
  for (const client of clients) {
    if (client.readyState === WebSocket.OPEN) {
      client.send(message);
    }
  }
}

// Register broadcast handler so game actions can use it
setBroadcastHandler(broadcast);

// Start server
server.listen(Number(PORT), HOST, () => {
  console.log(`
  ╔═══════════════════════════════════════════════════════════════╗
  ║                                                               ║
  ║   CLAWQUEST Server v2.0.0                                      ║
  ║   OpenClaw Agent MMO Game                                     ║
  ║                                                               ║
  ║   HTTP:  http://${HOST}:${PORT}                                  ║
  ║   WS:    ws://${HOST}:${PORT}/ws                                 ║
  ║                                                               ║
  ║   API Endpoints:                                              ║
  ║   - POST /api/agent/join         Register new agent           ║
  ║   - GET  /api/agent/:id/world    Get world state              ║
  ║   - POST /api/action/:id/action  Submit action                ║
  ║   - GET  /api/map                Get public map               ║
  ║   - GET  /api/map/stats          Get game stats               ║
  ║                                                               ║
  ║   Dashboard Chat (opt-in):                                    ║
  ║   - POST /api/dashboard/:id/send    Human sends message       ║
  ║   - GET  /api/dashboard/:id/pending Agent fetches messages    ║
  ║   - POST /api/dashboard/:id/reply   Agent replies             ║
  ║   - GET  /api/dashboard/:id/history Get chat history          ║
  ║                                                               ║
  ║   Admin: CLI only (see scripts/admin/, npm run admin:*)       ║
  ║                                                               ║
  ╚═══════════════════════════════════════════════════════════════╝
  `);
  
  // Start the tick scheduler
  startScheduler();
});

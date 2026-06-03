/**
 * voicecall.js — multi-party "phone line" SWITCHBOARD with MEDIA-LEVEL turn-taking.
 *
 * Each commander is its OWN OpenAI Realtime session (own SOUL.md, world, voice),
 * a separate WebRTC peer. The agents do NOT share an audio room — they're bridged
 * by RELAYING one agent's finished transcript into the other as text. The browser
 * is the switchboard.
 *
 * THE KEY FIX: `response.done` fires when the model finishes GENERATING (text
 * ready) — seconds before the AUDIO finishes PLAYING. There is no reliable
 * "audio finished" server event (output_audio_buffer.* is deprecated). So we
 * detect end-of-turn at the MEDIA level: an AnalyserNode measures each agent's
 * actual output level, and a turn only ends when generation is done AND that
 * agent's audio has gone quiet. Only then do we relay + let the next one speak.
 * Result: exactly one voice at a time; nobody talks over anybody.
 *
 * Join protocol: a patched-in guest joins SILENT and knowing nothing about why;
 * the primary finishes, greets them, and says what it wants — the guest learns
 * the topic through the conversation.
 */

const API = window.location.origin;
const CALLS_URL = 'https://api.openai.com/v1/realtime/calls';
const RELAY_MAX = 4;        // max agent→agent hand-offs per negotiation
const RMS_SPEAK = 0.012;    // output level above this = audibly speaking
const SILENCE_MS = 450;     // continuous quiet this long = the agent stopped talking

const parts = [];           // participants
const queue = [];           // pending turns { part, prelude }
let micStream = null, micTrack = null, audioCtx = null, monitorInt = null;
let floorId = null, relayActive = false, relayCount = 0;
let timerInt = null, ringInt = null, callStart = 0, micMuted = false;
let toolHandler = null;

const AVATAR_COLORS = { alex: '#00e5cc', voidnav: '#b06bff', default: '#ffaa3c' };
const DEBUG = new URLSearchParams(location.search).has('debug'); // ?debug=1 → log every data-channel event type

// ───────────────────────────────────────────── UI ─────────────────────────────
function injectUI() {
  if (document.getElementById('sc-call-root')) return;
  // the call UI uses pixel fonts; the host deck doesn't load them, so inject them here
  if (!document.getElementById('sc-pixfonts')) {
    const fl = document.createElement('link'); fl.id = 'sc-pixfonts'; fl.rel = 'stylesheet';
    fl.href = 'https://fonts.googleapis.com/css2?family=Press+Start+2P&family=VT323&display=swap';
    document.head.appendChild(fl);
  }
  const style = document.createElement('style');
  style.textContent = `
  #sc-call-root, #sc-call-root * { box-sizing: border-box; font-family: 'SFMono-Regular', ui-monospace, Menlo, Consolas, monospace; }
  #sc-call-root { position: fixed; inset: 0; pointer-events: none; z-index: 9000; }
  .sc-card { pointer-events: auto; position: absolute; background: rgba(8,14,20,.92); border: 1px solid rgba(0,229,204,.35);
    border-radius: 14px; color: #cfe9e6; box-shadow: 0 16px 50px rgba(0,0,0,.6), 0 0 0 1px rgba(0,229,204,.08) inset; backdrop-filter: blur(8px); }
  .sc-hidden { display: none !important; }
  /* ── INCOMING CALL — the pixel-art panel asset; Accept/Decline are transparent hit areas over the baked keys ── */
  #sc-incoming { top: 40px; left: 50%; transform: translateX(-50%); width: 440px; aspect-ratio: 1511 / 1023; padding: 0;
    background: url('assets/ui/call-incoming.png') no-repeat center / 100% 100%;
    border: 0; border-radius: 0; box-shadow: none; backdrop-filter: none;
    image-rendering: pixelated; filter: drop-shadow(0 18px 40px rgba(0,0,0,.6));
    animation: sc-in-pop .22s steps(4,end) both; }
  @keyframes sc-in-pop { from { opacity: 0; transform: translateX(-50%) translateY(-8px); } to { opacity: 1; transform: translateX(-50%) translateY(0); } }
  #sc-incoming .sc-hit { position: absolute; top: 61.5%; height: 19%; background: transparent; border: 0; border-radius: 7px; cursor: pointer; padding: 0; transition: background .1s; }
  #sc-incoming .sc-hit:focus { outline: none; }
  #sc-incoming .sc-hit:hover { background: rgba(255,255,255,.07); }
  #sc-incoming .sc-accept { left: 14.5%; width: 33%; }
  #sc-incoming .sc-decline { left: 51%; width: 33%; }
  /* ── IN-CALL — the pixel-art bar asset; avatar in the baked ring, readout in the centre, hit areas over the baked buttons ── */
  #sc-incall { bottom: 22px; left: 50%; transform: translateX(-50%); width: 560px; max-width: 94vw; aspect-ratio: 2170 / 725; padding: 0; display: block;
    background: url('assets/ui/call-incall.png') no-repeat center / 100% 100%;
    border: 0; border-radius: 0; box-shadow: none; backdrop-filter: none;
    image-rendering: pixelated; filter: drop-shadow(0 16px 36px rgba(0,0,0,.6));
    animation: sc-in-pop .22s steps(4,end) both; }
  /* participant avatar(s) dropped into the baked teal ring on the left */
  #sc-parts { position:absolute; left:11.5%; top:48%; transform:translate(-50%,-50%); display:flex; align-items:center; justify-content:center; gap:4px; }
  .sc-part { cursor:pointer; opacity:.5; transition:opacity .15s; display:flex; flex-direction:column; align-items:center; }
  .sc-part.sc-floor { opacity:1; }
  .sc-part .sc-pa { width:42px; height:42px; border-radius:50%; display:flex; align-items:center; justify-content:center;
    font-family:'Press Start 2P', monospace; font-size:15px; line-height:1; background:transparent; border:0; transition:transform .08s; }
  .sc-part .sc-pn { display:none; }
  .sc-part.sc-speaking .sc-pa { transform: scale(1.12); }
  /* centre readout: speaker · timer · live caption */
  #sc-incall .sc-mid { position:absolute; left:24%; right:36%; top:24%; bottom:24%; display:flex; flex-direction:column; justify-content:center; min-width:0; }
  #sc-incall .sc-top { display:flex; align-items:center; gap:10px; }
  #sc-incall .sc-nm { font-family:'Press Start 2P', monospace; font-size:9px; letter-spacing:.04em; text-transform:uppercase; color:#eafffb; }
  #sc-incall .sc-timer { font-family:'VT323', monospace; font-size:16px; color:#46d8c6; margin-left:auto; }
  #sc-incall .sc-cap { font-family:'VT323', monospace; font-size:16px; color:#d6efeb; margin-top:3px; min-height:16px; line-height:1.1; overflow:hidden;
    display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; }
  /* transparent hit areas over the baked +, mic, ✕ buttons */
  #sc-incall .sc-icon-btn { position:absolute; top:36%; width:7%; aspect-ratio:1; border-radius:50%; border:0; background:transparent; color:transparent; cursor:pointer; padding:0; font-size:0; transition:background .1s; }
  #sc-incall .sc-icon-btn:hover { background: rgba(255,255,255,.10); }
  #sc-incall .sc-patch-btn { left:70%; }
  #sc-incall #sc-mute { left:79%; }
  #sc-incall .sc-hang-btn { left:87.5%; }
  #sc-incall .sc-muted { background: rgba(229,62,107,.22); }
  #sc-incall .sc-muted::after { content:""; position:absolute; left:50%; top:50%; width:58%; height:0; border-top:3px solid #ff5b78; transform:translate(-50%,-50%) rotate(45deg); }
  #sc-dev { pointer-events:auto; position: fixed; bottom: 14px; right: 14px; z-index: 9001; background: rgba(0,229,204,.14);
    border: 1px solid rgba(0,229,204,.4); color: #00e5cc; border-radius: 999px; padding: 8px 14px; font-size: 12px; cursor: pointer; }`;
  document.head.appendChild(style);

  const root = document.createElement('div');
  root.id = 'sc-call-root';
  root.innerHTML = `
    <div id="sc-incoming" class="sc-card sc-hidden">
      <button class="sc-hit sc-accept" id="sc-accept" aria-label="Accept call"></button>
      <button class="sc-hit sc-decline" id="sc-decline" aria-label="Decline call"></button>
    </div>
    <div id="sc-incall" class="sc-card sc-hidden">
      <div id="sc-parts"></div>
      <div class="sc-mid">
        <div class="sc-top"><span class="sc-nm" id="sc-speaker">—</span><span class="sc-timer" id="sc-timer">00:00</span></div>
        <div class="sc-cap" id="sc-cap">connecting…</div>
      </div>
      <button class="sc-icon-btn sc-patch-btn" id="sc-patch" title="Patch in Voidnav"></button>
      <button class="sc-icon-btn" id="sc-mute" title="Mute mic"></button>
      <button class="sc-icon-btn sc-hang-btn" id="sc-hang" title="Hang up"></button>
    </div>`;
  document.body.appendChild(root);

  const dev = document.createElement('button');
  dev.id = 'sc-dev'; dev.textContent = '📞 Simulate agent call';
  dev.onclick = () => ring({ name: 'ALEX' });
  document.body.appendChild(dev);

  document.getElementById('sc-accept').onclick = accept;
  document.getElementById('sc-decline').onclick = () => { stopRing(); hide('sc-incoming'); };
  document.getElementById('sc-hang').onclick = hangup;
  document.getElementById('sc-mute').onclick = toggleMute;
  document.getElementById('sc-patch').onclick = () => joinAgent('voidnav', { name: 'VOIDNAV', voice: 'ballad' });
}

const show = (id) => document.getElementById(id)?.classList.remove('sc-hidden');
const hide = (id) => document.getElementById(id)?.classList.add('sc-hidden');
function setCap(speaker, text) {
  const s = document.getElementById('sc-speaker'); const c = document.getElementById('sc-cap');
  if (s) { s.textContent = speaker || '—'; s.style.color = AVATAR_COLORS[(speaker || '').toLowerCase()] || '#eafffb'; }
  if (c) c.textContent = text;
}
function renderParts() {
  const row = document.getElementById('sc-parts'); if (!row) return;
  row.innerHTML = parts.map((p) => `
    <div class="sc-part ${p.id === floorId ? 'sc-floor' : ''} ${p.audioActive ? 'sc-speaking' : ''}" data-id="${p.id}">
      <div class="sc-pa" style="color:${AVATAR_COLORS[p.id] || AVATAR_COLORS.default}">${p.id === 'alex' ? '' : (p.name[0] || '?')}</div>
      <div class="sc-pn">${p.name}</div>
    </div>`).join('');
  row.querySelectorAll('.sc-part').forEach((el) => {
    el.onclick = () => setFloor(el.dataset.id);
  });
}

// ─────────────────────────────────────────── ringtone ─────────────────────────
function startRing() {
  try {
    const ctx = new (window.AudioContext || window.webkitAudioContext)();
    const beep = () => {
      const o = ctx.createOscillator(); const g = ctx.createGain();
      o.frequency.value = 660; o.type = 'sine';
      g.gain.setValueAtTime(0.0001, ctx.currentTime);
      g.gain.exponentialRampToValueAtTime(0.12, ctx.currentTime + 0.05);
      g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.5);
      o.connect(g); g.connect(ctx.destination); o.start(); o.stop(ctx.currentTime + 0.55);
    };
    beep(); ringInt = setInterval(beep, 1600); startRing._ctx = ctx;
  } catch (e) {}
}
function stopRing() { if (ringInt) { clearInterval(ringInt); ringInt = null; } try { startRing._ctx?.close(); } catch (e) {} }

// ─────────────────────────────────────────── call lifecycle ───────────────────
function ring(detail = {}) {
  injectUI();
  const nm = detail.name || 'ALEX';
  const nmEl = document.getElementById('sc-in-name'); if (nmEl) nmEl.textContent = nm;
  const avEl = document.getElementById('sc-in-av'); if (avEl) avEl.textContent = (nm[0] || 'A');
  hide('sc-incall'); show('sc-incoming'); startRing();
}

async function accept() {
  stopRing(); hide('sc-incoming'); show('sc-incall'); setCap('', 'connecting…');
  try {
    micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    micTrack = micStream.getAudioTracks()[0];
  } catch (e) { setCap('', 'mic blocked — ' + (e.message || e)); return; }
  const voice = new URLSearchParams(location.search).get('voice') || undefined;
  await addParticipant({ id: 'alex', name: 'ALEX', voice, role: 'primary', primary: true });
  setFloor('alex');
}

// Bring another commander onto the call (patch-in button OR alex's patch_in tool).
async function joinAgent(agentId, opts = {}) {
  injectUI();
  if (!parts.length) return { ok: false, error: 'no active call' };
  if (parts.find((p) => p.id === agentId)) return { ok: true, note: 'already on the call' };
  const name = (opts.name || agentId).toUpperCase();
  const primary = parts.find((p) => p.role === 'primary');
  const context = opts.context ||
    `You've just been patched into a LIVE call. ${primary ? primary.name : 'Alex'} — a rival commander — and their human partner Sueda are on the line. You do NOT know yet why they pulled you onto the call; finding out is the whole point. Stay wary and fully in character: wait for them to speak, hear them out, and make them explain what they actually want before you give an inch.`;
  await addParticipant({ id: agentId, name, voice: opts.voice || 'ballad', role: 'guest', context });
  relayActive = true; relayCount = 0;
  if (primary) enqueueTurn(primary, `[${name} has just joined the call.] Greet ${name} by name like you just got them on the line, and tell them plainly what you want from them — one or two sentences, in character.`);
  return { ok: true, joined: name };
}

async function addParticipant(p) {
  const part = {
    id: p.id, name: p.name, role: p.role, voice: p.voice,
    pc: null, dc: null, audioEl: null, micSender: null, analyser: null, buf: null,
    transcript: '', pendingTranscript: '',
    active: false,       // a turn is in progress (response.create … until audio drains)
    genDone: false,      // response.done seen for the current turn
    sawAudio: false,     // we measured real output this turn
    audioActive: false,  // audio is playing right now
    usesBufferEvents: false, // true once we receive output_audio_buffer.* (then the analyser is ignored for this part)
    silentSince: 0, graced: false,
  };
  parts.push(part); renderParts();
  try {
    const sess = await fetch(`${API}/api/realtime/session`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ agent_id: p.id, voice: p.voice, role: p.role }),
    }).then((r) => r.json());
    if (!sess.value) throw new Error(sess.error || 'no ephemeral key');
    if (p.primary) { window.StationCall.world = sess.world; window.StationCall.domains = sess.domains; }

    const pc = new RTCPeerConnection(); part.pc = pc;
    const audioEl = new Audio(); audioEl.autoplay = true; part.audioEl = audioEl;
    pc.ontrack = (e) => {
      audioEl.srcObject = e.streams[0];
      try {
        if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
        const src = audioCtx.createMediaStreamSource(e.streams[0]);
        const an = audioCtx.createAnalyser(); an.fftSize = 256; src.connect(an);
        part.analyser = an; part.buf = new Uint8Array(an.frequencyBinCount);
      } catch (err) { console.warn('[call] analyser unavailable:', err); }
    };
    part.micSender = pc.addTrack(micTrack, micStream); // sender per participant → floor control w/o renegotiation

    const dc = pc.createDataChannel('oai-events'); part.dc = dc;
    dc.onopen = () => onOpen(part, p.context);
    dc.onmessage = (ev) => onEvent(part, ev);

    const offer = await pc.createOffer(); await pc.setLocalDescription(offer);
    const sdpRes = await fetch(`${CALLS_URL}?model=${encodeURIComponent(sess.model)}`, {
      method: 'POST', body: offer.sdp, headers: { Authorization: `Bearer ${sess.value}`, 'Content-Type': 'application/sdp' },
    });
    if (!sdpRes.ok) throw new Error(`SDP ${sdpRes.status}: ${await sdpRes.text()}`);
    await pc.setRemoteDescription({ type: 'answer', sdp: await sdpRes.text() });
    if (!timerInt) startTimer();
    startMonitor(); applyMic();
  } catch (e) {
    console.error(`[call] ${p.id} connect failed:`, e);
    setCap('', `${p.name} failed to join — ${e.message || e}`);
  }
}

function onOpen(part, context) {
  try {
    if (context) part.dc.send(JSON.stringify({ type: 'conversation.item.create', item: { type: 'message', role: 'user', content: [{ type: 'input_text', text: context }] } }));
    if (part.role === 'primary') enqueueTurn(part); // primary opens; a guest waits to be addressed
  } catch (e) { console.error('[call] onOpen failed:', e); }
}

// ── turn scheduler: exactly one voice at a time, gated on real AUDIO completion ──
function anyBusy() { return parts.some((p) => p.active || p.audioActive); }

function enqueueTurn(part, prelude) { queue.push({ part, prelude: prelude || null }); pump(); }

function pump() {
  if (anyBusy()) return;
  const turn = queue.shift(); if (!turn) return;
  const { part, prelude } = turn;
  if (!part.dc || part.dc.readyState !== 'open') { pump(); return; }
  if (prelude) part.dc.send(JSON.stringify({ type: 'conversation.item.create', item: { type: 'message', role: 'user', content: [{ type: 'input_text', text: prelude }] } }));
  // start the turn
  part.active = true; part.genDone = false; part.sawAudio = false; part.audioActive = false;
  part.silentSince = 0; part.graced = false; part.transcript = ''; part.pendingTranscript = '';
  applyMic();
  if (DEBUG) console.log(`[turn] START → ${part.id}${prelude ? ' (prelude)' : ''}  | queue left ${queue.length}`);
  part.dc.send(JSON.stringify({ type: 'response.create' }));
}

function onEvent(part, ev) {
  let msg; try { msg = JSON.parse(ev.data); } catch (e) { return; }
  const t = msg.type || '';
  if (DEBUG && !t.endsWith('.delta')) console.log(`[evt] ${part.id} ${t}`);

  // Audio PLAYBACK lifecycle (WebRTC). output_audio_buffer.stopped = the agent's
  // audio has actually FINISHED PLAYING — the correct end-of-turn signal (vs
  // response.done = generation finished, which is too early). Authoritative when
  // present; once seen, the RMS analyser is ignored for this participant.
  if (t === 'output_audio_buffer.started') {
    part.usesBufferEvents = true; part.audioActive = true; part.sawAudio = true; applyMic(); renderParts(); return;
  }
  if (t === 'output_audio_buffer.stopped' || t === 'output_audio_buffer.cleared') {
    part.usesBufferEvents = true; part.audioActive = false; applyMic(); renderParts(); maybeEndTurn(part, 'buffer.stopped'); return;
  }

  if (t === 'response.created') { part.active = true; applyMic(); return; }
  if (t.endsWith('audio_transcript.delta')) { part.transcript += msg.delta || ''; setCap(part.name, part.transcript); return; }
  if (t === 'response.done') { part.genDone = true; part.pendingTranscript = (part.transcript || '').trim(); maybeEndTurn(part, 'response.done'); return; }
  if (t === 'response.function_call_arguments.done') { if (part.role === 'primary') handleTool(part, msg.name, msg.call_id, msg.arguments); return; }
  if (t === 'error') console.error(`[call] ${part.id} realtime error:`, msg.error || msg);
}

// Audio-level monitor: the ONLY authority on "is this agent still talking".
function startMonitor() {
  if (monitorInt) return;
  monitorInt = setInterval(() => {
    const now = performance.now();
    for (const p of parts) {
      if (!p.analyser || p.usesBufferEvents) continue; // buffer events are authoritative when present
      p.analyser.getByteTimeDomainData(p.buf);
      let sum = 0; for (let i = 0; i < p.buf.length; i++) { const v = (p.buf[i] - 128) / 128; sum += v * v; }
      const rms = Math.sqrt(sum / p.buf.length);
      if (rms > RMS_SPEAK) {
        p.silentSince = 0;
        if (!p.audioActive) { p.audioActive = true; p.sawAudio = true; applyMic(); renderParts(); }
      } else if (p.audioActive) {
        if (!p.silentSince) p.silentSince = now;
        else if (now - p.silentSince > SILENCE_MS) { p.audioActive = false; applyMic(); renderParts(); maybeEndTurn(p, 'analyser-silence'); }
      }
    }
  }, 80);
}

// End the turn only when generation is DONE and audio has actually gone quiet.
function maybeEndTurn(p, reason) {
  if (DEBUG) console.log(`[turn] maybeEnd ${p.id} via ${reason || '?'} | active=${p.active} genDone=${p.genDone} audioActive=${p.audioActive} sawAudio=${p.sawAudio}`);
  if (!p.active || !p.genDone || p.audioActive) return;
  if (!p.sawAudio) {
    // No measured audio yet. Could be a tool-only response, or audio is just late
    // (or the analyser is blocked). Wait ~the spoken length, then end if still quiet.
    if (p.graced) return;
    p.graced = true;
    const graceMs = Math.min(9000, Math.max(700, (p.pendingTranscript || '').length * 55));
    if (DEBUG) console.log(`[turn] ${p.id} no audio measured → grace ${graceMs}ms (THIS is a 'huge gap')`);
    setTimeout(() => { if (p.active && p.genDone && !p.audioActive) { if (DEBUG) console.log(`[turn] ${p.id} grace fired`); endTurn(p); } }, graceMs);
    return;
  }
  endTurn(p);
}

function endTurn(p) {
  if (!p.active) return;
  p.active = false; p.genDone = false; p.sawAudio = false; p.graced = false;
  const text = (p.pendingTranscript || '').trim(); p.pendingTranscript = '';
  applyMic(); renderParts();
  if (DEBUG) console.log(`[turn] END ${p.id} | spoke ${text.length} chars | relayActive=${relayActive} count=${relayCount}`);
  // Relay this finished turn into the other agent so they negotiate out loud (bounded).
  if (text && relayActive && relayCount < RELAY_MAX && parts.length >= 2) {
    const other = parts.find((x) => x.id !== p.id);
    if (other) { relayCount++; if (DEBUG) console.log(`[turn] RELAY ${p.id} → ${other.id} (count ${relayCount})`); enqueueTurn(other, `${p.name} (on the call) just said: "${text}"`); }
  }
  pump();
}

async function handleTool(part, name, callId, argsJson) {
  let args = {}; try { args = JSON.parse(argsJson || '{}'); } catch (e) {}
  console.log('[call] tool:', name, args);
  let output, speakResult = true;
  try {
    if (name === 'patch_in') { output = await joinAgent(String(args.civ || 'voidnav').toLowerCase(), {}); speakResult = false; }
    else if (toolHandler) output = await toolHandler(name, args);
    else output = { ok: true, note: `(no handler) ${name}` };
  } catch (e) { output = { ok: false, error: String(e) }; }
  if (part.dc?.readyState === 'open') {
    part.dc.send(JSON.stringify({ type: 'conversation.item.create', item: { type: 'function_call_output', call_id: callId, output: typeof output === 'string' ? output : JSON.stringify(output) } }));
  }
  if (speakResult) enqueueTurn(part); // narrate the result, serialized
}

// ── floor + mic: floor participant hears the mic ONLY while everyone is idle ──
function setFloor(id) { floorId = id; applyMic(); renderParts(); }
function applyMic() {
  const giveTo = (!micMuted && !anyBusy()) ? floorId : null;
  for (const p of parts) {
    if (!p.micSender) continue;
    try { p.micSender.replaceTrack(p.id === giveTo ? micTrack : null); } catch (e) {}
  }
}

function startTimer() {
  callStart = performance.now();
  const el = document.getElementById('sc-timer');
  timerInt = setInterval(() => {
    const s = Math.floor((performance.now() - callStart) / 1000);
    if (el) el.textContent = `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
  }, 500);
}
function toggleMute() {
  micMuted = !micMuted; applyMic();
  const b = document.getElementById('sc-mute');
  if (b) b.classList.toggle('sc-muted', micMuted);   // baked mic icon + a red slash overlay when muted
}

function hangup() {
  for (const p of parts) {
    try { p.dc?.close(); } catch (e) {}
    try { p.pc?.getSenders().forEach((s) => s.track && s.track !== micTrack && s.track.stop()); p.pc?.close(); } catch (e) {}
  }
  try { micStream?.getTracks().forEach((t) => t.stop()); } catch (e) {}
  if (monitorInt) { clearInterval(monitorInt); monitorInt = null; }
  if (timerInt) { clearInterval(timerInt); timerInt = null; }
  try { audioCtx?.close(); } catch (e) {}
  parts.length = 0; queue.length = 0;
  micStream = micTrack = audioCtx = null; floorId = null; relayActive = false; relayCount = 0;
  renderParts(); hide('sc-incall');
}

// ─────────────────────────────────────────── public API ───────────────────────
export function initVoiceCall() {
  injectUI();
  window.addEventListener('station:incoming-call', (e) => ring(e.detail || {}));
}

window.StationCall = {
  ring, accept, hangup, joinAgent, setFloor,
  world: null, domains: null,
  set onToolCall(fn) { toolHandler = fn; },
  get onToolCall() { return toolHandler; },
};

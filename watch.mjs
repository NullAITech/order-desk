#!/usr/bin/env node
/**
 * watch.mjs - a watchable, remotely-driven Chromium (zero dependencies, Node >= 22).
 *
 *   node watch.mjs --port 8197 --display :0 --size 1280x800 --url <start-url>
 *
 * Viewer:  http://<host>:8197/            live canvas of the real browser
 * Control: POST http://127.0.0.1:8197/cmd  {"action":"goto","url":"..."}
 *          actions: goto | click{x,y} | type{text,sel?} | key{key} | eval{expr} | shot{path}
 *
 * The browser is headful on the given DISPLAY (so it is also visible on the
 * physical desktop) and screen-cast over a hand-rolled WebSocket.
 */
import { spawn } from 'node:child_process';
import crypto from 'node:crypto';
import http from 'node:http';
import fs from 'node:fs';

const arg = (n, d) => { const i = process.argv.indexOf(`--${n}`); return i > -1 ? process.argv[i + 1] : d; };
const PORT = Number(arg('port', 8197));
const DISPLAY = arg('display', ':0');
const SIZE = arg('size', '1280x800');
const START = arg('url', 'about:blank');
const [W, H] = SIZE.split('x').map(Number);
const CHROME = arg('chrome', 'google-chrome');
const PROFILE = arg('profile', '/home/zoth/.hermes/cache/scratch/watch-profile');
const DBG = Number(arg('dbg', 9411));

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------- browser ----------
const chrome = spawn(CHROME, [
  '--no-sandbox', '--disable-dev-shm-usage', '--no-first-run', '--no-default-browser-check',
  `--remote-debugging-port=${DBG}`, `--user-data-dir=${PROFILE}`,
  `--window-position=0,0`, `--window-size=${W},${H}`,
  '--autoplay-policy=no-user-gesture-required', '--mute-audio',
  `--app=${START}`,
], { env: { ...process.env, DISPLAY }, stdio: 'ignore' });

let ws, seq = 0; const pending = new Map(); const viewers = new Set();
const state = { url: START, title: '', frames: 0, lastError: null, started: Date.now() };

async function connect() {
  let page = null;
  for (let i = 0; i < 80 && !page; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${DBG}/json`)).json();
      page = list.find((t) => t.type === 'page');
    } catch { /* booting */ }
    if (!page) await sleep(250);
  }
  if (!page) throw new Error('no page target');
  ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((r, j) => { ws.addEventListener('open', r); ws.addEventListener('error', j); });
  ws.addEventListener('message', (e) => {
    const m = JSON.parse(e.data);
    if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
    if (m.method === 'Page.screencastFrame') {
      const buf = Buffer.from(m.params.data, 'base64');
      state.frames++; state.frame = buf;
      for (const v of viewers) sendFrame(v, buf);
      send('Page.screencastFrameAck', { sessionId: m.params.sessionId }).catch(() => {});
    }
    if (m.method === 'Page.frameNavigated' && !m.params.frame.parentId) state.url = m.params.frame.url;
    if (m.method === 'Runtime.exceptionThrown') state.lastError = m.params.exceptionDetails.text;
  });
  ws.addEventListener('close', () => { state.lastError = 'devtools socket closed'; });
  await send('Page.enable'); await send('Runtime.enable');
}

const send = (method, params = {}) => new Promise((resolve, reject) => {
  if (!ws || ws.readyState !== 1) return reject(new Error('cdp not connected'));
  const id = ++seq; pending.set(id, (m) => (m.error ? reject(new Error(m.error.message)) : resolve(m.result)));
  ws.send(JSON.stringify({ id, method, params }));
});

const evaluate = async (expression) => {
  const r = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
  return r.result?.value;
};

async function click(x, y) {
  const base = { x, y, button: 'left', clickCount: 1, pointerType: 'mouse' };
  await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y });
  await send('Input.dispatchMouseEvent', { type: 'mousePressed', ...base });
  await sleep(60);
  await send('Input.dispatchMouseEvent', { type: 'mouseReleased', ...base });
}

// Click the first visible element whose text matches, using a real mouse event
// at its centre (survives UIs that ignore synthetic .click()).
async function clickText(text, exact = false) {
  const rect = await evaluate(`(() => {
    const want = ${JSON.stringify(text)}; const ex = ${exact};
    const re = ex ? new RegExp('^\\\\s*' + want.replace(/[.*+?^\${}()|[\\]\\\\]/g, '\\\\$&') + '\\\\s*$', 'i')
                  : new RegExp(want.replace(/[.*+?^\${}()|[\\]\\\\]/g, '\\\\$&'), 'i');
    const nodes = [...document.querySelectorAll('button, a, [role=button], input[type=submit], label, div[tabindex], span[tabindex]')];
    const hits = [];
    for (const n of nodes) {
      const t = (n.innerText || n.value || '').trim();
      if (!t || t.length > 160 || !re.test(t)) continue;
      const r = n.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) continue;
      hits.push({ n, t, area: r.width * r.height });
    }
    if (!hits.length) return null;
    // deepest/most specific match wins: smallest text, then smallest box
    hits.sort((a, b) => (a.t.length - b.t.length) || (a.area - b.area));
    const { n } = hits[0];
    {
      const r = n.getBoundingClientRect();
      if (r.bottom < 0 || r.top > innerHeight) { n.scrollIntoView({ block: 'center' }); }
      const r2 = n.getBoundingClientRect();
      return { x: Math.round(r2.left + r2.width / 2), y: Math.round(r2.top + r2.height / 2), t: (n.innerText || n.value).trim() };
    }
  })()`);
  if (!rect) throw new Error(`no element matching "${text}"`);
  await click(rect.x, rect.y);
  return `clicked "${rect.t}" @ ${rect.x},${rect.y}`;
}

async function typeText(text, sel) {
  if (sel) {
    await evaluate(`(()=>{const e=document.querySelector(${JSON.stringify(sel)}); if(!e) return false; e.focus(); e.select&&e.select(); return true})()`);
    await sleep(120);
  }
  for (const ch of text) {
    await send('Input.dispatchKeyEvent', { type: 'keyDown', text: ch });
    await send('Input.dispatchKeyEvent', { type: 'keyUp', text: ch });
    await sleep(28);
  }
}

async function key(k) {
  const map = { Enter: 13, Tab: 9, Escape: 27, Backspace: 8, ArrowDown: 40, ArrowUp: 38 };
  const code = map[k] ?? k.charCodeAt(0);
  await send('Input.dispatchKeyEvent', { type: 'keyDown', key: k, code: k, windowsVirtualKeyCode: code, nativeVirtualKeyCode: code });
  await send('Input.dispatchKeyEvent', { type: 'keyUp', key: k, code: k, windowsVirtualKeyCode: code, nativeVirtualKeyCode: code });
}

// ---------- websocket (minimal server side, binary frames out only) ----------
function handshake(req, socket) {
  const key = req.headers['sec-websocket-key'];
  if (!key) { socket.destroy(); return; }
  const accept = crypto.createHash('sha1').update(key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest('base64');
  socket.write('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
    + `Sec-WebSocket-Accept: ${accept}\r\n\r\n`);
  socket.setNoDelay(true);
  viewers.add(socket);
  if (state.frame) sendFrame(socket, state.frame);
  socket.on('close', () => viewers.delete(socket));
  socket.on('error', () => viewers.delete(socket));
  socket.on('data', (d) => { if ((d[0] & 0x0f) === 0x8) { viewers.delete(socket); socket.destroy(); } });
}

function sendFrame(socket, buf) {
  if (socket.destroyed) { viewers.delete(socket); return; }
  const len = buf.length;
  let head;
  if (len < 126) { head = Buffer.from([0x82, len]); }
  else if (len < 65536) { head = Buffer.alloc(4); head[0] = 0x82; head[1] = 126; head.writeUInt16BE(len, 2); }
  else { head = Buffer.alloc(10); head[0] = 0x82; head[1] = 127; head.writeBigUInt64BE(BigInt(len), 2); }
  try { socket.write(Buffer.concat([head, buf])); } catch { viewers.delete(socket); }
}

// ---------- http ----------
const PAGE = `<!doctype html><html><head><meta charset="utf-8"><title>Live browser</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:#0b0d10;color:#e8e6df;
  font:13px/1.4 ui-monospace,"DejaVu Sans Mono","Liberation Mono",monospace}
#bar{display:flex;gap:12px;align-items:center;padding:9px 14px;border-bottom:1px solid #23272e;
  background:#101318;position:sticky;top:0;z-index:2}
#dot{width:8px;height:8px;border-radius:50%;background:#3ddc84;box-shadow:0 0 10px #3ddc84}
#dot.off{background:#e5484d;box-shadow:0 0 10px #e5484d}
#url{color:#8b949e;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1}
#meta{color:#6b7280;font-size:11px;white-space:nowrap}
#wrap{display:grid;place-items:center;padding:10px;height:calc(100% - 38px)}
canvas{max-width:100%;max-height:100%;background:#000;border:1px solid #23272e;border-radius:6px;
  box-shadow:0 18px 50px rgba(0,0,0,.55);image-rendering:auto;cursor:default}
</style></head><body>
<div id="bar"><span id="dot"></span><span><b>LIVE</b> browser</span><span id="url">connecting...</span>
<span id="meta">0 fps</span></div>
<div id="wrap"><canvas id="c" width="1280" height="800"></canvas></div>
<script>
const c=document.getElementById('c'),x=c.getContext('2d'),dot=document.getElementById('dot'),
      urlEl=document.getElementById('url'),meta=document.getElementById('meta');
let n=0,t=performance.now(),img=new Image(),pending=null,queue=false;
function draw(){ if(!pending) return; img.onload=()=>{ if(c.width!==img.width||c.height!==img.height){c.width=img.width;c.height=img.height;} x.drawImage(img,0,0); pending=null; queue=false; }; img.src=URL.createObjectURL(pending); pending=null; }
function connect(){
  const ws=new WebSocket((location.protocol==='https:'?'wss':'ws')+'://'+location.host+'/stream');
  ws.binaryType='blob';
  ws.onopen=()=>{dot.classList.remove('off')};
  ws.onclose=()=>{dot.classList.add('off');setTimeout(connect,1200)};
  ws.onmessage=(e)=>{ n++; if(queue) return; queue=true; pending=e.data; draw(); };
}
setInterval(()=>{const now=performance.now(),fps=Math.round(n*1000/(now-t));n=0;t=now;meta.textContent=fps?fps+' fps':'idle';},1000);setInterval(async()=>{try{const s=await (await fetch('/state')).json();urlEl.textContent=s.url+'  ·  '+s.title;}catch{}},1500);
c.addEventListener('click',async(ev)=>{
  const r=c.getBoundingClientRect(),sx=c.width/r.width,sy=c.height/r.height;
  await fetch('/cmd',{method:'POST',body:JSON.stringify({action:'click',x:Math.round((ev.clientX-r.left)*sx),y:Math.round((ev.clientY-r.top)*sy)})});
});
connect();
</script></body></html>`;

const server = http.createServer(async (req, res) => {
  if (req.url === '/' ) { res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' }); return res.end(PAGE); }
  if (req.url === '/state') {
    res.writeHead(200, { 'content-type': 'application/json' });
    return res.end(JSON.stringify({ ...state, frame: undefined, uptime_s: Math.round((Date.now() - state.started) / 1000), viewers: viewers.size }));
  }
  if (req.url === '/cmd' && req.method === 'POST') {
    let body = '';
    req.on('data', (d) => { body += d; });
    req.on('end', async () => {
      try {
        const c = JSON.parse(body || '{}');
        let out = null;
        if (c.action === 'goto') { await send('Page.navigate', { url: c.url }); await sleep(c.wait ?? 800); out = 'navigated'; }
        else if (c.action === 'clicktext') { out = await clickText(c.text, !!c.exact); }
        else if (c.action === 'click') { await click(c.x, c.y); out = `clicked ${c.x},${c.y}`; }
        else if (c.action === 'type') { await typeText(c.text, c.sel); out = `typed ${c.text.length} chars`; }
        else if (c.action === 'key') { await key(c.key); out = `key ${c.key}`; }
        else if (c.action === 'eval') { out = await evaluate(c.expr); }
        else if (c.action === 'shot') {
          const r = await send('Page.captureScreenshot', { format: 'jpeg', quality: 80 });
          fs.writeFileSync(c.path || '/tmp/watch-shot.jpg', Buffer.from(r.data, 'base64'));
          out = c.path || '/tmp/watch-shot.jpg';
        } else throw new Error(`unknown action ${c.action}`);
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ ok: true, result: out, url: state.url }));
      } catch (e) {
        res.writeHead(500, { 'content-type': 'application/json' });
        res.end(JSON.stringify({ ok: false, error: e.message }));
      }
    });
    return;
  }
  res.writeHead(404); res.end('no');
});

server.on('upgrade', (req, socket) => {
  if (req.url === '/stream') handshake(req, socket);
  else socket.destroy();
});

const shutdown = () => { try { chrome.kill('SIGTERM'); } catch {} process.exit(0); };
process.on('SIGINT', shutdown); process.on('SIGTERM', shutdown);

await connect().catch((e) => { console.error('cdp:', e.message); process.exit(1); });
try { await send('Page.startScreencast', { format: 'jpeg', quality: 62, maxWidth: W, maxHeight: H, everyNthFrame: 1 }); }
catch (e) { console.error('screencast:', e.message); }
setInterval(async () => { try { state.title = await evaluate('document.title'); } catch {} }, 2500);
server.listen(PORT, '0.0.0.0', () => console.log(`watch: http://0.0.0.0:${PORT}/  display ${DISPLAY} ${W}x${H}`));

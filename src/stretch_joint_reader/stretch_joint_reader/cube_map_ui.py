#!/usr/bin/env python3
"""Local web UI for cube_map.py: live camera view, cube net, steps and log.

Started by cube_map.py; open http://localhost:8765 while it runs. Standard library only.
The page polls /state.json and /view.jpg; nothing here talks to the robot.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2

STEPS = [('find', 'Find cube'), ('pick', 'Pick up'), ('show', 'Show faces'),
         ('classify', 'Classify'), ('place', 'Place back'), ('done', 'Done')]


class MapUI:
    def __init__(self, host='127.0.0.1', port=8765):
        self.lock = threading.Lock()
        self.jpg = None
        self.state = dict(step='find', status='starting', stickers={}, labels=None,
                          hidden=[], facelets=None, note='', counts=None, error=None,
                          log=[], started=time.time(), out_dir=None)
        ui = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):          # keep the terminal quiet
                pass

            def _send(self, code, body, ctype):
                self.send_response(code)
                self.send_header('Content-Type', ctype)
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.split('?')[0]
                if path in ('/', '/index.html'):
                    self._send(200, PAGE.encode(), 'text/html; charset=utf-8')
                elif path == '/state.json':
                    with ui.lock:
                        body = json.dumps(ui.state).encode()
                    self._send(200, body, 'application/json')
                elif path == '/view.jpg':
                    with ui.lock:
                        jpg = ui.jpg
                    if jpg is None:
                        self._send(204, b'', 'image/jpeg')
                    else:
                        self._send(200, jpg, 'image/jpeg')
                else:
                    self._send(404, b'not found', 'text/plain')

        self.server = ThreadingHTTPServer((host, port), Handler)
        self.url = f'http://{"localhost" if host in ("127.0.0.1", "0.0.0.0") else host}:{port}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    # ---------- updates from the mapping run ----------
    def set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def step(self, step, status=None):
        self.set(step=step, **({'status': status} if status else {}))

    def log(self, msg, level='info'):
        with self.lock:
            self.state['log'] = (self.state['log'] + [dict(t=time.strftime('%H:%M:%S'),
                                                            msg=msg, level=level)])[-80:]

    def frame(self, bgr, rotate=False, max_side=900):
        if bgr is None:
            return
        if rotate:
            bgr = cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE)
        s = max_side / max(bgr.shape[:2])
        if s < 1:
            bgr = cv2.resize(bgr, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode('.jpg', bgr, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ok:
            with self.lock:
                self.jpg = buf.tobytes()

    def close(self):
        self.server.shutdown()


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cube Mapper</title>
<style>
  :root {
    --bg: #0f1115; --panel: #171a21; --panel2: #1e222b; --line: #2a2f3a;
    --text: #e8eaef; --muted: #9aa1ae; --accent: #6ea8fe; --ok: #3fbf7f;
    --warn: #f0b429; --err: #ef5b5b; --empty: #262a33;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 15px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
  header { display: flex; align-items: center; justify-content: space-between;
           gap: 16px; padding: 18px 24px; border-bottom: 1px solid var(--line); flex-wrap: wrap; }
  h1 { font-size: 20px; margin: 0; letter-spacing: .2px; }
  .sub { color: var(--muted); font-size: 13px; }
  .live { display: inline-flex; align-items: center; gap: 8px; font-size: 13px; color: var(--muted); }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--ok);
         box-shadow: 0 0 0 0 rgba(63,191,127,.6); animation: pulse 1.6s infinite; }
  .dot.off { background: var(--muted); animation: none; }
  @keyframes pulse { 70% { box-shadow: 0 0 0 8px rgba(63,191,127,0); } 100% { box-shadow: 0 0 0 0 rgba(63,191,127,0); } }
  .steps { display: flex; gap: 8px; padding: 14px 24px; flex-wrap: wrap; border-bottom: 1px solid var(--line); }
  .chip { padding: 6px 12px; border-radius: 999px; background: var(--panel2); color: var(--muted);
          font-size: 13px; border: 1px solid var(--line); white-space: nowrap; }
  .chip.done { color: var(--ok); border-color: rgba(63,191,127,.35); }
  .chip.now { color: #fff; background: var(--accent); border-color: var(--accent); }
  main { display: grid; grid-template-columns: minmax(0, 1.1fr) minmax(0, 1fr); gap: 18px; padding: 18px 24px 28px; }
  @media (max-width: 980px) { main { grid-template-columns: 1fr; } }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 16px; min-width: 0; }
  .card h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .8px; color: var(--muted);
             margin: 0 0 12px; font-weight: 600; display: flex; justify-content: space-between; align-items: center; }
  .status { font-size: 16px; margin: 0 0 12px; }
  .cam { width: 100%; aspect-ratio: 4 / 3; background: #0b0d11; border-radius: 10px; overflow: hidden;
         display: flex; align-items: center; justify-content: center; }
  .cam img { width: 100%; height: 100%; object-fit: contain; }
  .cam .ph { color: var(--muted); font-size: 14px; }
  .net { display: grid; grid-template-columns: repeat(12, 1fr); grid-template-rows: repeat(9, 1fr);
         gap: 4px; width: 100%; max-width: 560px; margin: 4px auto 0; aspect-ratio: 12 / 9; }
  .st { border-radius: 5px; background: var(--empty); position: relative; display: flex;
        align-items: center; justify-content: center; font-weight: 700; font-size: 13px;
        color: rgba(0,0,0,.65); transition: background .35s ease; }
  .st.seen { box-shadow: inset 0 0 0 1px rgba(255,255,255,.15); }
  .st.hidden::after { content: "\00d7"; color: var(--err); font-size: 22px; font-weight: 400; }
  .st.center { outline: 2px solid rgba(255,255,255,.55); outline-offset: -2px; }
  .flabel { position: absolute; top: 2px; left: 4px; font-size: 10px; color: rgba(255,255,255,.7);
            text-shadow: 0 1px 2px rgba(0,0,0,.8); font-weight: 600; }
  .bar { height: 8px; background: var(--panel2); border-radius: 99px; overflow: hidden; margin: 14px 0 6px; }
  .bar > div { height: 100%; width: 0; background: linear-gradient(90deg, var(--accent), var(--ok)); transition: width .4s; }
  .row { display: flex; justify-content: space-between; color: var(--muted); font-size: 13px; }
  .facelets { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 14px;
              background: var(--panel2); border: 1px solid var(--line); border-radius: 10px;
              padding: 12px; word-break: break-all; letter-spacing: 1px; min-height: 44px; }
  .facelets.empty { color: var(--muted); letter-spacing: 0; font-family: inherit; }
  button { background: var(--panel2); color: var(--text); border: 1px solid var(--line);
           border-radius: 8px; padding: 6px 12px; font: inherit; font-size: 13px; cursor: pointer; }
  button:hover { border-color: var(--accent); }
  button:disabled { opacity: .45; cursor: default; }
  .counts { display: grid; grid-template-columns: repeat(6, 1fr); gap: 8px; margin-top: 12px; }
  .cnt { background: var(--panel2); border: 1px solid var(--line); border-radius: 10px; padding: 8px 6px; text-align: center; }
  .cnt b { display: block; font-size: 18px; }
  .cnt span { color: var(--muted); font-size: 12px; }
  .cnt.bad { border-color: var(--warn); }
  .note { margin-top: 10px; font-size: 13px; color: var(--muted); }
  .note.warn { color: var(--warn); } .note.err { color: var(--err); }
  .log { max-height: 260px; overflow: auto; font-size: 13px; }
  .log div { padding: 5px 0; border-bottom: 1px solid var(--line); display: flex; gap: 10px; }
  .log time { color: var(--muted); font-variant-numeric: tabular-nums; flex: none; }
  .log .warn { color: var(--warn); } .log .error { color: var(--err); }
  .stack { display: flex; flex-direction: column; gap: 18px; min-width: 0; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Cube Mapper</h1>
    <div class="sub">Stretch reads the cube's starting state — top face with the wrist camera, the rest with the head camera</div>
  </div>
  <div class="live"><span id="dot" class="dot"></span><span id="liveText">connecting…</span></div>
</header>
<div class="steps" id="steps"></div>
<main>
  <div class="stack">
    <section class="card">
      <h2>Camera <span id="elapsed" class="sub"></span></h2>
      <p class="status" id="status">Starting…</p>
      <div class="cam"><img id="cam" alt="" hidden><div class="ph" id="camPh">Waiting for the first frame…</div></div>
    </section>
    <section class="card">
      <h2>Activity</h2>
      <div class="log" id="log"></div>
    </section>
  </div>
  <div class="stack">
    <section class="card">
      <h2>Cube state <span class="sub" id="seen">0 / 54</span></h2>
      <div class="net" id="net"></div>
      <div class="bar"><div id="bar"></div></div>
      <div class="row"><span>Hidden stickers marked ×, face centers outlined</span><span id="pct">0%</span></div>
    </section>
    <section class="card">
      <h2>Facelets (URFDLB) <button id="copy" disabled>Copy</button></h2>
      <div class="facelets empty" id="facelets">Appears once all six faces are read.</div>
      <div class="counts" id="counts"></div>
      <div class="note" id="note"></div>
    </section>
  </div>
</main>
<script>
const STEPS = %STEPS%;
const FACES = "URFDLB";
const POS = {U:[1,0], L:[0,1], F:[1,1], R:[2,1], B:[3,1], D:[1,2]};
const net = document.getElementById('net');
const cells = {};
for (const f of FACES) for (let i = 0; i < 9; i++) {
  const d = document.createElement('div');
  d.className = 'st' + (i === 4 ? ' center' : '');
  d.style.gridColumn = POS[f][0] * 3 + (i % 3) + 1;
  d.style.gridRow = POS[f][1] * 3 + Math.floor(i / 3) + 1;
  if (i === 0) { const l = document.createElement('span'); l.className = 'flabel'; l.textContent = f; d.appendChild(l); }
  const t = document.createElement('span'); d.appendChild(t);
  net.appendChild(d); cells[f + i] = [d, t];
}
const stepsEl = document.getElementById('steps');
let lastLog = 0, lastImg = 0, failures = 0;
function setText(id, v) { document.getElementById(id).textContent = v; }
function render(s) {
  const idx = STEPS.findIndex(x => x[0] === s.step);
  stepsEl.innerHTML = STEPS.map((x, i) =>
    `<span class="chip ${i < idx || s.step === 'done' ? 'done' : (i === idx ? 'now' : '')}">${i < idx || s.step === 'done' ? '✓ ' : ''}${x[1]}</span>`).join('');
  setText('status', s.error ? '⚠ ' + s.error : s.status);
  const n = Object.keys(s.stickers).length;
  setText('seen', `${n} / 54`); setText('pct', Math.round(n / 54 * 100) + '%');
  document.getElementById('bar').style.width = (n / 54 * 100) + '%';
  const hidden = new Set(s.hidden);
  document.querySelectorAll('.flabel').forEach(l => l.hidden = !!s.labels);   // letters take over
  for (const f of FACES) for (let i = 0; i < 9; i++) {
    const [d, t] = cells[f + i], key = f + i, col = s.stickers[key];
    d.style.background = col || '';
    d.classList.toggle('seen', !!col);
    d.classList.toggle('hidden', !col && hidden.has(key));
    t.textContent = s.labels && s.labels[f] && s.labels[f][i] !== '?' ? s.labels[f][i] : '';
  }
  const fl = document.getElementById('facelets'), copy = document.getElementById('copy');
  if (s.facelets) { fl.textContent = s.facelets; fl.classList.remove('empty'); copy.disabled = false; }
  copy.onclick = () => navigator.clipboard && navigator.clipboard.writeText(s.facelets || '');
  const counts = document.getElementById('counts');
  counts.innerHTML = s.counts ? FACES.split('').map(f =>
    `<div class="cnt ${s.counts[f] === 9 ? '' : 'bad'}"><b>${s.counts[f]}</b><span>${f}</span></div>`).join('') : '';
  const note = document.getElementById('note');
  note.textContent = s.note || ''; note.className = 'note' + (s.note && /left as \?|incomplete|check/.test(s.note) ? ' warn' : '');
  if (s.log.length && s.log[s.log.length - 1].t + s.log.length !== lastLog) {
    lastLog = s.log[s.log.length - 1].t + s.log.length;
    const el = document.getElementById('log');
    el.innerHTML = s.log.slice().reverse().map(e => `<div class="${e.level}"><time>${e.t}</time><span>${e.msg.replace(/</g, '&lt;')}</span></div>`).join('');
  }
  const sec = Math.round(Date.now() / 1000 - s.started);
  setText('elapsed', `${Math.floor(sec / 60)}:${String(sec % 60).padStart(2, '0')}`);
}
async function tick() {
  try {
    const r = await fetch('state.json', {cache: 'no-store'});
    render(await r.json()); failures = 0;
    document.getElementById('dot').className = 'dot'; setText('liveText', 'live');
    const img = document.getElementById('cam');
    if (Date.now() - lastImg > 400) {
      lastImg = Date.now();
      const probe = new Image();
      probe.onload = () => { img.src = probe.src; img.hidden = false; document.getElementById('camPh').hidden = true; };
      probe.src = 'view.jpg?' + Date.now();
    }
  } catch (e) {
    failures++;
    document.getElementById('dot').className = 'dot off';
    setText('liveText', failures > 2 ? 'run finished or stopped' : 'reconnecting…');
  }
  setTimeout(tick, 500);
}
tick();
</script>
</body>
</html>
""".replace('%STEPS%', json.dumps(STEPS))

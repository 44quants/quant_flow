// QuantFlow SPA — router, flows, editor, live runs, schedule.
import { Graph } from '/static/graph.js';

const $ = (s, r = document) => r.querySelector(s);
const el = (tag, cls, html) => { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; };

const api = {
  async get(p) { const r = await fetch(p); return r.json(); },
  async send(p, method, body) {
    const r = await fetch(p, { method, headers: { 'content-type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
    return { status: r.status, data: await r.json().catch(() => ({})) };
  },
  post(p, b) { return this.send(p, 'POST', b); },
  put(p, b) { return this.send(p, 'PUT', b); },
  del(p) { return this.send(p, 'DELETE'); },
};

let models = [];
let vramState = {};

// ---------------------------------------------------------------- SSE
function subscribe(onEv) {
  const es = new EventSource('/api/events');
  es.onmessage = m => onEv(JSON.parse(m.data));
  return es;
}

// ---------------------------------------------------------------- shell
function askConfirm({ title, msg, ok = 'confirm' }) {
  return new Promise(res => {
    const w = document.createElement('div');
    w.className = 'modal-wrap';
    w.innerHTML = `<div class="modal"><h4>${esc(title)}</h4><p>${msg}</p>
      <div class="m-btns"><button class="go" data-x="0">cancel</button>
      <button class="go danger" data-x="1">${esc(ok)}</button></div></div>`;
    document.body.appendChild(w);
    const done = v => { w.remove(); document.removeEventListener('keydown', kd); res(v); };
    const kd = e => { if (e.key === 'Escape') done(false); if (e.key === 'Enter') done(true); };
    document.addEventListener('keydown', kd);
    w.onclick = e => {
      if (e.target === w) return done(false);
      const b = e.target.closest('[data-x]'); if (b) done(b.dataset.x === '1');
    };
  });
}

function askMsg({ title = 'notice', msg }) {
  return new Promise(res => {
    const w = document.createElement('div');
    w.className = 'modal-wrap';
    w.innerHTML = `<div class="modal"><h4>${esc(title)}</h4><p>${msg}</p>
      <div class="m-btns"><button class="go" data-x="1">ok</button></div></div>`;
    document.body.appendChild(w);
    const done = () => { w.remove(); document.removeEventListener('keydown', kd); res(); };
    const kd = e => { if (e.key === 'Escape' || e.key === 'Enter') done(); };
    document.addEventListener('keydown', kd);
    w.onclick = e => { if (e.target === w || e.target.closest('[data-x]')) done(); };
  });
}

function askInput({ title, msg = '', ok = 'ok', placeholder = '', pattern = null, hint = '' }) {
  return new Promise(res => {
    const w = document.createElement('div');
    w.className = 'modal-wrap';
    w.innerHTML = `<div class="modal"><h4>${esc(title)}</h4>
      ${msg ? `<p>${msg}</p>` : ''}
      <input class="m-in" spellcheck="false" autocomplete="off" placeholder="${esc(placeholder)}">
      <div class="m-err"></div>
      <div class="m-btns"><button class="go" data-x="0">cancel</button>
      <button class="go primary" data-x="1">${esc(ok)}</button></div></div>`;
    document.body.appendChild(w);
    const inp = w.querySelector('.m-in'), er = w.querySelector('.m-err');
    inp.focus();
    const done = v => { w.remove(); document.removeEventListener('keydown', kd); res(v); };
    const bad = t => { er.textContent = t; inp.classList.add('err'); };
    const submit = () => {
      const v = inp.value.trim();
      if (!v) return bad('required');
      if (pattern && !pattern.test(v)) return bad(hint || 'invalid value');
      done(v);
    };
    const kd = e => { if (e.key === 'Escape') done(null); if (e.key === 'Enter') submit(); };
    document.addEventListener('keydown', kd);
    w.onclick = e => {
      if (e.target === w) return done(null);
      const b = e.target.closest('[data-x]'); if (b) b.dataset.x === '1' ? submit() : done(null);
    };
    inp.oninput = () => { er.textContent = ''; inp.classList.remove('err'); };
  });
}

// lightweight bash highlighter — escape first, then one-pass tokenize
const BASH_TOK = /(#[^\n]*)|("(?:[^"\\\n]|\\[\s\S])*")|('[^'\n]*')|(\$\{[^}\n]*\}|\$\(|\$[A-Za-z_]\w*|\$[\d!@#?*\-])|\b(if|then|elif|else|fi|for|while|until|do|done|case|esac|in|function|select|time|coproc|echo|cd|exit|return|export|local|readonly|declare|typeset|set|unset|shift|trap|source|eval|exec|let|read|test|true|false|umask|alias|unalias)\b|(\b\d+(?:\.\d+)?\b)/g;
const BASH_CLS = ['tk-cm', 'tk-st', 'tk-st', 'tk-vr', 'tk-kw', 'tk-nm'];
const fmtDur = ms => { const s = Math.round(ms / 1000); return s >= 60 ? `${(s / 60) | 0}m${s % 60}s` : `${s}s`; };
function hlBash(src) {
  return esc(src).replace(BASH_TOK, (m, ...g) => {
    const i = g.findIndex(x => x != null && x === m);
    return i >= 0 && i < 6 ? `<span class="${BASH_CLS[i]}">${m}</span>` : m;
  });
}

function setNav(key, crumb) {
  document.querySelectorAll('#nav a').forEach(a => a.classList.toggle('active', a.dataset.nav === key));
  const c = $('#crumb'); if (c) c.innerHTML = crumb ? `<i>›</i>${crumb}` : '';
}

async function refreshVram() {
  vramState = await api.get('/api/vram');
  const v = $('#vram');
  if (!vramState.total_gb) { v.textContent = 'VRAM n/a'; return; }
  // prefer real hardware usage (nvidia-smi); fall back to the ollama estimate
  const used = vramState.used_real_gb ?? (vramState.total_gb - (vramState.free_gb ?? 0));
  const pct = Math.round(100 * used / vramState.total_gb);
  v.innerHTML = `VRAM <b>${used.toFixed(0)}</b>/${vramState.total_gb.toFixed(0)} GB <span class="meter"><i style="width:${pct}%"></i></span>`;
}

// ---------------------------------------------------------------- screens
async function viewFlows() {
  setNav('flows');
  const { flows } = await api.get('/api/flows');
  const page = $('#page');
  page.innerHTML = `<div class="screen"><h1>Flows</h1><div class="flow-cards" id="cards"></div>
    <div style="margin-top:16px"><button class="primary" id="newflow">+ new flow</button></div></div>`;
  const cards = $('#cards');
  for (const f of flows) {
    const c = el('div', 'fcard');
    c.dataset.flow = f.id;
    c.innerHTML = `<h3>${esc(f.name || f.id)}</h3>
      <div class="meta">${f.id} · ${f.n_nodes ?? '?'} nodes</div>
      <div class="kinds">${(f.kinds || []).map(k => `<span>${k}</span>`).join('')}</div>
      ${f.schedule ? `<div class="sched">⏱ ${f.schedule}</div>` : ''}
      ${f.errors?.length ? `<div class="err">${f.errors.length} error(s)</div>` : ''}
      <div class="live-slot"></div>
      <div class="row">
        <button class="go" data-act="edit">open</button>
        ${f.errors?.length ? '' : '<button class="go" data-act="run">▶ run</button>'}
        <button class="go danger" data-act="del">delete</button>
      </div>`;
    c.onclick = async ev => {
      const act = ev.target.dataset?.act;
      if (act === 'edit') location.hash = `#/flow/${f.id}`;
      if (act === 'run') { await api.post(`/api/flows/${f.id}/run`); location.hash = '#/runs'; }
      if (act === 'del' && await askConfirm({ title: 'delete flow?', ok: 'delete',
        msg: `Removes <b>${esc(f.id)}</b> and its yaml from the flow store. Runs history is kept.` })) {
        await api.del(`/api/flows/${f.id}`); viewFlows(); }
    };
    cards.appendChild(c);
  }
  const paintLive = async () => {
    let live = {};
    try {
      const { runs } = await api.get('/api/runs');
      for (const r of runs || []) if (r.status === 'running') live[r.flow_id] = r;
    } catch { return; }
    for (const c of cards.children) {
      const r = live[c.dataset.flow], slot = c.querySelector('.live-slot');
      if (!slot) continue;
      slot.innerHTML = r
        ? `<a class="live-run" href="#/run/${r.id}"><span class="pdot"></span>running · ${fmtDur(Date.now() - Date.parse(r.created_at))}</a>` : '';
    }
  };
  $('#newflow').onclick = async () => {
    const id = await askInput({ title: 'new flow', ok: 'create', placeholder: 'my-flow',
      pattern: /^[a-zA-Z][a-zA-Z0-9_-]*$/, hint: 'slug: start with a letter, then letters, digits, - or _' });
    if (!id) return;
    const flow = { id, name: id, nodes: [{ id: 'first-step', kind: 'script', run: 'echo hello', x: 200, y: 120 }], edges: [] };
    const r = await api.put(`/api/flows/${id}`, { flow });
    if (r.data.ok) location.hash = `#/flow/${id}`;
    else askMsg({ title: 'could not create flow', msg: esc((r.data.errors || ['save failed']).join('<br>')) });
  };
  paintLive();
  const t = setInterval(paintLive, 4000);
  return () => clearInterval(t);
}

async function viewRuns() {
  setNav('runs');
  const page = $('#page');
  page.innerHTML = `<div class="screen"><h1>Runs</h1><div id="rwrap"></div></div>`;
  const paint = async () => {
    const { runs, active } = await api.get('/api/runs');
    const w = $('#rwrap');
    if (!runs.length) { w.innerHTML = '<p class="muted">no runs yet</p>'; return; }
    w.innerHTML = `<table class="rtable"><tr><th>run</th><th>status</th><th>time</th><th>started</th><th>finished</th><th></th></tr>
      ${runs.map(r => `<tr>
        <td><a href="#/run/${r.id}">${esc(r.flow_name || r.flow_id)}</a><span class="runsub">${r.id.slice(0, 12)}</span></td>
        <td><span class="st ${r.status}">${r.status}</span></td>
        <td class="rundur">${fmtDur((Date.parse(r.finished_at || '') || Date.now()) - Date.parse(r.created_at))}</td>
        <td>${r.created_at.slice(0, 19).replace('T', ' ')}</td>
        <td>${(r.finished_at || '—').slice(0, 19).replace('T', ' ')}</td>
        <td>${active.includes(r.id) ? `<button class="go danger" data-stop="${r.id}">■ stop</button>` : ''}</td>
      </tr>`).join('')}</table>`;
    w.querySelectorAll('[data-stop]').forEach(b => b.onclick = async () => {
      if (await askConfirm({ title: 'stop run?', ok: '■ stop',
        msg: `Kills run <b>${esc(b.dataset.stop)}</b> — the running node's process group is terminated, remaining nodes are skipped.` })) {
        await api.post(`/api/runs/${b.dataset.stop}/stop`); paint(); }
    });
  };
  await paint();
  const es = subscribe(ev => { if (ev.type?.startsWith('run_') || ev.type === 'node_end') paint(); });
  const tick = setInterval(paint, 5000);  // running rows: the time column ticks
  return () => { es.close(); clearInterval(tick); };
}

async function viewRun(id) {
  setNav('runs', `run <b>${esc(id)}</b>`);
  const page = $('#page');
  page.innerHTML = `<div id="runview"><div id="canvas-wrap"><svg id="canvas"></svg><svg id="minimap"></svg></div><div id="runlog"></div><div id="monitor"></div></div>`;
  if (localStorage['qf.runlogW']) $('#runlog').style.width = localStorage['qf.runlogW'];
  $('#runlog').addEventListener('click', async e => {  // delegated — survives shell() rewrites
    if (!e.target.closest('#hdr-stop')) return;
    if (await askConfirm({ title: 'stop run?', ok: '■ stop',
      msg: `Kills run <b>${esc(id)}</b> — the running node's process group is terminated, remaining nodes are skipped.` })) {
      await api.post(`/api/runs/${id}/stop`); load();
    }
  });
  const mon = new Monitor($('#monitor'));
  mon.start();
  const g = new Graph($('#canvas'), { editable: false,
    onSelect: sel => sel?.type === 'node' ? pin(sel.id) : unpin() });

  let flowSpec = null, pinned = null, stick = true, hdr = '';
  let runStart = 0, runEnd = 0;      // run window for the header timer
  let focus = null, manual = false;        // which node's log the trace tails
  const offsets = {}, startedAt = {};      // nid -> next line / start ms
  const t0 = Date.now();
  const nidColors = {};
  const ncol = nid => nidColors[nid] ??=
    `hsl(${[...nid].reduce((h, c) => (h * 31 + c.charCodeAt(0)) % 360, 7)} 70% 62%)`;

  function sev(t) {
    if (/\b(error|failed?|fatal|traceback|denied|refused)\b/i.test(t)) return 'err';
    if (/\bwarn(ing)?\b/i.test(t)) return 'warn';
    if (/\b(ok|success|done|completed|pushed|settled)\b/i.test(t)) return 'ok';
    return '';
  }
  function pushLn(cls, nid, text, ts) {
    const t = $('#trace'); if (!t) return;
    const time = ts || new Date().toTimeString().slice(0, 8);
    const div = el('div', `ln ${cls}`);
    if (nid) div.dataset.nid = nid;
    div.innerHTML = `<span class="lt">${time}</span>` +
      (nid ? `<span class="ntag" style="color:${ncol(nid)}">${esc(nid)}</span>` : '') +
      `<span class="lmsg">${esc(text)}</span>`;
    t.appendChild(div);
    while (t.children.length > 4000) t.firstChild.remove();
    if (stick) t.scrollTop = t.scrollHeight;
  }
  const backbuf = [];
  function feed(cls, nid, text, ts) {
    backbuf.push({ cls, nid, text, ts });
    if (backbuf.length > 6000) backbuf.shift();
    if (!pinned || nid === pinned) pushLn(cls, nid, text, ts);
  }
  function shell() {
    const rl = $('#runlog');
    rl.innerHTML = `<div class="rsz" title="drag to resize"></div><div class="loghdr">${hdr}</div>` +
      (pinned ? `<div class="pinbar"><button class="go" id="unpin">⟲ live</button><span>pinned · <b>${esc(pinned)}</b></span></div>` : '') +
      `<div id="trace"></div>`;
    rl.querySelector('.rsz').onmousedown = e => {
      e.preventDefault(); e.target.classList.add('on');
      const mv = ev => rl.style.width =
        Math.round(Math.min(innerWidth * .8, Math.max(240, innerWidth - ev.clientX))) + 'px';
      document.addEventListener('mousemove', mv);
      document.addEventListener('mouseup', () => {
        e.target.classList.remove('on');
        document.removeEventListener('mousemove', mv);
        localStorage['qf.runlogW'] = rl.style.width;
      }, { once: true });
    };
    const t = $('#trace');
    t.onscroll = () => { stick = t.scrollHeight - t.scrollTop - t.clientHeight < 60; };
    t.onclick = ev => {
      const ln = ev.target.closest('.ln');
      if (ln?.dataset.nid) toggleX(ln);
    };
    if (pinned) $('#unpin').onclick = unpin;
  }
  // click a trace line → unfold that node's full log right under it
  async function toggleX(ln) {
    if (ln._xp) { ln._xp.remove(); ln._xp = null; ln.classList.remove('xp-open'); return; }
    const nid = ln.dataset.nid;
    const xp = el('div', 'lnxp');
    xp.style.borderColor = ncol(nid);
    xp.textContent = '…';
    ln.after(xp); ln._xp = xp; ln.classList.add('xp-open');
    try {
      const r = await api.get(`/api/runs/${id}/logs/${nid}?offset=0`);
      const lines = r.lines ?? (r.log ? r.log.split('\n') : []);
      const ANSI = /\x1b\[[0-9;]*[a-zA-Z]/g;
      const body = lines
        .map(l => l.replace(ANSI, '').replace(/\s+$/, ''))
        .filter(l => l && !l.startsWith('$ bwrap ') && !l.startsWith('# cwd='))
        .map(l => `<div class="l ${sev(l)}">${esc(l)}</div>`).join('');
      xp.innerHTML = body || '(log empty)';
    } catch (e) { xp.textContent = `log unavailable: ${e.message}`; }
  }
  function replay() {
    backbuf.forEach(b => pushLn(b.cls, b.nid, b.text, b.ts));
    const t = $('#trace'); if (t) t.scrollTop = t.scrollHeight;
  }

  // incremental tail of the focused node's log — the file is the replay
  // buffer, so a late-joining page still sees the step's whole output
  async function tail(nid) {
    nid = nid || focus;
    if (!nid) return;
    const off = offsets[nid] ?? 0;
    const r = await api.get(`/api/runs/${id}/logs/${nid}?offset=${off}`);
    const lines = r.lines ?? (r.log ? r.log.split('\n').slice(off) : null);
    if (lines && lines.length) {
      const ANSI = /\x1b\[[0-9;]*[a-zA-Z]/g;
      for (const raw of lines) {
        const l = raw.replace(ANSI, '').replace(/\s+$/, '');
        if (l.startsWith('$ bwrap ') || l.startsWith('# cwd=')) continue;  // plumbing header
        feed(sev(l), nid, l);
      }
      offsets[nid] = r.total;
    }
  }
  function pin(nid) {
    pinned = nid; manual = true; focus = nid;
    backbuf.length = 0; offsets[nid] = 0;
    shell();
    feed('ev dim', '', `─── log: ${nid} ───`);
    tail(nid);
  }
  function unpin() { if (!pinned) return; pinned = null; manual = false;
    focus = null; shell(); replay(); }

  async function load() {
    const d = await api.get(`/api/runs/${id}`);
    if (!flowSpec) {
      flowSpec = JSON.parse(d.run.spec_json || '{}');
      g.loadSpec({ nodes: flowSpec.nodes || [], edges: flowSpec.edges || [] });
    }
    const states = d.status?.nodes || {};
    let runningNid = null;
    for (const [nid, ns] of Object.entries(states)) {
      g.setNodeState(nid, ns.status);
      if (ns.status === 'running') { runningNid = nid; if (!startedAt[nid]) startedAt[nid] = Date.parse(ns.started_at || '') || Date.now(); }
    }
    const done = !['running', 'queued', 'pending'].includes(d.run.status);
    runStart = Date.parse(d.run.created_at) || t0;
    runEnd = done && d.run.finished_at ? Date.parse(d.run.finished_at) : 0;
    const el_ = Math.max(0, ((runEnd || Date.now()) - runStart) / 1000 | 0);
    const cur = focus ? `<span class="lh-focus">watching <b style="color:${ncol(focus)}">${esc(focus)}</b>${startedAt[focus] && !done ? ' ' + fmtDur(Date.now() - startedAt[focus]) : ''}</span>` : '';
    const stopBtn = done ? '' : `<button class="go danger lh-stop" id="hdr-stop" title="kill this run">■ stop</button>`;
    const fname = d.run.flow_name || d.run.flow_id;
    if (!load.named) { load.named = true; setNav('runs', `run <b>${esc(fname)}</b>`); }
    hdr = `<div class="lh-top"><span class="lh-id">run <b>${esc(fname)}</b></span><span class="st ${d.run.status}">${d.run.status}</span>` +
      `<span class="lh-right"><span class="elapsed">${(el_ / 60) | 0}:${String(el_ % 60).padStart(2, '0')}</span>${stopBtn}</span></div>` +
      `<div class="lh-sub">${esc(id)}${cur ? ' · ' + cur : ''}</div>`;
    if (!$('#trace')) { shell(); replay(); } else $('.loghdr').innerHTML = hdr;
    if (!load.seeded) {
      load.seeded = true;
      for (const n of (d.nodes || []).slice().sort((a, b) =>
        String(a.finished_at || '').localeCompare(String(b.finished_at || '')))) {
        const ts = (n.finished_at || n.started_at || '').slice(11, 19);
        const dur = JSON.parse(n.detail_json || '{}').duration_s;
        if (n.status === 'done') feed('ev ok', n.node_id, `✓ done${dur != null ? ' ' + fmtDur(dur * 1000) : ''}`, ts);
        else if (n.status === 'failed') feed('ev err', n.node_id, `✕ failed${dur != null ? ' ' + fmtDur(dur * 1000) : ''}`, ts);
        else if (n.status === 'running') feed('ev run', n.node_id, '▸ running…', ts);
        else if (n.status === 'skipped') feed('ev dim', n.node_id, '⊘ skipped', ts);
      }
      // auto-focus whatever is running — its log streams in
      if (runningNid && !manual) { focus = runningNid; tail(runningNid); }
    }
    if (runningNid && !manual && !focus) { focus = runningNid; tail(runningNid); }
  }
  await load();
  const tick = setInterval(() => {
    const e = $('.loghdr .elapsed');
    if (e && runStart) { const s = (((runEnd || Date.now()) - runStart) / 1000) | 0; e.textContent = `${(s / 60) | 0}:${String(s % 60).padStart(2, '0')}`; }
    if (focus) tail();
  }, 1500);
  const es = subscribe(ev => {
    if (ev.run_id && ev.run_id !== id) return;
    if (ev.type === 'node_start') {
      g.setNodeState(ev.node, 'running');
      startedAt[ev.node] = Date.now();
      feed('ev run', ev.node, '▸ started');
      if (!manual) { focus = ev.node; tail(ev.node); }
    }
    if (ev.type === 'node_end') {
      g.setNodeState(ev.node, ev.status);
      const dur = startedAt[ev.node] ? ' ' + fmtDur(Date.now() - startedAt[ev.node]) : '';
      feed(ev.status === 'done' ? 'ev ok' : ev.status === 'skipped' ? 'ev dim' : 'ev err',
        ev.node, `${ev.status === 'done' ? '✓' : ev.status === 'skipped' ? '⊘' : '✕'} ${ev.status}${dur}`);
      if (focus === ev.node) setTimeout(() => tail(ev.node), 1500);  // flush trailing output
      load();
    }
    if (ev.type === 'warn') feed('ev warn', ev.node, `⚠ ${ev.msg || ''}`);
    if (ev.type === 'run_done') { feed('ev fin', '', `■ run ${ev.status || 'done'}`); load(); }
  });
  return () => { es.close(); mon.stop(); clearInterval(tick); };
}

// ---------------------------------------------------------------- btop monitor
class Monitor {
  constructor(box) {
    this.box = box;
    this.timer = null;
    this.hist = { g0: [], g1: [], cpu: [], rx: [], tx: [] };
  }
  start() { this.tick(); this.timer = setInterval(() => this.tick(), 2000); }
  stop() { clearInterval(this.timer); this.timer = null; }
  async tick() {
    let s;
    try { s = await api.get('/api/sys'); } catch { return; }
    this.render(s);
  }
  spark(vals, max, color) {
    if (vals.length < 2) return '';
    const W = 120, H = 14, pts = vals.slice(-30);
    const step = W / (pts.length - 1 || 1);
    const p = pts.map((v, i) => `${(i * step).toFixed(1)},${(H - Math.min(1, v / max) * H).toFixed(1)}`).join(' ');
    return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><polyline points="${p}" fill="none" stroke="${color}" stroke-width="1.5"/></svg>`;
  }
  gauge(pct, cls = '') {
    return `<div class="gauge ${cls}"><i style="width:${Math.min(100, pct)}%"></i></div>`;
  }
  render(s) {
    const h = [];
    for (const gp of s.gpus || []) {
      const key = 'g' + gp.index;
      this.hist[key] = this.hist[key] || [];
      this.hist[key].push(gp.util_pct);
      const cls = gp.util_pct > 85 ? 'hot' : gp.util_pct > 50 ? 'warm' : '';
      h.push(`<div class="mon"><h5>gpu${gp.index} · ${Math.round(gp.temp_c)}°c · ${Math.round(gp.power_w)}w</h5>
        <div class="big">${Math.round(gp.util_pct)}%</div>${this.gauge(gp.util_pct, cls)}
        <div class="row2"><span>vram</span><span class="v">${gp.mem_used_gb.toFixed(1)}/${gp.mem_total_gb}G</span></div>
        ${this.gauge(100 * gp.mem_used_gb / gp.mem_total_gb)}
        ${this.spark(this.hist[key], 100, 'var(--cyan)')}</div>`);
    }
    if (s.cpu_pct != null) {
      this.hist.cpu.push(s.cpu_pct);
      h.push(`<div class="mon"><h5>cpu · ram</h5>
        <div class="big">${Math.round(s.cpu_pct)}%</div>${this.gauge(s.cpu_pct, s.cpu_pct > 85 ? 'hot' : '')}
        <div class="row2"><span>mem</span><span class="v">${(s.mem?.used_gb || 0).toFixed(1)}/${s.mem?.total_gb}G</span></div>
        ${this.gauge(100 * (s.mem?.used_gb || 0) / (s.mem?.total_gb || 1))}
        ${this.spark(this.hist.cpu, 100, 'var(--cyan)')}</div>`);
    }
    const rx = s.net?.rx_kbs ?? 0, tx = s.net?.tx_kbs ?? 0;
    this.hist.rx.push(rx); this.hist.tx.push(tx);
    const fmt = k => k > 1024 ? (k / 1024).toFixed(1) + 'M' : k.toFixed(0) + 'K';
    const fmb = m => (m ?? 0).toFixed(2);
    h.push(`<div class="mon"><h5>net · disk</h5>
      <div class="row2"><span>↓ rx</span><span class="v">${fmt(rx)}/s</span></div>
      <div class="row2"><span>↑ tx</span><span class="v">${fmt(tx)}/s</span></div>
      <div class="row2"><span>disk r</span><span class="v">${fmb(s.disk?.r_mbs)}M/s</span></div>
      <div class="row2"><span>disk w</span><span class="v">${fmb(s.disk?.w_mbs)}M/s</span></div>
      ${this.spark(this.hist.rx, Math.max(100, ...this.hist.rx), 'var(--accent)')}</div>`);
    const oc = (s.ollama || []).map(m =>
      `<span class="oc">${esc(m.name.split(':')[0])} · ${m.vram_gb}G</span>`).join('') || '<span class="muted">idle</span>';
    h.push(`<div class="mon grow"><h5>ollama resident</h5><div>${oc}</div></div>`);
    this.box.innerHTML = h.join('');
  }
}

function cronDesc(expr) {
  const f = String(expr || '').trim().split(/\s+/);
  if (f.length !== 5) return null;
  const [m, h, dom, mon, dow] = f, pad = s => String(s).padStart(2, '0');
  const days = ['sunday', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday'];
  const fixed = s => /^\d+$/.test(s);
  if (dom === '*' && mon === '*') {
    if (fixed(m) && fixed(h)) {
      if (dow === '*') return `daily at ${pad(h)}:${pad(m)}`;
      if (fixed(dow)) return `every ${days[+dow % 7]} at ${pad(h)}:${pad(m)}`;
    }
    if (m === '*' && h === '*') return 'every minute';
    const mm = m.match(/^\*\/(\d+)$/), hh = h.match(/^\*\/(\d+)$/);
    if (mm && h === '*') return `every ${mm[1]} minutes`;
    if (fixed(m) && hh) return `every ${hh[1]} hours at :${pad(m)}`;
  }
  return null;
}
function relTime(iso) {
  const ms = new Date(iso) - Date.now();
  if (!isFinite(ms)) return '';
  if (ms < 0) return 'overdue';
  const mn = Math.round(ms / 6e4), h = (mn / 60) | 0, d = (h / 24) | 0;
  return d ? `in ${d}d ${h % 24}h` : h ? `in ${h}h ${mn % 60}m` : `in ${mn}m`;
}
async function viewSchedule() {
  setNav('schedule');
  const { schedules } = await api.get('/api/schedules');
  $('#page').innerHTML = `<div class="screen"><h1>Schedule</h1>
    ${schedules.length ? `<div class="cards">${schedules.map(s => `
      <a class="fcard scard" href="#/flow/${esc(s.flow)}">
        <h3>${esc(s.flow)}</h3>
        <div class="scard-when">${esc(cronDesc(s.schedule) || 'custom schedule')}</div>
        <div class="kinds"><span class="cron">${esc(s.schedule)}</span></div>
        <div class="scard-next">${s.next_fire
          ? `next fire <b>${esc(s.next_fire.slice(0, 19).replace('T', ' '))}</b> <span class="muted">· ${esc(relTime(s.next_fire))}</span>`
          : '<span class="muted">no upcoming fire — check the cron expression</span>'}</div>
      </a>`).join('')}</div>`
      : `<div class="fcard scard-empty empty-state">
         <img class="empty-mark" src="/static/logo.svg" alt="">
         <div class="empty-title">nothing scheduled yet</div>
         <div class="meta">add a cron line to a flow spec, e.g. <code>schedule: "0 7 * * *"</code> for daily at 07:00 — the daemon picks it up on the next scheduler tick</div></div>`}</div>`;
}

// ---------------------------------------------------------------- editor
async function viewEditor(fid) {
  setNav('flows', `edit <b>${esc(fid)}</b>`);
  const d = await api.get(`/api/flows/${fid}`);
  if (!d.flow) { $('#page').innerHTML = `<div class="screen"><h1>${fid}</h1><p class="err">${(d.errors || ['not found']).join('<br>')}</p></div>`; return; }
  const flow = d.flow;

  $('#page').innerHTML = `
    <div id="editor">
      <div id="flowbar">
        <span id="fb-id">${esc(flow.id)}</span>
        <div id="flow-props"></div>
        <span class="fb-gap"></span>
        <button class="primary" id="save">save</button>
        <button class="go" id="run">▶ run</button>
        <span class="status${d.errors?.length ? ' err' : ''}" id="vstatus">${d.errors?.length ? 'invalid' : 'unchanged'}</span>
      </div>
      <div id="blocksbar">
        <button class="go" id="quants-fold"><span class="caret">▾</span>quants</button><div id="pal-models"></div>
        <span class="blk-lab">nodes</span>
        <div class="pal-item" data-new="script">≡ script<div class="sub">shell</div></div>
        <div class="pal-item" data-new="fork">▬ fork<div class="sub">fan out</div></div>
        <div class="pal-item" data-new="join">▬ join<div class="sub">reconverge</div></div>
        <div id="pull-zone"></div>
      </div>
      <div id="ed-main">
        <div id="canvas-wrap"><svg id="canvas"></svg><svg id="minimap"></svg></div>
        <aside id="props"><div class="rsz" title="drag to resize"></div><h4>properties</h4><div id="pbody" class="muted">select a node</div></aside>
      </div>
    </div>`;
    const propsEl = $('#props'), prsz = $('#props .rsz');
    if (localStorage['qf.propsW']) propsEl.style.width = localStorage['qf.propsW'];
    prsz.onmousedown = e => {
      e.preventDefault(); prsz.classList.add('on');
      const mv = ev => propsEl.style.width =
        Math.round(Math.min(innerWidth * .6, Math.max(200, innerWidth - ev.clientX))) + 'px';
      document.addEventListener('mousemove', mv);
      document.addEventListener('mouseup', () => {
        prsz.classList.remove('on');
        document.removeEventListener('mousemove', mv);
        localStorage['qf.propsW'] = propsEl.style.width;
      }, { once: true });
    };

  const g = new Graph($('#canvas'), {
    onSelect: sel => paintProps(sel),
    onChange: () => { const vs = $('#vstatus'); vs.textContent = '● modified'; vs.className = 'status mod'; $('#save').disabled = false; },
  });
  g.loadSpec(flow);
  g.fitView();
  paintFlowProps(flow);
  paintPalette();
  paintProps(null);
  $('#save').disabled = true;  // unchanged until first edit
  paletteRepaint = paintPalette;
  pollPulls();  // pick up pulls already in flight

  const bb = $('#blocksbar'), foldBtn = $('#quants-fold');
  const setFold = on => {
    bb.classList.toggle('qf-folded', on);
    foldBtn.querySelector('.caret').textContent = on ? '▸' : '▾';
    try { localStorage.setItem('qf.quantsFolded', on ? '1' : '0'); } catch {}
  };
  foldBtn.onclick = () => setFold(!bb.classList.contains('qf-folded'));
  try { setFold(localStorage.getItem('qf.quantsFolded') !== '0'); } catch {}

  let uid = 0;
  function paintPalette() {
    const pm = $('#pal-models');
    pm.innerHTML = models.length ? '' : '<div class="muted" style="font-size:11px">ollama unreachable</div>';
    for (const m of models) {
      const it = el('div', 'pal-item');
      it.dataset.new = 'agent';
      it.dataset.model = m.name;
      it.innerHTML = `⟩ ${esc(m.name.split(':')[0])}<span class="gb">${m.footprint_gb}G</span><div class="sub">${m.name.split(':')[1] || ''} · ${m.quant}</div>`;
      pm.appendChild(it);
    }
    $('#pull-zone').innerHTML = `
      <div id="pull-box">
        <span class="pprompt">⟩</span>
        <input id="pull-name" placeholder="pull quant — try 'qwen3'" autocomplete="off" spellcheck="false">
        <button class="go" id="pull-btn">pull</button>
        <div id="pull-suggest" hidden></div>
      </div>
      <div id="pulls"></div>`;
    wirePullSuggest();
    $('#pull-btn').onclick = async () => {
      const name = $('#pull-name').value.trim();
      if (!name) return;
      const r = await api.post('/api/models/pull', { name });
      if (r.data.error) { showPullErr(name, r.data.error); return; }
      $('#pull-name').value = '';
      pollPulls();
    };
    document.querySelectorAll('.pal-item').forEach(item => {
      item.addEventListener('pointerdown', ev => {
        ev.preventDefault();
        const ghost = item.cloneNode(true);
        ghost.style.cssText = 'position:fixed;z-index:99;opacity:.7;pointer-events:none;width:190px';
        document.body.appendChild(ghost);
        const move = e2 => { ghost.style.left = e2.clientX - 95 + 'px'; ghost.style.top = e2.clientY - 18 + 'px'; };
        move(ev);
        const up = e2 => {
          ghost.remove();
          window.removeEventListener('pointermove', move);
          window.removeEventListener('pointerup', up);
          const r = $('#canvas').getBoundingClientRect();
          if (e2.clientX < r.left || e2.clientX > r.right || e2.clientY < r.top || e2.clientY > r.bottom) return;
          const p = { x: (e2.clientX - r.left - g.view.tx) / g.view.s - 88, y: (e2.clientY - r.top - g.view.ty) / g.view.s - 29 };
          const kind = item.dataset.new;
          const id = `${kind === 'agent' ? 'quant' : kind}-${++uid}${Date.now() % 1000}`;
          g.addNode(id, kind, Math.round(p.x), Math.round(p.y),
            kind === 'agent' ? { model: item.dataset.model, prompt: '' } :
            kind === 'script' ? { run: 'echo hello' } : {});
          g.sel = { type: 'node', id }; paintProps(g.sel); g.render();
        };
        window.addEventListener('pointermove', move);
        window.addEventListener('pointerup', up);
      });
    });
  }

  function paintFlowProps(f) {
    $('#flow-props').innerHTML = `
      <label class="fb-f">name <input id="f-name" value="${esc(f.name)}"></label>
      <label class="fb-f">vram <input id="f-vram" type="number" value="${f.vram_gb || ''}" placeholder="auto" title="vram_gb budget, empty = auto"></label>
      <label class="fb-f">cron <input id="f-sched" value="${esc(f.schedule || '')}" placeholder="0 7 * * *"></label>
      <label class="fb-f">on_fail <select id="f-onfail"><option>stop</option><option ${f.on_fail === 'continue' ? 'selected' : ''}>continue</option></select></label>`;
    $('#flow-props').onchange = () => g.onChange();
  }

  function paintProps(sel) {
    const pb = $('#pbody');
    if (!sel) {  // flow-level view: description (editable) + facts
      const kinds = {};
      for (const n of g.nodes.values()) if (n.kind !== 'start' && n.kind !== 'end') kinds[n.kind] = (kinds[n.kind] || 0) + 1;
      pb.className = 'flowview';
      pb.innerHTML = `
        <div class="field"><label>flow</label><div class="fflow">${esc(flow.name)}</div></div>
        <div class="field fdesc"><label>description</label><textarea id="pf-desc" placeholder="what does this flow do?">${esc(flow.description || '')}</textarea></div>
        <div class="fmeta">
          <div><span>id</span><b>${esc(flow.id)}</b></div>
          <div><span>nodes</span><b>${Object.entries(kinds).map(([k, v]) => `${v} ${k}`).join(' · ') || '0'}</b></div>
          <div><span>schedule</span><b>${flow.schedule ? esc(flow.schedule) : '—'}</b></div>
          <div><span>vram</span><b>${flow.vram_gb ? flow.vram_gb + ' GB' : 'auto'}</b></div>
          <div><span>on_fail</span><b>${esc(flow.on_fail || 'stop')}</b></div>
        </div>`;
      $('#pf-desc').oninput = () => { flow.description = $('#pf-desc').value; g.onChange(); };
      return;
    }
    if (sel.type === 'edge') {
      pb.className = '';
      pb.innerHTML = `<div class="field"><label>edge</label><div>${sel.a} → ${sel.b}</div></div>
        <div class="actions"><button class="go danger" id="del-edge">delete edge</button></div>`;
      $('#del-edge').onclick = () => { g.removeEdge(sel.a, sel.b); g.sel = null; g.render(); paintProps(null); };
      return;
    }
    const n = g.nodes.get(sel.id);
    if (!n) { paintProps(null); return; }
    pb.className = '';
    const p = n.props;
    if (n.kind === 'start' || n.kind === 'end') { pb.innerHTML = `<span class="muted">terminal ${n.kind}</span>`; return; }
    if (n.kind === 'fork' || n.kind === 'join') {
      pb.innerHTML = `<div class="field"><label>id</label><input id="p-id" value="${n.id}"></div>
        <div class="field"><label>note</label><input id="p-note" value="${esc(p.note || '')}"></div>
        <div class="actions"><button class="go danger" id="del-node">delete</button></div>`;
      bindProps(n, ['id', 'note']);
      return;
    }
    const curModel = p.model || '', stripped = curModel.replace(/^ollama\//, '');
    const known = models.some(m => m.name === stripped) || !curModel;
    pb.innerHTML = `
      <div class="field"><label>id</label><input id="p-id" value="${n.id}"></div>
      ${n.kind === 'agent' ? `
        <div class="field"><label>model</label><select id="p-model">
          <option value="">— agent default —</option>
          ${curModel && !known ? `<option value="${esc(curModel)}" selected>${esc(curModel)} (saved)</option>` : ''}
          ${models.map(m => `<option value="ollama/${m.name}" ${m.name === stripped ? 'selected' : ''}>ollama/${m.name}</option>`).join('')}
        </select></div>
        <div class="field"><label>agent (persona)</label><input id="p-agent" value="${esc(p.agent || '')}"></div>
        <div class="field"><label>prompt</label><textarea id="p-prompt" rows="4">${esc(p.prompt || '')}</textarea></div>`
      : `<div class="field"><label>run</label><div class="codeedit"><pre class="code-hl"><code id="p-run-hl"></code></pre><textarea id="p-run" rows="4" spellcheck="false">${esc(p.run || '')}</textarea></div></div>`}
      <div class="field"><label>workdir</label><input id="p-workdir" value="${esc(p.workdir || '')}"></div>
      <div class="field"><label>timeout (min, 0=none)</label><input id="p-timeout" type="number" step="0.5" min="0" value="${p.timeout_min ?? 0}"></div>
      <div class="field"><label>on_fail</label><select id="p-onfail">
        <option ${p.on_fail !== 'continue' ? 'selected' : ''}>stop</option>
        <option ${p.on_fail === 'continue' ? 'selected' : ''}>continue</option></select></div>
      <div class="field"><label>produces (comma)</label><input id="p-produces" value="${esc((p.produces || []).join(', '))}"></div>
      <div class="field"><label>sandbox</label><div class="chips">
        <span class="chip ${p.sandbox?.net === 'full' ? 'on' : ''}" data-sb="net">net: full</span>
        <span class="chip ${p.sandbox?.open ? 'on' : ''}" data-sb="open">open (unsafe)</span>
      </div></div>
      <div class="field"><label>write paths (comma)</label><input id="p-sbwrite" value="${esc((p.sandbox?.write || []).join(', '))}"></div>
      <div class="field"><label>env names (comma)</label><input id="p-sbenv" value="${esc((p.sandbox?.env || []).join(', '))}"></div>
      <div class="actions"><button class="go danger" id="del-node">delete</button></div>`;

    const apply = () => {
      const np = n.props;
      np.run = $('#p-run')?.value ?? np.run;
      if (n.kind === 'agent') {
        np.model = $('#p-model')?.value ?? np.model;
        np.agent = $('#p-agent')?.value || '';
        np.prompt = $('#p-prompt')?.value || '';
      }
      np.workdir = $('#p-workdir').value;
      np.timeout_min = parseFloat($('#p-timeout').value) || 0;
      np.on_fail = $('#p-onfail').value;
      np.produces = $('#p-produces').value.split(',').map(s => s.trim()).filter(Boolean);
      np.sandbox = np.sandbox || {};
      np.sandbox.write = $('#p-sbwrite').value.split(',').map(s => s.trim()).filter(Boolean);
      np.sandbox.env = $('#p-sbenv').value.split(',').map(s => s.trim()).filter(Boolean);
      const nid = $('#p-id').value.trim();
      if (nid && nid !== n.id && !g.nodes.has(nid)) {
        g.nodes.delete(n.id); n.id = nid; g.nodes.set(nid, n);
        g.edges.forEach(e => { if (e.a === sel.id) e.a = nid; if (e.b === sel.id) e.b = nid; });
        g.sel = { type: 'node', id: nid };
      }
      g.render(); g.onChange();
    };
    pb.querySelectorAll('input,select,textarea').forEach(i => i.onchange = apply);
    const runTa = $('#p-run'), runHl = $('#p-run-hl');
    if (runTa && runHl) {
      const pre = runHl.parentElement;
      const paintHl = () => { runHl.innerHTML = hlBash(runTa.value) + '\n';
        pre.scrollTop = runTa.scrollTop; pre.scrollLeft = runTa.scrollLeft; };
      runTa.addEventListener('input', paintHl);
      runTa.addEventListener('scroll', () => {
        pre.scrollTop = runTa.scrollTop; pre.scrollLeft = runTa.scrollLeft; });
      runTa.addEventListener('keydown', e => {   // tab indents instead of jumping focus
        if (e.key !== 'Tab') return;
        e.preventDefault();
        runTa.setRangeText('\t', runTa.selectionStart, runTa.selectionEnd, 'end');
        runTa.dispatchEvent(new Event('input'));
      });
      paintHl();
    }
    pb.querySelectorAll('.chip').forEach(c => c.onclick = () => {
      p.sandbox = p.sandbox || {};
      if (c.dataset.sb === 'net') { p.sandbox.net = p.sandbox.net === 'full' ? 'none' : 'full'; }
      if (c.dataset.sb === 'open') { p.sandbox.open = !p.sandbox.open; }
      c.classList.toggle('on'); apply();
    });
    $('#del-node').onclick = () => { g.removeNode(n.id); paintProps(null); };
  }
  function bindProps(n, fields) {
    $('#del-node').onclick = () => { g.removeNode(n.id); paintProps(null); };
    $('#p-id').onchange = () => {
      const nid = $('#p-id').value.trim();
      if (nid && nid !== n.id && !g.nodes.has(nid)) {
        g.nodes.delete(n.id); n.id = nid; g.nodes.set(nid, n);
        g.edges.forEach(e => { if (e.a === g.sel?.id) e.a = nid; if (e.b === g.sel?.id) e.b = nid; });
        g.sel = { type: 'node', id: nid };
        g.render(); g.onChange();
      }
    };
    $('#p-note').onchange = () => { n.props.note = $('#p-note').value; g.onChange(); };
  }

  $('#save').onclick = async () => {
    const spec = g.toSpec();
    spec.id = flow.id;
    spec.name = $('#f-name').value || flow.id;
    const desc = $('#pf-desc') ? $('#pf-desc').value : (flow.description || '');
    if (desc.trim()) spec.description = desc.trim();
    const v = parseFloat($('#f-vram').value);
    if (v > 0) spec.vram_gb = v;
    spec.schedule = $('#f-sched').value || undefined;
    spec.on_fail = $('#f-onfail').value;
    const r = await api.put(`/api/flows/${flow.id}`, { flow: spec });
    const vs = $('#vstatus');
    if (r.data.ok) { vs.textContent = 'saved ✓'; vs.className = 'status ok'; $('#save').disabled = true; }
    else { vs.textContent = (r.data.errors || ['error'])[0]; vs.className = 'status err'; }
  };
  $('#run').onclick = async () => {
    const r = await api.post(`/api/flows/${flow.id}/run`);
    if (r.data.run_id) location.hash = `#/run/${r.data.run_id}`;
    else askMsg({ title: 'could not start run', msg: esc(r.data.error || (r.data.errors || ['failed']).join('<br>')) });
  };
  const onKey = e => {
    if (e.key === 'Delete' && g.sel && !e.target.closest('input,textarea,select')) {
      if (g.sel.type === 'node') g.removeNode(g.sel.id);
      else g.removeEdge(g.sel.a, g.sel.b);
      g.sel = null; paintProps(null);
    }
  };
  document.addEventListener('keydown', onKey);
  return () => {
    document.removeEventListener('keydown', onKey);
    paletteRepaint = null;
    if (pullTimer) { clearTimeout(pullTimer); pullTimer = null; }
  };
}

// ---------------------------------------------------------------- model pulls
let pullTimer = null;
let paletteRepaint = null;  // set by viewEditor
const seenPullDone = new Set();

// ollama.com registry autocomplete (proxied+cached by the daemon)
let regModels = null;
const regTagCache = {};

function wirePullSuggest() {
  const pin = $('#pull-name'), sug = $('#pull-suggest');
  if (!pin || !sug) return;
  let sugItems = [], sugIdx = -1, sugTimer = null;
  const installed = n => models.some(m => m.name === n || m.name === n + ':latest');
  const hideSug = () => { sug.hidden = true; sugIdx = -1; };
  const paintSug = () => {
    sug.querySelectorAll('.sug-row').forEach((r, i) => r.classList.toggle('sel', i === sugIdx));
    sug.querySelector('.sug-row.sel')?.scrollIntoView({ block: 'nearest' });
  };
  const accept = i => {
    if (i < 0 || i >= sugItems.length) return;
    pin.value = sugItems[i].val;
    hideSug();
    pin.focus();
    if (pin.value.endsWith(':')) refreshSug();
  };
  const showSug = items => {
    sugItems = items; sugIdx = items.length ? 0 : -1;
    sug.innerHTML = (items.length
      ? items.map((it, i) => `<div class="sug-row${it.hint ? ' inst' : ''}" data-i="${i}">
          <span class="sug-name">${esc(it.name)}</span><span class="sug-hint">${esc(it.hint)}</span></div>`).join('')
      : '<div class="sug-row muted">no matches</div>')
      + '<div class="sug-foot">ollama.com registry · ↓↑ move · enter pick+pull · tab pick · esc</div>';
    sug.hidden = false;
    const br = $('#pull-box').getBoundingClientRect();
    sug.style.top = (br.bottom + 6) + 'px';
    sug.style.right = Math.max(8, window.innerWidth - br.right) + 'px';
    paintSug();
    sug.querySelectorAll('.sug-row[data-i]').forEach(r =>
      r.onmousedown = ev => { ev.preventDefault(); accept(+r.dataset.i); });
  };
  const refreshSug = async () => {
    const v = pin.value.trim();
    if (!v) { hideSug(); return; }
    if (!v.includes(':')) {
      if (!regModels) {
        showSug([{ name: 'loading registry…', val: v, hint: '' }]);
        const r = await api.get('/api/registry/models');
        regModels = r.models || [];
      }
      const pref = regModels.filter(m => m.startsWith(v));
      const sub = regModels.filter(m => m.includes(v) && !m.startsWith(v));
      showSug([...pref, ...sub].slice(0, 12).map(m =>
        ({ name: m, val: m + ':', hint: installed(m) ? 'installed' : '' })));
    } else {
      const [m, t = ''] = v.split(':', 2);
      if (!m) { hideSug(); return; }
      clearTimeout(sugTimer);
      sugTimer = setTimeout(async () => {
        if (!regTagCache[m]) {
          const r = await api.get(`/api/registry/tags/${encodeURIComponent(m)}`);
          regTagCache[m] = r.tags || [];
        }
        const pref = regTagCache[m].filter(x => x.startsWith(t));
        const sub = regTagCache[m].filter(x => x.includes(t) && !x.startsWith(t));
        showSug([...pref, ...sub].slice(0, 15).map(x =>
          ({ name: `${m}:${x}`, val: `${m}:${x}`, hint: installed(`${m}:${x}`) ? 'installed' : '' })));
      }, 120);
    }
  };
  pin.oninput = refreshSug;
  pin.onfocus = () => { if (pin.value.trim()) refreshSug(); };
  pin.onblur = () => setTimeout(hideSug, 150);
  const bb = $('#blocksbar');
  if (bb) bb.onscroll = hideSug;
  pin.onkeydown = ev => {
    if (ev.key === 'Escape') { hideSug(); return; }
    if (sug.hidden) {
      if (ev.key === 'Enter') $('#pull-btn').click();
      else if (ev.key === 'ArrowDown' && pin.value.trim()) refreshSug();
      return;
    }
    if (ev.key === 'ArrowDown') { sugIdx = Math.min(sugIdx + 1, sugItems.length - 1); paintSug(); ev.preventDefault(); }
    else if (ev.key === 'ArrowUp') { sugIdx = Math.max(sugIdx - 1, 0); paintSug(); ev.preventDefault(); }
    else if (ev.key === 'Tab') {
      if (sugIdx >= 0 && sugItems[sugIdx]) { ev.preventDefault(); accept(sugIdx); }
    } else if (ev.key === 'Enter') {
      ev.preventDefault();
      if (sugIdx >= 0 && sugItems[sugIdx]) {
        const wasModelOnly = sugItems[sugIdx].val.endsWith(':');
        accept(sugIdx);
        if (!wasModelOnly) $('#pull-btn').click();
      } else { hideSug(); $('#pull-btn').click(); }
    }
  };
}

function showPullErr(name, msg) {
  const box = $('#pulls');
  if (box) box.insertAdjacentHTML('beforeend',
    `<div class="pull-item err"><span>✕ ${esc(name)}</span><div class="sub">${esc(msg)}</div></div>`);
}

function renderPulls(pulls) {
  return Object.entries(pulls).map(([name, p]) => {
    const err = p.status?.startsWith('error');
    const done = p.status === 'success';
    return `<div class="pull-item${err ? ' err' : ''}${done ? ' done' : ''}">
      <span>${done ? '✓' : err ? '✕' : '▾'} ${esc(name)}</span>
      <span class="pct">${err ? 'error' : (p.pct ?? 0) + '%'}</span>
      <div class="pull-bar"><i style="width:${p.pct ?? 0}%"></i></div>
      <div class="sub">${esc(p.status || '')}</div>
    </div>`;
  }).join('');
}

async function pollPulls() {
  if (pullTimer) clearTimeout(pullTimer);
  const { pulls } = await api.get('/api/models/pulls');
  const box = $('#pulls');
  if (box) box.innerHTML = renderPulls(pulls);
  const newSuccess = Object.entries(pulls)
    .filter(([n, p]) => p.status === 'success' && !seenPullDone.has(n));
  if (newSuccess.length) {
    newSuccess.forEach(([n]) => seenPullDone.add(n));
    models = (await api.get('/api/models')).models || models;
    if (paletteRepaint) {
      paletteRepaint();
      const box2 = $('#pulls');
      if (box2) box2.innerHTML = renderPulls(pulls);
    }
  }
  const active = Object.values(pulls).some(p => p.active);
  if (active && $('#pulls')) pullTimer = setTimeout(pollPulls, 1200);
  else pullTimer = null;
}

// ---------------------------------------------------------------- router
let cleanup = null;
async function route() {
  if (cleanup) { cleanup(); cleanup = null; }
  const h = location.hash || '#/flows';
  // canvas views (editor, run) fill the viewport and hide the footer
  document.body.classList.toggle('canvas', h.startsWith('#/run/') || h.startsWith('#/flow/'));
  let m;
  if ((m = h.match(/#\/flow\/([\w-]+)/))) return cleanup = await viewEditor(m[1]);
  if ((m = h.match(/#\/run\/([\w-]+)/))) return cleanup = await viewRun(m[1]);
  if (h === '#/runs') return cleanup = await viewRuns();
  if (h === '#/schedule') return viewSchedule();
  return viewFlows();
}

function esc(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

models = (await api.get('/api/models')).models || [];
refreshVram();
setInterval(refreshVram, 15000);
window.addEventListener('hashchange', route);
route();

// QuantFlow SPA — router, flows, editor, live runs, schedule.
import { Graph } from './graph.js';
import { esc, clock, stamp, ago, fmtDur, fmtSize, toast, palette, globalKeys, typing,
         thumb, history as runStrip } from './ui.js';

const $ = (s, r = document) => r.querySelector(s);
const el = (tag, cls, html) => { const e = document.createElement(tag); if (cls) e.className = cls; if (html != null) e.innerHTML = html; return e; };
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };

let authOk = false, loginShown = false;
const setOnline = on => document.body.classList.toggle('offline', !on);
const api = {
  // a dead daemon reads as empty data plus one banner, not as a broken page
  async get(p) {
    let r;
    try { r = await fetch(p); } catch { setOnline(false); return {}; }
    setOnline(true);
    if (r.status === 401) { showLogin(); return {}; }
    return r.json().catch(() => ({}));
  },
  async send(p, method, body) {
    let r;
    try { r = await fetch(p, { method, headers: { 'content-type': 'application/json' }, body: body ? JSON.stringify(body) : undefined }); }
    catch { setOnline(false); return { status: 0, data: { error: 'daemon unreachable' } }; }
    setOnline(true);
    if (r.status === 401) { showLogin(); return { status: 401, data: {} }; }
    return { status: r.status, data: await r.json().catch(() => ({})) };
  },
  post(p, b) { return this.send(p, 'POST', b); },
  put(p, b) { return this.send(p, 'PUT', b); },
  del(p) { return this.send(p, 'DELETE'); },
};

// ---------------------------------------------------------------- login
// token in URL (from `qflow token` / serve banner) → cookie via /api/login
function showLogin() {
  if (loginShown) return;
  loginShown = true;
  authOk = false;   // mid-session 401 — drop views until re-auth
  $('#page').innerHTML = `<div class="screen"><div class="login-card">
    <img src="/static/logo.svg" alt="">
    <h2>QuantFlow is locked</h2>
    <p class="muted">paste the daemon token — <code>qflow token</code> prints it on the host<br>(it lives in <code>~/.config/quantflow/token</code>)</p>
    <input id="login-tok" type="password" placeholder="token" spellcheck="false" autocomplete="off">
    <div class="m-err" id="login-err"></div>
    <button class="primary" id="login-go">unlock</button></div></div>`;
  const go = async () => {
    const t = $('#login-tok').value.trim();
    const r = await fetch('/api/login', { method: 'POST',
      headers: { 'content-type': 'application/json' }, body: JSON.stringify({ token: t }) });
    if (r.ok) { loginShown = false; authOk = true; await boot(); }
    else $('#login-err').textContent = 'bad token';
  };
  $('#login-go').onclick = go;
  $('#login-tok').onkeydown = e => { if (e.key === 'Enter') go(); };
  $('#login-tok').focus();
}

async function boot() {
  const url = new URL(location.href);
  const tok = url.searchParams.get('token');
  if (tok) {
    url.searchParams.delete('token'); history.replaceState({}, '', url);
    const r = await fetch('/api/login', { method: 'POST',
      headers: { 'content-type': 'application/json' }, body: JSON.stringify({ token: tok }) });
    if (!r.ok) { showLogin(); return; }
  }
  const me = await fetch('/api/me');
  if (me.status === 401) { showLogin(); return; }
  authOk = true;
  api.get('/api/models').then(r => { models = r.models || []; paletteRepaint?.(); });
  refreshVram();
  if (!boot.once) {   // boot runs again after a mid-session re-login
    boot.once = true;
    setInterval(refreshVram, 15000);
    window.addEventListener('hashchange', route);
    globalKeys({ onPalette: () => palette(commands), go: h => location.hash = h });
    $('#cmdk').onclick = () => palette(commands);
  }
  route();
}

async function runFlow(id) {
  const { data } = await api.post(`/api/flows/${id}/run`);
  if (data.run_id) location.hash = `#/run/${data.run_id}`;
  else askMsg({ title: 'could not start run', msg: (data.errors || [data.error || 'failed']).map(esc).join('<br>') });
}

async function commands() {
  const [{ flows = [] }, { runs = [] }] = await Promise.all([api.get('/api/flows'), api.get('/api/runs?limit=8')]);
  const to = h => () => { location.hash = h; };
  return [
    ...runs.filter(r => r.status === 'running').map(r =>
      ({ icon: '●', label: `watch ${r.flow_name || r.flow_id}`, hint: 'running now', run: to(`#/run/${r.id}`) })),
    // open before run: on a tie, a hasty enter must not launch anything
    ...flows.map(f => ({ icon: '⟐', label: `open ${f.name || f.id}`, hint: f.id, run: to(`#/flow/${f.id}`) })),
    ...flows.filter(f => !f.errors?.length).map(f => ({ icon: '▶', label: `run ${f.name || f.id}`, hint: f.id, run: () => runFlow(f.id) })),
    { icon: '+', label: 'new flow', hint: '', run: () => newFlow() },
    { icon: '≡', label: 'go to flows', hint: 'g f', run: to('#/flows') },
    { icon: '≡', label: 'go to runs', hint: 'g r', run: to('#/runs') },
    { icon: '≡', label: 'go to triggers', hint: 'g t', run: to('#/triggers') },
    ...runs.filter(r => r.status !== 'running').map(r =>
      ({ icon: '◦', label: `log ${r.flow_name || r.flow_id}`, hint: `${r.status} ${ago(r.finished_at || r.created_at)}`, run: to(`#/run/${r.id}`) })),
  ];
}

let models = [];
let vramState = {};

// ---------------------------------------------------------------- SSE
const streams = new Set();
window.addEventListener('pagehide', () => streams.forEach(es => es.close()));
window.addEventListener('pageshow', e => { if (e.persisted) location.reload(); });
function subscribe(onEv) {
  // A reload leaves the old stream open for a while. Six of those are all the
  // connections a browser allows per host, and then every request hangs.
  const es = new EventSource('/api/events');
  const close = es.close.bind(es);
  es.close = () => { streams.delete(es); close(); };
  streams.add(es);
  es.onmessage = m => onEv(JSON.parse(m.data));
  es.onopen = () => setOnline(true);
  es.onerror = () => setOnline(false);   // EventSource retries by itself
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
    const kd = e => { if (e.key === 'Escape') done(false); if (e.key === 'Enter') { e.preventDefault(); done(true); } };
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

function askInput({ title, msg = '', ok = 'ok', placeholder = '', value = '', pattern = null, hint = '' }) {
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
    inp.value = value; inp.focus(); inp.select();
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
function hlBash(src) {
  return esc(src).replace(BASH_TOK, (m, ...g) => {
    const i = g.findIndex(x => x != null && x === m);
    return i >= 0 && i < 6 ? `<span class="${BASH_CLS[i]}">${m}</span>` : m;
  });
}

function setNav(key, crumb) {
  document.querySelectorAll('#nav a').forEach(a => a.classList.toggle('active', a.dataset.nav === key));
  const c = $('#crumb'); if (c) c.innerHTML = crumb ? `<i>›</i>${crumb}` : '';
  document.title = `${crumb ? c.textContent.slice(1) : key} · QuantFlow`;
}

// 1:21:34, or 4:07 below an hour
const elapsed = s => (s >= 3600 ? `${(s / 3600) | 0}:${String(((s / 60) | 0) % 60).padStart(2, '0')}` : `${(s / 60) | 0}`)
  + `:${String(s % 60).padStart(2, '0')}`;

async function refreshVram() {
  vramState = await api.get('/api/vram');
  const v = $('#vram');
  if (!vramState.total_gb) { v.textContent = ''; return; }
  // prefer real hardware usage (nvidia-smi); fall back to the ollama estimate
  const used = vramState.used_real_gb ?? (vramState.total_gb - (vramState.free_gb ?? 0));
  const pct = Math.round(100 * used / vramState.total_gb);
  v.innerHTML = `VRAM <b>${used.toFixed(0)}</b>/${vramState.total_gb.toFixed(0)} GiB <span class="meter"><i style="width:${pct}%"></i></span>`;
}

// ---------------------------------------------------------------- screens
async function viewFlows() {
  const stale = guard();
  setNav('flows');
  const { flows = [] } = await api.get('/api/flows');
  if (!authOk || stale()) return;
  const page = $('#page');
  page.innerHTML = `<div class="screen"><div class="page-head"><h1>Flows</h1>
    ${flows.length > 9 ? `<input id="flowfind" type="search" placeholder="filter ${flows.length} flows…" aria-label="filter flows">` : ''}
    <button class="primary" id="newflow">+ new flow</button></div>
    <div class="flow-cards" id="cards"></div></div>`;
  const cards = $('#cards');
  if (!flows.length) {
    cards.innerHTML = `<div class="fcard scard-empty empty-state">
      <img class="empty-mark" src="/static/logo.svg" alt="">
      <div class="empty-title">no flows yet</div>
      <div class="meta">A flow is a diagram that runs: scripts, local models, and the wires between them.
      Start from a template and press run.</div>
      <div class="row"><button class="primary" id="newflow2">pick a template</button></div></div>`;
    $('#newflow2').onclick = newFlow;
  }
  for (const f of flows) {
    const c = el('div', 'fcard');
    c.dataset.flow = f.id;
    const trigs = (f.triggers || []).length
      ? f.triggers.map(t => `<span class="tg ${t.enabled ? '' : 'off'}">${TRIG_ICON[t.kind] || '•'} ${esc(t.summary)}</span>`).join('')
      : f.schedule ? `<span class="tg">◷ ${esc(f.schedule)}</span>` : '';
    c.innerHTML = `<h3>${esc(f.name || f.id)}</h3>
      <div class="meta">${esc(f.id)}${f.n_nodes ? ` · ${f.n_nodes} node${f.n_nodes > 1 ? 's' : ''}` : ''}</div>
      ${thumb(f.thumb)}
      ${f.errors?.length ? '' : `<div class="hist-slot">${runStrip(f.recent)}</div>`}
      <div class="kinds">${(f.kinds || []).map(k => `<span>${k}</span>`).join('')}
        ${(f.safety || []).map(s => `<span class="safety ${s === 'secrets+net' || s === 'open' ? 'hot' : ''}">⚠ ${s}</span>`).join('')}</div>
      ${f.errors?.length ? `<div class="err" title="${esc(f.errors.join('\n'))}">✕ ${esc(f.errors[0])}</div>` : ''}
      <div class="live-slot"></div>
      <div class="row">
        <button class="go" data-act="edit">open</button>
        ${f.errors?.length ? '' : '<button class="go" data-act="run">▶ run</button>'}
        <button class="quiet" data-act="del" aria-label="delete ${esc(f.id)}" title="delete">✕</button>
      </div>
      ${trigs ? `<div class="sched" title="${esc((f.triggers || []).map(t => t.summary).join(' · '))}">${trigs}</div>` : ''}`;
    c.onclick = async ev => {
      const act = ev.target.dataset?.act;
      if (act === 'edit') location.hash = `#/flow/${f.id}`;
      if (act === 'run') runFlow(f.id);
      if (act === 'del' && await askConfirm({ title: 'delete flow?', ok: 'delete',
        msg: `Removes <b>${esc(f.id)}</b> and its yaml from the flow store. Runs history is kept.` })) {
        await api.del(`/api/flows/${f.id}`); route(); }
    };
    cards.appendChild(c);
  }
  const find = $('#flowfind');
  if (find) find.oninput = () => {
    const words = find.value.toLowerCase().split(/\s+/).filter(Boolean);
    for (const f of flows) {
      const text = `${f.id} ${f.name} ${f.description || ''} ${(f.kinds || []).join(' ')}`.toLowerCase();
      cards.querySelector(`[data-flow="${CSS.escape(f.id)}"]`).hidden = !words.every(w => text.includes(w));
    }
  };
  // pointer-based drag reorder — PUTs the visible order on drop
  let drag = null;
  const endDrag = (commit = true) => {
    if (!drag) return;
    const d = drag;
    drag = null;
    try { d.card.releasePointerCapture(d.pid); } catch {}
    d.ghost?.remove();
    d.card.classList.remove('drag-src');
    if (!d.on) return;
    if (commit) {
      api.put('/api/flows/order',
        { order: [...cards.children].map(c => c.dataset.flow) });
    } else if (d.next?.parentElement === cards) {
      cards.insertBefore(d.card, d.next);
    } else {
      cards.appendChild(d.card);
    }
  };
  const cancelDrag = () => endDrag(false);
  const dropDrag = e => { if (e.pointerId === drag?.pid) endDrag(true); };
  const cancelPointer = e => { if (e.pointerId === drag?.pid) cancelDrag(); };
  const dragMove = e => {
    if (!drag || e.pointerId !== drag.pid) return;
    if (!drag.on) {
      if (Math.hypot(e.clientX - drag.x0, e.clientY - drag.y0) < 7) return;
      drag.on = true;
      drag.card.classList.add('drag-src');
      const r = drag.card.getBoundingClientRect();
      drag.dx = drag.x0 - r.left;
      drag.dy = drag.y0 - r.top;
      drag.ghost = drag.card.cloneNode(true);
      drag.ghost.className = 'fcard drag-ghost';
      drag.ghost.style.width = r.width + 'px';
      document.body.appendChild(drag.ghost);
    }
    drag.ghost.style.left = (e.clientX - drag.dx) + 'px';
    drag.ghost.style.top = (e.clientY - drag.dy) + 'px';
    // slot under the pointer, in row-major reading order
    const before = [...cards.children].find(c => {
      if (c === drag.card) return false;
      const r = c.getBoundingClientRect();
      return e.clientY < r.top + r.height / 2 ||
        (e.clientY < r.bottom && e.clientX < r.left + r.width / 2);
    });
    if (before) cards.insertBefore(drag.card, before);
    else cards.appendChild(drag.card);
  };
  cards.addEventListener('pointerdown', e => {
    const card = e.target.closest('.fcard');
    if (drag || !card?.dataset.flow || e.button !== 0 || e.target.closest('button, a')) return;
    drag = { card, pid: e.pointerId, next: card.nextElementSibling,
      x0: e.clientX, y0: e.clientY, ghost: null, on: false };
    try { card.setPointerCapture(e.pointerId); } catch {}
  });
  window.addEventListener('pointermove', dragMove);
  window.addEventListener('pointerup', dropDrag);
  window.addEventListener('pointercancel', cancelPointer);
  window.addEventListener('blur', cancelDrag);
  window.addEventListener('pagehide', cancelDrag);
  const hideDrag = () => { if (document.hidden) cancelDrag(); };
  document.addEventListener('visibilitychange', hideDrag);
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
  $('#newflow').onclick = newFlow;
  paintLive();
  const t = setInterval(paintLive, 4000);
  return () => {
    cancelDrag();
    window.removeEventListener('pointermove', dragMove);
    window.removeEventListener('pointerup', dropDrag);
    window.removeEventListener('pointercancel', cancelPointer);
    window.removeEventListener('blur', cancelDrag);
    window.removeEventListener('pagehide', cancelDrag);
    document.removeEventListener('visibilitychange', hideDrag);
    clearInterval(t);
  };
}

// blank or template → id → editor
async function newFlow() {
  const [{ templates = [] }, { flows = [] }] = await Promise.all([api.get('/api/templates'), api.get('/api/flows')]);
  const taken = new Set(flows.map(f => f.id));
  const free = base => { let id = base, n = 2; while (taken.has(id)) id = `${base}-${n++}`; return id; };
  const pick = await new Promise(res => {
    const w = el('div', 'modal-wrap', `<div class="modal wide"><h4>new flow</h4><div class="tpl-grid">
      ${[{ id: '', name: 'Blank', description: 'One script node between start and end.', thumb: { nodes: [['script', 0, 0]], edges: [] } }, ...templates].map((t, i) => `
        <button class="tpl" data-i="${i}">${thumb(t.thumb, 220, 48)}<b>${esc(t.name)}</b><span>${esc(t.description.split('\n\n')[0])}</span></button>`).join('')}
      </div></div>`);
    document.body.appendChild(w);
    const done = v => { w.remove(); document.removeEventListener('keydown', kd); res(v); };
    const kd = e => { if (e.key === 'Escape') done(null); };
    document.addEventListener('keydown', kd);
    w.onclick = e => { if (e.target === w) return done(null); const b = e.target.closest('.tpl'); if (b) done(+b.dataset.i ? templates[b.dataset.i - 1] : {}); };
    w.querySelector('.tpl').focus();
  });
  if (!pick) return;
  const id = await askInput({ title: pick.name || 'new flow', ok: 'create', value: free(pick.id || 'my-flow'),
    pattern: /^[a-zA-Z][a-zA-Z0-9_-]*$/, hint: 'start with a letter, then letters, digits, - or _' });
  if (!id) return;
  if (taken.has(id)) { askMsg({ title: 'name taken', msg: `There is already a flow called <b>${esc(id)}</b>.` }); return; }
  const body = pick.yaml ? { yaml: pick.yaml.replace(/^id: .*/, `id: ${id}`) } : { flow: { id, name: id,
    nodes: [{ id: 'first-step', kind: 'script', run: 'echo hello', x: 200, y: 120 }],
    edges: [['start', 'first-step'], ['first-step', 'end']] } };
  const r = await api.put(`/api/flows/${id}`, body);
  if (r.data.ok) location.hash = `#/flow/${id}`;
  else askMsg({ title: 'could not create flow', msg: (r.data.errors || [r.data.error || 'save failed']).map(esc).join('<br>') });
}

async function viewRuns() {
  const stale = guard();
  setNav('runs');
  const page = $('#page');
  page.innerHTML = `<div class="screen"><h1>Runs</h1><div id="rwrap"></div></div>`;
  // page one repaints live (running rows tick); older pages are static
  // history appended via the keyset cursor — "load more" at the bottom
  let firstPage = [], older = [], hasMore = false, olderHasMore = false;
  // server-side sort — keyset pagination only applies to the default order
  const SORTS = { run: 'name', status: 'status', trigger: 'trigger',
                  time: 'duration', started: 'started', finished: 'finished' };
  const DIR0 = { time: 'desc', started: 'desc', finished: 'desc' };
  let sort = { k: 'created', d: 'desc' };   // k ∈ SORTS | 'created'
  const rowHtml = (r, active, queue) => {
    const qpos = (queue || []).find(x => x.run_id === r.id)?.position;
    const queued = r.status === 'pending';
    return `<tr class="${queued ? 'queued' : ''}">
    <td class="rname"><a href="#/run/${r.id}" title="${esc(r.flow_name || r.flow_id)}">${esc(r.flow_name || r.flow_id)}</a><span class="runsub">${r.id.slice(0, 12)}</span></td>
    <td><span class="st ${r.status}" title="${esc(r.error || '')}">${r.status}${qpos ? ` #${qpos}` : ''}</span></td>
    <td class="trig">${esc(r.trigger || 'manual')}</td>
    <td class="rundur">${queued ? 'queued' : fmtDur(Math.max(0, (Date.parse(r.finished_at || '') || Date.now()) - Date.parse(r.started_at || r.created_at)))}</td>
    <td>${stamp(r.started_at || r.created_at)}</td>
    <td title="${stamp(r.finished_at)}">${r.finished_at ? ago(r.finished_at) : '—'}</td>
    <td>${active.includes(r.id) ? `<button class="go danger" data-stop="${r.id}">■ stop</button>`
        : queued ? `<button class="go" data-cancel="${r.id}">✕ cancel</button>` : ''}</td>
  </tr>`;
  };
  const th = (k, l) => `<th data-s="${k}">${l}${sort.k === k ? `<i class="sarr">${sort.d === 'asc' ? '▲' : '▼'}</i>` : ''}</th>`;
  const paint = async () => {
    const sorted = sort.k !== 'created';
    const url = `/api/runs?limit=${sorted ? 500 : 50}` +
      (sorted ? `&sort=${SORTS[sort.k]}&dir=${sort.d}` : '');
    const { runs, active = [], queue, has_more } = await api.get(url);
    if (!authOk || stale() || !runs) return;
    firstPage = runs; hasMore = older.length ? olderHasMore : (!!has_more && !sorted);
    const w = $('#rwrap');
    if (!runs.length && !older.length) {
      w.innerHTML = `<div class="fcard scard-empty empty-state"><img class="empty-mark" src="/static/logo.svg" alt="">
        <div class="empty-title">nothing has run yet</div>
        <div class="meta">Open <a href="#/flows">Flows</a> and press ▶ run. Every run keeps its logs and artifacts here.</div></div>`;
      return;
    }
    w.innerHTML = `<table class="rtable"><tr>${th('run', 'run')}${th('status', 'status')}${th('trigger', 'trigger')}${th('time', 'time')}${th('started', 'started')}${th('finished', 'finished')}<th></th></tr>
      ${runs.concat(older).map(r => rowHtml(r, active, queue)).join('')}
      ${hasMore ? `<tr><td colspan="7" class="more-cell"><button class="go" id="load-more">▾ load older runs</button></td></tr>` : ''}</table>`;
    w.querySelectorAll('th[data-s]').forEach(h => h.onclick = () => {
      const k = h.dataset.s;
      sort = { k, d: sort.k === k ? (sort.d === 'asc' ? 'desc' : 'asc') : (DIR0[k] || 'asc') };
      older = []; olderHasMore = false;
      paint();
    });
    $('#load-more')?.addEventListener('click', async () => {
      const last = (older.length ? older : firstPage).at(-1);
      if (!last) return;
      const r = await api.get(`/api/runs?limit=50&before=${encodeURIComponent(last.created_at + '|' + last.id)}`);
      older = older.concat(r.runs || []);
      olderHasMore = !!r.has_more;
      paint();
    });
    w.querySelectorAll('[data-stop]').forEach(b => b.onclick = async () => {
      if (await askConfirm({ title: 'stop run?', ok: '■ stop',
        msg: `Kills run <b>${esc(b.dataset.stop)}</b> — the running node's process group is terminated, remaining nodes are skipped.` })) {
        await api.post(`/api/runs/${b.dataset.stop}/stop`); paint(); }
    });
    w.querySelectorAll('[data-cancel]').forEach(b => b.onclick = async () => {
      await api.post(`/api/runs/${b.dataset.cancel}/cancel`); paint();
    });
  };
  await paint();
  if (stale()) return;
  const soon = debounce(paint, 120);   // run_done + queue arrive back to back
  const es = subscribe(ev => { if (ev.type?.startsWith('run_') || ev.type === 'queue' || ev.type === 'trigger_fire') soon(); });
  const tick = setInterval(paint, 5000);  // running rows: the time column ticks
  return () => { es.close(); clearInterval(tick); };
}

async function viewRun(id) {
  const stale = guard();
  setNav('runs', `run <b>${esc(id)}</b>`);
  const page = $('#page');
  page.innerHTML = `<div id="runview"><div id="canvas-wrap"><svg id="canvas"></svg>
    <div class="mm-stack"><button id="follow-btn" class="follow" title="follow the running node — pan/zoom or picking another node breaks follow">
      <svg viewBox="0 0 20 20" width="17" height="17"><circle cx="10" cy="10" r="5.6" fill="none" stroke="currentColor" stroke-width="1.7"/><circle cx="10" cy="10" r="1.9" fill="currentColor"/><path d="M10 1v2.6M10 16.4V19M1 10h2.6M16.4 10H19" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg>
    </button><svg id="minimap"></svg></div></div>
    <div id="runlog"></div><div class="sysmon" id="monitor"></div></div>`;
  document.body.classList.remove('has-err');
  if (localStorage['qf.runlogW']) $('#runlog').style.width = localStorage['qf.runlogW'];
  $('#runlog').addEventListener('click', async e => {  // delegated — survives shell() rewrites
    if (e.target.closest('#lh-golive')) { goLive(); return; }
    if (e.target.closest('#hdr-again')) { runFlow(flowId); return; }
    if (!e.target.closest('#hdr-stop')) return;
    if (await askConfirm({ title: 'stop run?', ok: '■ stop',
      msg: `Kills run <b>${esc(id)}</b> — the running node's process group is terminated, remaining nodes are skipped.` })) {
      await api.post(`/api/runs/${id}/stop`); load();
    }
  });
  const mon = new Monitor($('#monitor'));
  mon.start();
  // follow mode — Google-Maps-style: camera + trace track the running node;
  // manual pan/zoom/minimap nav or explicitly picking a node drops it
  let follow = false;
  const fbtn = $('#follow-btn');
  const syncFollow = () => fbtn.classList.toggle('on', follow);
  const setFollow = on => { follow = on; syncFollow(); };
  const FOLLOW_S = 1.15;
  function track(nid) {
    const n = nid && g.nodes.get(nid);
    if (!n || !follow) return;
    const r = $('#canvas').getBoundingClientRect();
    const t = { s: FOLLOW_S,
      tx: r.width / 2 - (n.x + n.w / 2) * FOLLOW_S,
      ty: r.height / 2 - (n.y + n.h / 2) * FOLLOW_S };
    const f = { ...g.view }, t0 = performance.now();
    cancelAnimationFrame(track._raf);
    const step = now => {
      const k = Math.min(1, (now - t0) / 350), e = 1 - Math.pow(1 - k, 3);
      g.view = { s: f.s + (t.s - f.s) * e, tx: f.tx + (t.tx - f.tx) * e, ty: f.ty + (t.ty - f.ty) * e };
      g.renderView();
      if (k < 1) track._raf = requestAnimationFrame(step);
    };
    track._raf = requestAnimationFrame(step);
  }
  fbtn.onclick = () => {
    if (follow) { setFollow(false); return; }
    setFollow(true);
    if (!runDone) showLive();
    track(liveNid || focus);
  };
  const g = new Graph($('#canvas'), { editable: false,
    onUserView: () => setFollow(false),
    onSelect: sel => sel?.type === 'node'
      ? (sel.id === pinned ? goLive() : pin(sel.id))   // re-click pinned node = back to live
      : goLive() });

  let flowId = '', artifacts = null;
  let flowSpec = null, pinned = null, stick = true, hdr = '';
  let runStart = 0, runEnd = 0;      // run window for the header timer
  let focus = null, runDone = false, liveNid = null;  // trace tail state
  // "live view" = !pinned && stick (following, parked at the bottom);
  // scrolling up drops out of live, scrolling to bottom or the eye resumes
  const offsets = {}, startedAt = {}, durOf = {};  // nid -> next line / start ms / final s
  let logSeq = 0;
  let lastNodes = [], lastStatus = '', lastFinTs = ''; // latest node_results + run status
  const t0 = Date.now();
  const nidColors = {};
  const ncol = nid => nidColors[nid] ??=
    `hsl(${[...nid].reduce((h, c) => (h * 31 + c.charCodeAt(0)) % 360, 7)} 70% 62%)`;

  function sev(t) {
    if (/\b(0 (errors?|failed|failures))\b/i.test(t)) return 'ok';
    if (/\b(error|failed?|fatal|traceback|denied|refused)\b/i.test(t)) return 'err';
    if (/\bwarn(ing)?\b/i.test(t)) return 'warn';
    if (/\b(ok|success|done|completed|pushed|settled)\b/i.test(t)) return 'ok';
    return '';
  }
  function pushLn(cls, nid, text, ts) {
    const t = $('#trace'); if (!t) return;
    const time = ts || (ts === '' ? '' : clock(new Date()));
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
  // single global live control in the log header: pulsing label while the
  // trace follows the stream, a resume button once the user pins a node
  const EYE = `<svg class="eye" viewBox="0 0 16 16"><path d="M1.2 8S3.7 3.8 8 3.8 14.8 8 14.8 8 12.3 12.2 8 12.2 1.2 8 1.2 8z" fill="none" stroke="currentColor" stroke-width="1.4"/><circle cx="8" cy="8" r="2.1" fill="currentColor"/></svg>`;
  const liveCtl = () => runDone ? '' : (pinned || !stick)
    ? `<button class="go lh-golive" id="lh-golive" title="resume live view">${EYE}</button>`
    : `<span class="lh-live" title="live view — click a node to inspect its log"><i class="pdot"></i>Live view</span>`;
  const paintLiveCtl = () => { const s = $('#runlog .lh-live-slot'); if (s) s.innerHTML = liveCtl(); };
  function shell() {
    const rl = $('#runlog');
    rl.innerHTML = `<div class="rsz" title="drag to resize"></div><div class="loghdr">${hdr}</div>` +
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
    t.onscroll = () => {
      const atBottom = t.scrollHeight - t.scrollTop - t.clientHeight < 60;
      if (atBottom === stick) return;
      stick = atBottom;
      if (pinned) return;
      paintLiveCtl();
      if (stick && liveNid && focus !== liveNid) showLog(liveNid);  // resumed at bottom → jump to running log
    };
    t.onclick = ev => {
      const ln = ev.target.closest('.ln');
      if (ln?.dataset.nid) toggleX(ln);
    };
    paintLiveCtl();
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
      const lines = r.lines || [];
      const ANSI = /\x1b\[[0-9;]*[a-zA-Z]/g;
      const body = lines
        .map(l => l.replace(ANSI, '').replace(/\s+$/, ''))
        .filter(l => l && !l.startsWith('# cwd='))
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
  async function tail(nid, seq = logSeq) {
    nid = nid || focus;
    if (!nid) return;
    const off = offsets[nid] ?? 0;
    const r = await api.get(`/api/runs/${id}/logs/${nid}?offset=${off}`);
    // a newer view, or a parallel tail that already printed these lines
    if (seq !== logSeq || nid !== focus || (offsets[nid] ?? 0) !== off) return;
    const lines = r.lines;
    // the log file has no clock: only lines that arrive while we watch get one
    const ts = off || liveNid === nid ? undefined : '';
    if (lines && lines.length) {
      const ANSI = /\x1b\[[0-9;]*[a-zA-Z]/g;
      for (const raw of lines) {
        const l = raw.replace(ANSI, '').replace(/\s+$/, '');
        if (!off && (!l || l.startsWith('$ ')) || l.startsWith('# cwd=')) continue;  // header: the node shows its command
        feed(sev(l), nid, l, ts);
      }
      offsets[nid] = r.total;
    }
  }
  // focused single-node view: clear the stream, show the node's whole log
  function showLog(nid) {
    focus = nid;
    const seq = ++logSeq;
    backbuf.length = 0; offsets[nid] = 0;
    shell();
    pushLn('ev dim', '', `─── log: ${nid} ───`);
    tail(nid, seq);
    load();   // refresh header — status line says "watching nid"
  }
  // the merged "initial" stream — one event marker per node, like on entry
  function seedsFrom(nodes) {
    for (const n of nodes.slice().sort((a, b) =>
      String(a.finished_at || '').localeCompare(String(b.finished_at || '')))) {
      const ts = clock(n.finished_at || n.started_at);
      const dur = JSON.parse(n.detail_json || '{}').duration_s;
      if (n.status === 'done') feed('ev ok', n.node_id, `✓ done${dur != null ? ' ' + fmtDur(dur * 1000) : ''}`, ts);
      else if (n.status === 'failed') feed('ev err', n.node_id, `✕ failed${dur != null ? ' ' + fmtDur(dur * 1000) : ''}`, ts);
      else if (n.status === 'aborted') feed('ev warn', n.node_id, '■ aborted', ts);
      else if (n.status === 'running') feed('ev run', n.node_id, '▸ running…', ts);
      else if (n.status === 'skipped') feed('ev dim', n.node_id, '⊘ skipped', ts);
    }
  }
  function pin(nid) {
    pinned = nid;
    setFollow(false);
    showLog(nid);
  }
  function showLive() {
    logSeq++;
    pinned = null; stick = true;
    g.sel = null; g.render();
    if (liveNid) { showLog(liveNid); return; }  // jump to the running node's trace
    focus = null;
    backbuf.length = 0;               // rebuild the initial per-node overview
    seedsFrom(lastNodes);
    if (runDone) feed('ev fin', '', `■ run ${lastStatus || 'done'}`, lastFinTs);
    shell(); replay(); load();
  }
  function goLive() {
    if (!pinned && stick) return;
    showLive();
  }

  async function load() {
    const d = await api.get(`/api/runs/${id}`);
    if (!authOk || stale() || !d.run) return;
    flowId = d.run.flow_id;
    if (!flowSpec) {
      flowSpec = JSON.parse(d.run.spec_json || '{}');
      g.loadSpec({ nodes: flowSpec.nodes || [], edges: flowSpec.edges || [] });
      // same decor as the editor — triggers on ●, notify channels on ◎
      g.setDecor('start', (flowSpec.triggers || []).map(t =>
        ({ cron: `◷ ${t.expr || ''}`, file: `⛁ ${(t.globs || []).join(',')}`,
           flow: `⇄ ${t.flow || ''}:${t.status || '*'}`, webhook: `⟐ ${t.name || ''}` })[t.kind] || t.kind));
      g.setDecor('end', (flowSpec.notify?.channels || []).map(c =>
        `◔ ${c.type} ${(flowSpec.notify.on || []).join('/')}`));
    }
    const states = d.status?.nodes || {};
    let runningNid = null;
    for (const [nid, ns] of Object.entries(states)) {
      g.setNodeState(nid, ns.status);
      if (ns.status === 'running') { runningNid = nid; if (!startedAt[nid]) startedAt[nid] = Date.parse(ns.started_at || '') || Date.now(); }
    }
    liveNid = runningNid;
    lastNodes = d.nodes || []; lastStatus = d.run.status;
    lastFinTs = clock(d.run.finished_at);
    // real node start times + durations come from node_results — status.json lacks them
    for (const n of lastNodes) {
      if (n.started_at) startedAt[n.node_id] = Date.parse(n.started_at);
      const du = JSON.parse(n.detail_json || '{}').duration_s;
      if (du != null) durOf[n.node_id] = du;
    }
    const done = !['running', 'queued', 'pending'].includes(d.run.status);
    runDone = done;
    // follow defaults on for live runs, off once finished — then re-centers
    // as the running node changes
    if (!load.finit) { load.finit = true; setFollow(!done); }
    if (done && follow) setFollow(false);
    if (follow && runningNid) track(runningNid);
    if (done && !artifacts) {
      artifacts = [];
      api.get(`/api/runs/${id}/artifacts`).then(r => { artifacts = r.files || []; if (!stale()) paintArtifacts(); });
    }
    runStart = Date.parse(d.run.started_at || d.run.created_at) || t0;   // queue wait isn't run time
    runEnd = done && d.run.finished_at ? Date.parse(d.run.finished_at) : 0;
    const el_ = Math.max(0, ((runEnd || Date.now()) - runStart) / 1000 | 0);
    const focusRun = focus && states[focus]?.status === 'running' && startedAt[focus];
    const focusDur = focusRun ? ` · running ${fmtDur(Date.now() - startedAt[focus])}`
      : (durOf[focus] != null ? ` · took ${fmtDur(durOf[focus] * 1000)}` : '');
    const cur = focus ? `<span class="lh-focus">${pinned ? 'pinned' : 'watching'} <b style="color:${ncol(focus)}">${esc(focus)}</b>${focusDur}</span>` : '';
    const stopBtn = done ? `<button class="go lh-stop" id="hdr-again" title="run this flow again">↻ again</button>` : `<button class="go danger lh-stop" id="hdr-stop" title="kill this run">■ stop</button>`;
    const fname = d.run.flow_name || d.run.flow_id;
    if (!load.named) { load.named = true; setNav('runs', `run <b>${esc(fname)}</b>`); }
    const subSt = done
      ? `<span class="lh-subst ${d.run.status}">${d.run.status}</span>`
      : `<span class="lh-running"><i class="pdot"></i>${esc(d.run.status)}</span>`;
    hdr = `<div class="lh-top"><span class="lh-id"><b>${esc(fname)}</b></span>` +
      `<span class="lh-right"><span class="lh-live-slot">${liveCtl()}</span><span class="elapsed">${elapsed(el_)}</span>${stopBtn}</span></div>` +
      `<div class="lh-sub">${subSt}${cur ? ' · ' + cur : ''}</div>` +
      (d.run.error ? `<div class="lh-err">${esc(d.run.error)}</div>` : '');
    document.title = `${done ? { completed: '✓', failed: '✕' }[d.run.status] || '■' : '▶'} ${fname} · QuantFlow`;
    if (!$('#trace')) { shell(); replay(); } else $('.loghdr').innerHTML = hdr;
    paintArtifacts();
    if (!load.seeded) {
      load.seeded = true;
      if (d.run.status === 'pending')
        feed('ev dim', '', '◔ queued — waiting for the run lane');
      seedsFrom(lastNodes);
      if (runDone) feed('ev fin', '', `■ run ${lastStatus || 'done'}`, lastFinTs);
      // auto-focus whatever is running — its log streams in
      if (runningNid && !pinned && stick && focus !== runningNid) showLog(runningNid);
    }
    if (runningNid && !pinned && stick && focus !== runningNid) showLog(runningNid);
  }
  function paintArtifacts() {
    const rl = $('#runlog');
    if (!rl || !artifacts?.length || rl.querySelector('.arts')) return;
    rl.append(el('div', 'arts', `<h5>artifacts</h5>${artifacts.slice(0, 40).map(f =>
      `<a target="_blank" rel="noopener" href="/api/runs/${id}/artifacts/${f.path.split('/').map(encodeURIComponent).join('/')}"><span>${esc(f.path)}</span><em>${fmtSize(f.size)}</em></a>`).join('')}`));
  }
  await load();
  if (stale()) { mon.stop(); return; }
  const onKey = e => { if (e.key === 'f' && !typing(e) && !e.ctrlKey && !e.metaKey) { setFollow(false); g.fitView(); } };
  document.addEventListener('keydown', onKey);
  const tick = setInterval(() => {
    const e = $('.loghdr .elapsed');
    if (e && runStart) { const s = (((runEnd || Date.now()) - runStart) / 1000) | 0; e.textContent = elapsed(s); }
    if (focus) tail();
  }, 1500);
  // a log event says "there is more" — the file stays the source of truth
  let tailing = null;
  const nudge = () => { tailing ??= setTimeout(() => { tailing = null; tail(); }, 90); };
  const es = subscribe(ev => {
    if (ev.run_id && ev.run_id !== id) return;
    if (ev.type === 'log' && ev.node === focus) nudge();
    if (ev.type === 'run_start') load();           // queued run took the lane — refresh header/status
    if (ev.type === 'node_start') {
      g.setNodeState(ev.node, 'running');
      startedAt[ev.node] = Date.now();
      liveNid = ev.node;
      if (follow) track(ev.node);
      if (!pinned && stick) showLog(ev.node);
      feed('ev run', ev.node, '▸ started');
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
  load();   // close the gap between the first load() and subscribe()
  return () => { document.removeEventListener('keydown', onKey); es.close(); mon.stop(); clearInterval(tick); cancelAnimationFrame(track._raf); };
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
    if (document.hidden) return;   // nobody's looking — don't wake nvidia-smi
    const s = await api.get('/api/sys');
    if (s.ts && this.timer) this.render(s);
  }
  spark(vals, max, color) {
    if (vals.length < 2) return '';
    const W = 120, H = 14, pts = vals.slice(-30);
    const step = W / (pts.length - 1 || 1);
    const p = pts.map((v, i) => `${(i * step).toFixed(1)},${(H - .75 - Math.min(1, v / max) * (H - 1.5)).toFixed(1)}`).join(' ');
    return `<svg class="spark" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none"><polygon points="0,${H} ${p} ${W},${H}" fill="${color}" opacity=".14"/><polyline vector-effect="non-scaling-stroke" points="${p}" fill="none" stroke="${color}" stroke-width="1.5"/></svg>`;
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
        <div class="row2"><span>vram</span><span class="v">${gp.mem_used_gb.toFixed(1)}/${gp.mem_total_gb} GiB</span></div>
        ${this.gauge(100 * gp.mem_used_gb / gp.mem_total_gb)}
        ${this.spark(this.hist[key], 100, 'var(--cyan)')}</div>`);
    }
    if (s.cpu_pct != null) {
      this.hist.cpu.push(s.cpu_pct);
      h.push(`<div class="mon"><h5>cpu · ram</h5>
        <div class="big">${Math.round(s.cpu_pct)}%</div>${this.gauge(s.cpu_pct, s.cpu_pct > 85 ? 'hot' : '')}
        <div class="row2"><span>mem</span><span class="v">${(s.mem?.used_gb || 0).toFixed(1)}/${s.mem?.total_gb} GiB</span></div>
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
      `<span class="oc">${esc(m.name.split(':')[0])} · ${m.vram_gb} GiB</span>`).join('') || '<span class="muted">idle</span>';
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
const TRIG_GLYPH = { cron: '◷', file: '⛁', flow: '⇄', webhook: '⟐', manual: '▶' };
// card footer icons — plain text glyphs (no emoji color), tinted violet by CSS
const TRIG_ICON = { cron: '◷', file: '⛁', flow: '⇄', webhook: '⟐' };

async function viewTriggers() {
  const stale = guard();
  setNav('triggers');
  const { triggers } = await api.get('/api/triggers');
  if (!authOk || stale()) return;
  $('#page').innerHTML = `<div class="screen"><h1>Triggers</h1>
    ${(triggers || []).length ? `<div class="cards">${triggers.map((t, i) => `
      <div class="fcard tcard ${t.enabled ? '' : 'off'}" data-flow="${esc(t.flow)}" data-idx="${t.idx}">
        <div class="tkind">${TRIG_GLYPH[t.kind] || '•'}<span>${t.kind}</span></div>
        <h3>${esc(t.flow)}</h3>
        <div class="scard-when">${esc(t.kind === 'cron' ? cronDesc(t.trigger?.expr) || t.summary : t.summary)}</div>
        <div class="scard-next">${t.kind === 'cron'
          ? (t.next_fire ? `next fire <b>${stamp(t.next_fire)}</b> <span class="muted">· ${esc(relTime(t.next_fire))}</span>`
              : '<span class="muted">no upcoming fire</span>')
          : t.kind === 'webhook'
            ? `<button class="hook-url" data-copy="${esc(location.origin + (t.hook_url || ''))}" title="copy the POST url — it carries its own key"><code>${esc((t.hook_url || '').replace(/key=.*/, 'key=…'))}</code> copy</button>`
            : `<span class="muted">${t.enabled ? 'listening' : 'disabled'}</span>`}</div>
        <div class="scard-next muted">${t.last_fired ? `last fired ${ago(t.last_fired)}` : 'never fired'}</div>
        <div class="row"><button class="go" data-fire>▶ fire now</button>
          <a class="go" href="#/flow/${esc(t.flow)}">edit</a></div>
      </div>`).join('')}</div>`
      : `<div class="fcard scard-empty empty-state">
         <img class="empty-mark" src="/static/logo.svg" alt="">
         <div class="empty-title">no triggers yet</div>
         <div class="meta">triggers launch flows — a fired run joins the single-lane queue and waits its turn<br><br>
           open a flow and click the <b>● start</b> terminal — add cron / file-watch / flow-event / webhook triggers there (or write a <code>triggers:</code> list in the spec)</div></div>`}</div>`;
  document.querySelectorAll('[data-copy]').forEach(b => b.onclick = () =>
    navigator.clipboard.writeText(b.dataset.copy).then(() => toast('webhook url copied', 'ok'), () => toast(b.dataset.copy)));
  document.querySelectorAll('[data-fire]').forEach(b => b.onclick = async () => {
    const card = b.closest('.tcard');
    const r = await api.post('/api/triggers/fire',
      { flow: card.dataset.flow, idx: +card.dataset.idx });
    if (r.data.run_id) location.hash = `#/run/${r.data.run_id}`;
    else askMsg({ title: 'could not fire', msg: esc(r.data.error || JSON.stringify(r.data)) });
  });
}

// ---------------------------------------------------------------- editor
async function viewEditor(fid) {
  const stale = guard();
  setNav('flows', `edit <b>${esc(fid)}</b>`);
  const d = await api.get(`/api/flows/${fid}`);
  if (!authOk || stale()) return;
  if (!d.flow) {
    $('#page').innerHTML = `<div class="screen"><h1>${esc(fid)}</h1><p class="err">${(d.errors || [d.error || 'not found']).map(esc).join('<br>')}</p>
      ${d.yaml ? `<p class="muted">The canvas can't draw a spec it can't parse. Fix it with <code>qflow edit ${esc(fid)}</code> and reload.</p><pre class="yaml">${esc(d.yaml)}</pre>` : ''}</div>`;
    return;
  }
  const flow = d.flow;

  $('#page').innerHTML = `
    <div id="editor">
      <div id="flowbar">
        <span id="fb-id">${esc(flow.id)}</span>
        <div id="flow-props"></div>
        <span class="fb-gap"></span>
        <button class="quiet" id="undo" title="undo — ctrl z" aria-label="undo">↶</button>
        <button class="quiet" id="redo" title="redo — ctrl shift z" aria-label="redo">↷</button>
        <button class="quiet" id="tidy" title="tidy layout — l">tidy</button>
        <button class="primary" id="save">save</button>
        <button class="go" id="run">▶ run</button>
        <span class="status${d.errors?.length ? ' err' : ''}" id="vstatus">${d.errors?.length ? 'invalid' : 'unchanged'}</span>
      </div>
      <div id="blocksbar">
        <button class="go" id="quants-fold"><span class="caret">▾</span>quants</button><div id="pal-models"></div>
        <span class="blk-lab">nodes</span>
        <div class="pal-item" data-new="script">≡ script<div class="sub">shell</div></div>
        <div class="pal-item" data-new="notify">◔ notify<div class="sub">send a ping</div></div>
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
    onChange: () => { if (loaded) { touch(); record(); } },
  });
  let loaded = false;
  const touch = () => {
    dirty = true;
    const vs = $('#vstatus'); vs.textContent = '● modified'; vs.className = 'status mod'; $('#save').disabled = false;
  };
  // undo — snapshots of the whole document; a spec is a few KB
  const past = [], future = [];
  const snap = () => JSON.stringify({ g: g.toSpec(), t: flow.triggers, n: flow.notify, d: flow.description });
  let now = '';
  const record = debounce(() => {
    const s = snap();
    if (s === now) return;
    past.push(now); if (past.length > 100) past.shift();
    future.length = 0; now = s; paintUndo();
  }, 180);
  const paintUndo = () => { if ($('#undo')) { $('#undo').disabled = !past.length; $('#redo').disabled = !future.length; } };
  const travel = (from, to) => {
    if (!from.length) return;
    to.push(now); now = from.pop();
    const s = JSON.parse(now), view = g.view;
    flow.triggers = s.t; flow.notify = s.n; flow.description = s.d;
    loaded = false;
    g.sel = null; g.loadSpec(s.g); g.view = view; paintDeco(); paintProps(null); g.render();
    loaded = true; touch(); paintUndo();
  };
  const tidy = () => { g.autoLayout(); g.onChange(); };
  g.loadSpec(flow);
  g.fitView();
  flow.triggers = flow.triggers || [];
  flow.notify = flow.notify || {};
  const otherFlows = (await api.get('/api/flows')).flows?.map(f => f.id).filter(i => i !== flow.id) || [];
  if (stale()) return;
  const trigLabel = t => t.enabled === false ? `${TRIG_GLYPH[t.kind] || '•'} off`
    : ({ cron: `◷ ${t.expr || ''}`, file: `⛁ ${(t.globs || []).join(',')}`,
         flow: `⇄ ${t.flow || ''}:${t.status || '*'}`, webhook: `⟐ ${t.name || ''}` })[t.kind] || t.kind;
  const paintDeco = () => {
    g.setDecor('start', (flow.triggers || []).map(trigLabel));
    g.setDecor('end', (flow.notify?.channels || []).map(c =>
      `◔ ${c.type} ${(flow.notify.on || []).join('/')}`));
  };
  paintDeco();
  paintFlowProps(flow);
  paintPalette();
  paintProps(null);
  $('#save').disabled = true;  // unchanged until first edit
  now = snap(); loaded = true; paintUndo();
  $('#undo').onclick = () => travel(past, future);
  $('#redo').onclick = () => travel(future, past);
  $('#tidy').onclick = tidy;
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
      it.innerHTML = `⟩ ${esc(m.name.split(':')[0])}<span class="gb">${m.footprint_gb} GiB</span><div class="sub">${m.name.split(':')[1] || ''} · ${m.quant}</div>`;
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
            kind === 'script' ? { run: 'echo hello' } :
            kind === 'notify' ? { channel: 'desktop', message: 'reached {node}' } : {});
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
      <label class="fb-f">on_fail <select id="f-onfail"><option>stop</option><option ${f.on_fail === 'continue' ? 'selected' : ''}>continue</option></select></label>
      <span class="fb-hint" title="triggers live on the ● start terminal · notifications on the ◎ end terminal">◷→● ◔→◎</span>`;
    $('#flow-props').onchange = () => g.onChange();
  }

  // ---------------- trigger editor (on the ● start terminal) --------------
  const TRIG_BLURB = {
    cron: 'runs on a clock — pick a preset or write a 5-field cron (minute hour day month weekday)',
    file: 'fires when matching files appear or change — polled every ~15 s',
    flow: 'fires when another flow\'s run reaches a status — this is how you chain pipelines',
    webhook: 'fires on a POST to a secret URL — CI, deploy hooks, external events',
  };
  const CRON_MODES = [
    ['q15', 'every 15 min'], ['hour', 'hourly'], ['day', 'daily at…'],
    ['week', 'weekdays at…'], ['custom', 'custom'],
  ];
  const cronMode = t => {
    const e = (t.expr || '').trim();
    if (e === '*/15 * * * *') return 'q15';
    if (e === '0 * * * *') return 'hour';
    if (/^\d+ \d+ \* \* \*$/.test(e)) return 'day';
    if (/^\d+ \d+ \* \* 1-5$/.test(e)) return 'week';
    return t._mode || 'custom';
  };
  const exprFor = (mode, time) => {
    const [h, m] = (time || '07:00').split(':');
    return { q15: '*/15 * * * *', hour: '0 * * * *',
             day: `${+m} ${+h} * * *`, week: `${+m} ${+h} * * 1-5` }[mode];
  };
  const cronTimeOf = e => {
    const m = (e || '').match(/^(\d+) (\d+) \* \*/);
    return m ? `${String(m[2]).padStart(2, '0')}:${String(m[1]).padStart(2, '0')}` : '07:00';
  };
  function trigFields(t, i) {
    const f = (k, ph = '') => `<input data-i="${i}" data-f="${k}" value="${esc(t[k] ?? '')}" placeholder="${ph}">`;
    const blurb = `<div class="t-blurb">${TRIG_BLURB[t.kind] || ''}</div>`;
    switch (t.kind) {
      case 'cron': {
        const mode = cronMode(t);
        const timey = mode === 'day' || mode === 'week';
        return `<div class="trow-f">${blurb}
          <div class="chips preset-row">${CRON_MODES.map(([k, l]) =>
            `<span class="chip sm ${mode === k ? 'on' : ''}" data-pre="${i}:${k}">${l}</span>`).join('')}</div>
          ${timey ? `<input type="time" data-i="${i}" data-f="_time" value="${cronTimeOf(t.expr)}">` : ''}
          ${mode === 'custom' ? `<label>cron expression</label>${f('expr', '0 7 * * *')}` : ''}
          <div class="t-desc">${esc(cronDesc(t.expr) || 'custom schedule')}</div>
          <div class="cron-prev" data-prev="${i}"></div></div>`;
      }
      case 'file': return `<div class="trow-f">${blurb}
        <label>watch globs (comma)</label><input data-i="${i}" data-f="globs" value="${esc((t.globs || []).join(', '))}" placeholder="~/out/*.jsonl">
        <div class="file-prev muted small" data-fprev="${i}"></div>
        <label>debounce s — wait this long after the last change</label><input data-i="${i}" data-f="debounce_s" type="number" min="0" value="${t.debounce_s ?? 5}"></div>`;
      case 'flow': return `<div class="trow-f">${blurb}
        <label>when flow</label><select data-i="${i}" data-f="flow">
          <option value="">— pick —</option>${otherFlows.map(x => `<option ${x === t.flow ? 'selected' : ''}>${esc(x)}</option>`).join('')}</select>
        <label>reaches status</label><select data-i="${i}" data-f="status">${['completed', 'failed', 'aborted', '*'].map(s => `<option ${s === (t.status || 'completed') ? 'selected' : ''}>${s}</option>`).join('')}</select>
        <label class="chk"><input type="checkbox" data-i="${i}" data-f="pass_artifacts" ${t.pass_artifacts !== false ? 'checked' : ''}> pass its run dir (QFLOW_TRIGGER_RUN_DIR) so this flow can use its artifacts</label></div>`;
      case 'webhook': return `<div class="trow-f">${blurb}
        <label>hook name</label>${f('name', 'deploy')}
        <div class="muted small">POST /api/hooks/${esc(flow.id)}/${esc(t.name || '<name>')}?key=… — the keyed URL shows on the Triggers screen after save</div></div>`;
      default: return '';
    }
  }
  function paintTrigProps(pb) {
    pb.className = '';
    const trigs = flow.triggers;
    pb.innerHTML = `<div class="term-tag">● start terminal — triggers launch this flow</div>
      <div class="field"><label>triggers</label>
      <div id="trows">${trigs.length ? trigs.map((t, i) => `
        <div class="trow"><div class="trow-h">
          <span class="tgl">${TRIG_GLYPH[t.kind] || '•'}</span><b>${esc(t.kind)}</b>
          <label class="chk sm"><input type="checkbox" data-i="${i}" data-f="enabled" ${t.enabled !== false ? 'checked' : ''}>on</label>
          <button class="go danger sm" data-del="${i}">✕</button></div>
          ${trigFields(t, i)}
          <div class="trow-f"><label>cooldown s — ignore fires for this long after one launches</label><input data-i="${i}" data-f="cooldown_s" type="number" min="0" value="${t.cooldown_s ?? 0}"></div>
        </div>`).join('') : '<div class="muted">manual launch only — add a trigger below</div>'}</div>
      <div class="tadd">
        ${[['cron', '◷ cron'], ['file', '⛁ file watch'], ['flow', '⇄ flow event'], ['webhook', '⟐ webhook']]
          .map(([k, l]) => `<button class="go" data-add="${k}">${l}</button>`).join('')}
      </div></div>
      <div class="muted small" style="margin-top:8px">runs queue — a fired trigger while busy merges (same flow can't stack)</div>`;
    const defaults = {
      cron: { kind: 'cron', expr: '0 7 * * *', _mode: 'day' },
      file: { kind: 'file', globs: [], debounce_s: 5 },
      flow: { kind: 'flow', flow: '', status: 'completed', pass_artifacts: true },
      webhook: { kind: 'webhook', name: 'hook' },
    };
    const cronPrev = async (i) => {
      const box = pb.querySelector(`[data-prev="${i}"]`);
      const r = await api.get(`/api/cron/preview?expr=${encodeURIComponent(trigs[i].expr || '')}`);
      if (box) box.innerHTML = 'next: ' + ((r.next || []).map(x =>
        `<span class="chip sm">${stamp(x).slice(0, 16)}</span>`).join('')
        || '<span class="muted small">not a valid cron yet</span>');
    };
    const filePrev = async (i) => {
      const box = pb.querySelector(`[data-fprev="${i}"]`);
      const g_ = (trigs[i].globs || [])[0];
      if (!box || !g_) { if (box) box.textContent = ''; return; }
      const r = await api.get(`/api/files/preview?glob=${encodeURIComponent(g_)}`);
      box.innerHTML = r.count
        ? `👁 ${r.count} match${r.count > 1 ? 'es' : ''} now — e.g. ${esc((r.matches || [])[0] || '')}`
        : '👁 nothing matches yet — it fires when files appear';
    };
    trigs.forEach((t, i) => { if (t.kind === 'cron') cronPrev(i); if (t.kind === 'file') filePrev(i); });
    pb.querySelectorAll('[data-pre]').forEach(c => c.onclick = () => {
      const [i, mode] = c.dataset.pre.split(':');
      const t = trigs[+i];
      t._mode = mode;
      if (mode !== 'custom') t.expr = exprFor(mode, t._time || cronTimeOf(t.expr));
      paintDeco(); paintTrigProps(pb); g.onChange();
    });
    pb.querySelectorAll('[data-add]').forEach(b => b.onclick = () => {
      trigs.push({ ...defaults[b.dataset.add], enabled: true, cooldown_s: 0 });
      paintDeco(); paintTrigProps(pb); g.onChange();
    });
    pb.querySelectorAll('[data-del]').forEach(b => b.onclick = () => {
      trigs.splice(+b.dataset.del, 1); paintDeco(); paintTrigProps(pb); g.onChange();
    });
    pb.querySelectorAll('input,select').forEach(inp => {
      if (inp.dataset.f === undefined) return;
      inp.onchange = () => {
        const t = trigs[+inp.dataset.i], k = inp.dataset.f;
        if (k === '_time') { t._time = inp.value; t.expr = exprFor(t._mode || cronMode(t), inp.value); }
        else if (inp.type === 'checkbox') t[k] = inp.checked;
        else if (inp.type === 'number') t[k] = parseFloat(inp.value) || 0;
        else if (k === 'globs') t[k] = inp.value.split(',').map(s => s.trim()).filter(Boolean);
        else t[k] = inp.value;
        paintDeco(); g.onChange();
      };
      if (inp.dataset.f === 'expr') inp.oninput = debounce(() => cronPrev(+inp.dataset.i), 350);
      if (inp.dataset.f === '_time') inp.oninput = debounce(() => paintTrigProps(pb), 500);
      if (inp.dataset.f === 'globs') inp.oninput = debounce(() => filePrev(+inp.dataset.i), 400);
    });
  }

  // ---------------- notify editor (on the ◎ end terminal) -----------------
  const CHAN_BLURB = {
    desktop: 'a notification pops up on this machine — zero setup',
    webhook: 'POSTs a JSON to a URL — ntfy.sh is the easiest push-to-phone option',
    smtp: 'real email — the password comes from a secrets.toml name, never the spec',
    command: 'runs a script with QFLOW_* env vars; {flow} {run_id} {status} also template in',
  };
  function chanFields(c, i) {
    const f = (k, ph = '') => `<input data-ci="${i}" data-f="${k}" value="${esc(c[k] ?? '')}" placeholder="${ph}">`;
    const blurb = `<div class="t-blurb">${CHAN_BLURB[c.type] || ''}</div>`;
    switch (c.type) {
      case 'webhook': return `${blurb}<div class="trow-f"><label>url</label>${f('url', 'https://ntfy.sh/your-topic')}</div>`;
      case 'command': return `${blurb}<div class="trow-f"><label>run</label><input data-ci="${i}" data-f="run" value="${esc(c.run ?? '')}" placeholder="bash notify.sh — gets QFLOW_* env"></div>`;
      case 'smtp': return `${blurb}<div class="trow-f"><label>to</label>${f('to', 'me@example.com')}<label>host</label>${f('host', 'smtp.example.com')}
        <label>port</label><input data-ci="${i}" data-f="port" type="number" value="${c.port ?? 587}">
        <label>user</label>${f('user', 'qflow@example.com')}
        <label>password secret</label><input data-ci="${i}" data-f="password_secret" value="${esc(c.password_secret ?? '')}" placeholder="SMTP_PASS — a secrets.toml name" list="secnames"></div>`;
      default: return blurb;
    }
  }
  function paintNfyProps(pb) {
    pb.className = '';
    const nfy = flow.notify;
    nfy.on = nfy.on || ['failed'];
    nfy.channels = nfy.channels || [];
    pb.innerHTML = `<div class="term-tag">◎ end terminal — notifications about the run</div>
      <div class="field"><label>notify when</label><div class="chips">
        ${['completed', 'failed', 'aborted'].map(s =>
          `<span class="chip ${nfy.on.includes(s) ? 'on' : ''}" data-on="${s}">${s}</span>`).join('')}
      </div></div>
      <div class="field"><label>channels</label>
      <div id="crows">${nfy.channels.length ? nfy.channels.map((c, i) => `
        <div class="trow"><div class="trow-h"><b>${esc(c.type)}</b>
          <button class="go danger sm" data-cdel="${i}">✕</button></div>
          ${chanFields(c, i)}</div>`).join('') : '<div class="muted">no channels — the run ends silently</div>'}</div>
      <div class="tadd">
        ${['desktop', 'webhook', 'smtp', 'command'].map(t => `<button class="go" data-cadd="${t}">${t}</button>`).join('')}
      </div></div>
      <div class="field"><label>message template</label><input id="nf-msg" value="${esc(nfy.message || '')}" placeholder="{flow_name} → {status} ({error}) — blank = auto"></div>
      <div class="muted small" style="margin-top:8px">sent by the daemon — SMTP passwords come from secrets.toml names, never the spec. Mid-flow pings: use a ◔ notify node instead.</div>
      <datalist id="secnames"></datalist>`;
    api.get('/api/secrets').then(r =>
      $('#secnames').innerHTML = (r.secrets || []).map(s => `<option value="${esc(s)}">`).join(''));
    pb.querySelectorAll('[data-on]').forEach(c => c.onclick = () => {
      const s = c.dataset.on;
      nfy.on = nfy.on.includes(s) ? nfy.on.filter(x => x !== s) : [...nfy.on, s];
      c.classList.toggle('on'); paintDeco(); g.onChange();
    });
    pb.querySelectorAll('[data-cadd]').forEach(b => b.onclick = () => {
      nfy.channels.push({ type: b.dataset.cadd });
      paintDeco(); paintNfyProps(pb); g.onChange();
    });
    pb.querySelectorAll('[data-cdel]').forEach(b => b.onclick = () => {
      nfy.channels.splice(+b.dataset.cdel, 1); paintDeco(); paintNfyProps(pb); g.onChange();
    });
    pb.querySelectorAll('input[data-ci]').forEach(inp => inp.onchange = () => {
      const c = nfy.channels[+inp.dataset.ci];
      c[inp.dataset.f] = inp.type === 'number' ? (parseFloat(inp.value) || 0) : inp.value;
      g.onChange();
    });
    $('#nf-msg').onchange = () => { nfy.message = $('#nf-msg').value; g.onChange(); };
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
          <div><span>vram</span><b>${flow.vram_gb ? flow.vram_gb + ' GiB' : 'auto'}</b></div>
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
    if (n.kind === 'start') { paintTrigProps(pb); return; }
    if (n.kind === 'end') { paintNfyProps(pb); return; }
    if (n.kind === 'notify') {
      pb.innerHTML = `
        <div class="field"><label>id</label><input id="p-id" value="${n.id}"></div>
        <div class="field"><label>channel</label><select id="p-channel">
          ${['desktop', 'webhook', 'command'].map(c => `<option ${p.channel === c ? 'selected' : ''}>${c}</option>`).join('')}
        </select></div>
        <div class="field"><label>message</label><textarea id="p-message" rows="3" placeholder="supports {flow} {run_id} {node} {status} {trigger}">${esc(p.message || '')}</textarea></div>
        <div class="field" id="nf-url" ${p.channel !== 'webhook' ? 'hidden' : ''}><label>webhook url</label><input id="p-url" value="${esc(p.url || '')}" placeholder="https://ntfy.sh/your-topic"></div>
        <div class="field" id="nf-run" ${p.channel !== 'command' ? 'hidden' : ''}><label>run</label><input id="p-run" value="${esc(p.run || '')}" placeholder="bash ping.sh — gets QFLOW_* env"></div>
        <div class="field"><label>on_fail</label><select id="p-onfail">
          <option ${p.on_fail !== 'stop' ? 'selected' : ''}>continue</option>
          <option ${p.on_fail === 'stop' ? 'selected' : ''}>stop</option></select></div>
        <div class="actions"><button class="go danger" id="del-node">delete</button></div>`;
      const applyN = () => {
        const np = n.props;
        np.channel = $('#p-channel').value;
        np.message = $('#p-message').value;
        np.url = $('#p-url').value; np.run = $('#p-run').value;
        np.on_fail = $('#p-onfail').value;
        const nid = $('#p-id').value.trim();
        rename(n, nid);
        $('#nf-url').hidden = np.channel !== 'webhook';
        $('#nf-run').hidden = np.channel !== 'command';
        g.render(); g.onChange();
      };
      pb.querySelectorAll('input,select,textarea').forEach(i => i.onchange = applyN);
      $('#del-node').onclick = () => { g.removeNode(n.id); paintProps(null); };
      return;
    }
    if (n.kind === 'fork' || n.kind === 'join') {
      const nchains = (n.props.branches || []).length;
      pb.innerHTML = `<div class="field"><label>id</label><input id="p-id" value="${n.id}"></div>
        <div class="field"><label>note</label><input id="p-note" value="${esc(p.note || '')}"></div>
        ${n.kind === 'fork' ? `
        <div class="field"><label class="chk"><input type="checkbox" id="p-par" ${p.parallel ? 'checked' : ''}> parallel — chains run concurrently (∥)</label>
          <div class="muted small">${nchains ? `${nchains} declared chains` : 'needs declared <code>branches:</code> in YAML — edge fan-out stays sequential'} — VRAM need sums across chains</div></div>` : ''}
        <div class="actions"><button class="go danger" id="del-node">delete</button></div>`;
      bindProps(n);
      const par = $('#p-par');
      if (par) par.onchange = () => { n.props.parallel = par.checked; g.render(); g.onChange(); };
      return;
    }
    const curModel = p.model || '', stripped = curModel.replace(/^ollama\//, '');
    const known = models.some(m => m.name === stripped) || !curModel;
    pb.innerHTML = `
      <div class="field"><label>id</label><input id="p-id" value="${n.id}"></div>
      <details class="field dfold"${p.description ? ' open' : ''}>
        <summary>description</summary>
        <textarea id="p-desc" rows="3" placeholder="why this node exists, gotchas, notes…">${esc(p.description || '')}</textarea>
      </details>
      ${n.kind === 'agent' ? `
        <div class="field"><label>model</label><select id="p-model">
          <option value="">— agent default —</option>
          ${curModel && !known ? `<option value="${esc(curModel)}" selected>${esc(curModel)} (saved)</option>` : ''}
          ${models.map(m => `<option value="ollama/${m.name}" ${m.name === stripped ? 'selected' : ''}>ollama/${m.name}</option>`).join('')}
        </select></div>
        <div class="field"><label>agent (persona)</label><input id="p-agent" value="${esc(p.agent || '')}"></div>
        <div class="field"><label>prompt</label><textarea id="p-prompt" rows="4">${esc(p.prompt || '')}</textarea></div>`
      : `<div class="field"><label>run</label><div class="codeedit"><pre class="code-hl"><code id="p-run-hl"></code></pre><textarea id="p-run" rows="4" spellcheck="false">${esc(p.run || '')}</textarea></div></div>`}
      <div class="field"><label>workdir — folder the node runs in</label><input id="p-workdir" value="${esc(p.workdir || '')}" placeholder="~/my-project"></div>
      <div class="field"><label>timeout (min, 0=none)</label><input id="p-timeout" type="number" step="0.5" min="0" value="${p.timeout_min ?? 0}"></div>
      <div class="field"><label>on_fail — continue absorbs the failure</label><select id="p-onfail">
        <option ${p.on_fail !== 'continue' ? 'selected' : ''}>stop</option>
        <option ${p.on_fail === 'continue' ? 'selected' : ''}>continue</option></select></div>
      <div class="field"><label>produces — files to keep (comma)</label><input id="p-produces" value="${esc((p.produces || []).join(', '))}" placeholder="out.txt, report.md — collected as artifacts"></div>
      <div class="field"><label>sandbox — exceptions to the lockdown</label><div class="chips">
        <span class="chip ${p.sandbox?.net === 'full' ? 'on' : ''}" data-sb="net" title="outbound network — default is none">net: full</span>
        <span class="chip ${p.sandbox?.open ? 'on' : ''}" data-sb="open" title="disable the sandbox entirely — flagged as unsafe">open (unsafe)</span>
      </div></div>
      <div class="field"><label>write paths (comma)</label><input id="p-sbwrite" value="${esc((p.sandbox?.write || []).join(', '))}" placeholder="~/backups — extra writable dirs"></div>
      <div class="field"><label>env names — secrets to inject (comma)</label><input id="p-sbenv" value="${esc((p.sandbox?.env || []).join(', '))}" placeholder="FTP_PASS — names from secrets.toml, never values"></div>
      <div class="actions"><button class="go danger" id="del-node">delete</button></div>`;

    const apply = () => {
      const np = n.props;
      np.run = $('#p-run')?.value ?? np.run;
      if (n.kind === 'agent') {
        np.model = $('#p-model')?.value ?? np.model;
        np.agent = $('#p-agent')?.value || '';
        np.prompt = $('#p-prompt')?.value || '';
      }
      const dv = $('#p-desc')?.value ?? '';
      if (dv.trim()) np.description = dv; else delete np.description;
      np.workdir = $('#p-workdir').value;
      np.timeout_min = parseFloat($('#p-timeout').value) || 0;
      np.on_fail = $('#p-onfail').value;
      np.produces = $('#p-produces').value.split(',').map(s => s.trim()).filter(Boolean);
      np.sandbox = np.sandbox || {};
      np.sandbox.write = $('#p-sbwrite').value.split(',').map(s => s.trim()).filter(Boolean);
      np.sandbox.env = $('#p-sbenv').value.split(',').map(s => s.trim()).filter(Boolean);
      const nid = $('#p-id').value.trim();
      rename(n, nid);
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
  function rename(n, to) {
    if (to === n.id || g.renameNode(n.id, to)) return;
    $('#p-id').value = n.id;
    toast(g.nodes.has(to) ? `'${to}' is already a node here` : 'ids: start with a letter, then letters, digits, - or _', 'err');
  }
  function bindProps(n) {
    $('#del-node').onclick = () => { g.removeNode(n.id); paintProps(null); };
    $('#p-id').onchange = () => {
      rename(n, $('#p-id').value.trim());
      g.onChange();
    };
    $('#p-note').onchange = () => { n.props.note = $('#p-note').value; g.onChange(); };
  }

  const save = async () => {
    if (document.activeElement?.closest?.('#props,#flow-props')) document.activeElement.blur();  // commit the field being typed in
    const spec = g.toSpec();
    spec.id = flow.id;
    spec.name = $('#f-name').value || flow.id;
    const desc = flow.description || '';
    if (desc.trim()) spec.description = desc.trim();
    const v = parseFloat($('#f-vram').value);
    if (v > 0) spec.vram_gb = v;
    spec.on_fail = $('#f-onfail').value;
    if (flow.on_vram && flow.on_vram !== 'fail') spec.on_vram = flow.on_vram;
    // triggers/notify are canonical now — legacy `schedule:` migrates into
    // a cron trigger on save; private `_`-keys are engine internals
    const trigs = (flow.triggers || []).map(t =>
      Object.fromEntries(Object.entries(t).filter(([k]) => !k.startsWith('_'))));
    if (trigs.length) spec.triggers = trigs;
    else if (flow.schedule) spec.schedule = flow.schedule;
    const nfy = flow.notify;
    if (nfy?.channels?.length && nfy.on?.length) spec.notify = nfy;
    const sent = snap();
    const r = await api.put(`/api/flows/${flow.id}`, { flow: spec });
    const vs = $('#vstatus');
    if (stale()) return false;
    if (r.data.ok) {
      if (snap() === sent) { dirty = false; $('#save').disabled = true; }
      vs.textContent = r.data.warnings?.length ? `saved, ${r.data.warnings.length} warning${r.data.warnings.length > 1 ? 's' : ''}` : 'saved ✓';
      vs.title = (r.data.warnings || []).join('\n'); vs.className = 'status ok';
    } else { vs.title = vs.textContent = (r.data.errors || [r.data.error || 'save failed'])[0]; vs.className = 'status err'; }
    return !!r.data.ok;
  };
  $('#save').onclick = save;
  // what you see is what runs — pending edits are saved first
  $('#run').onclick = async () => { if (!dirty || await save()) runFlow(flow.id); };
  const onKey = e => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') { e.preventDefault(); save(); return; }
    if (typing(e) || document.querySelector('.modal-wrap,.pal-wrap')) return;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') { e.preventDefault(); e.shiftKey ? travel(future, past) : travel(past, future); return; }
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    if (e.key === 'f') g.fitView();
    if (e.key === 'l') tidy();
    if ((e.key === 'Delete' || e.key === 'Backspace') && g.sel) {
      if (['__start', '__end'].includes(g.sel.id)) return;   // terminals stay
      if (g.sel.type === 'node') g.removeNode(g.sel.id);
      else g.removeEdge(g.sel.a, g.sel.b);
      g.sel = null; paintProps(null);
    }
  };
  document.addEventListener('keydown', onKey);
  return () => {
    document.removeEventListener('keydown', onKey);
    paletteRepaint = null; dirty = false;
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
  const { pulls = {} } = await api.get('/api/models/pulls');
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
// Views load data before they paint. `guard()` tells a slow one that the user
// has moved on; whatever it still set up is torn down as soon as it returns.
let cleanup = null, seq = 0;
const guard = () => { const mine = seq; return () => mine !== seq; };
const VIEWS = [
  [/^#\/flow\/([\w-]+)/, viewEditor, true],
  [/^#\/run\/([\w-]+)/, viewRun, true],
  [/^#\/runs/, viewRuns],
  [/^#\/(?:triggers|schedule)/, viewTriggers],
  [/^/, viewFlows],
];
let here = location.hash;
async function route() {
  if (!authOk) { showLogin(); return; }
  if (dirty && location.hash !== here) {
    const to = location.hash;
    history.replaceState({}, '', here || '#/flows');
    if (!await askConfirm({ title: 'unsaved changes', ok: 'discard', msg: 'This flow has edits that were never saved.' })) return;
    dirty = false;
    location.hash = to;
    return;
  }
  here = location.hash;
  const mine = ++seq;
  cleanup?.(); cleanup = null;
  const h = here || '#/flows';
  const [re, view, canvas] = VIEWS.find(v => v[0].test(h));
  document.body.classList.toggle('canvas', !!canvas);   // canvas views hide the footer
  const done = await view(h.match(re)[1]);
  if (mine === seq) cleanup = done || null; else done?.();
}
let dirty = false;   // the editor holds unsaved edits
addEventListener('beforeunload', e => { if (dirty) e.preventDefault(); });

boot();

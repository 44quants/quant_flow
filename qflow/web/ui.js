// QuantFlow UI kit — escaping, time, toasts, command palette, shortcuts.

export function esc(s) {   // safe in text and in quoted attributes
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// ---------------------------------------------------------------- time
// The daemon stores UTC; people read their own clock.
const p2 = n => String(n).padStart(2, '0');
export const clock = iso => { const d = new Date(iso); return isNaN(d) ? '' : `${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`; };
export const stamp = iso => { const d = new Date(iso || NaN); return isNaN(d) ? '—' : `${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${clock(d)}`; };
export function ago(iso) {
  const s = (Date.now() - new Date(iso || NaN)) / 1000;
  if (!isFinite(s)) return '';
  if (s < 45) return 'just now';
  if (s < 5400) return `${Math.round(s / 60)}m ago`;
  if (s < 129600) return `${Math.round(s / 3600)}h ago`;
  return `${Math.round(s / 86400)}d ago`;
}
export const fmtDur = ms => {
  const s = Math.max(0, Math.round(ms / 1000));
  return s >= 3600 ? `${(s / 3600) | 0}h${p2(((s % 3600) / 60) | 0)}m` : s >= 60 ? `${(s / 60) | 0}m${p2(s % 60)}s` : `${s}s`;
};
export const fmtSize = b => b >= 2 ** 20 ? `${(b / 2 ** 20).toFixed(1)} MiB` : b >= 1024 ? `${(b / 1024).toFixed(1)} KiB` : `${b} B`;

// ---------------------------------------------------------------- energy
export const fmtWh = wh => wh >= 1000 ? `${(wh / 1000).toFixed(2)} kWh` : wh >= 10 ? `${Math.round(wh)} Wh`
  : wh >= 0.1 ? `${wh.toFixed(1)} Wh` : '<0.1 Wh';
export const fmtCost = (cost, conf) => cost == null ? ''
  : `${cost > 0 && cost < 0.01 ? '<0.01' : cost.toFixed(2)} ${conf?.currency || ''}`.trim();
// what the number is made of, for tooltips
export const energyTip = e => `graphics cards ${fmtWh(e.gpu_wh)}`
  + (e.cpu_wh != null ? ` + processor ${fmtWh(e.cpu_wh)}` : '')
  + (e.rest_wh > 0 ? ` + rest of the PC ${fmtWh(e.rest_wh)}` : '')
  + (e.loss_wh > 0 ? ` + lost in the power supply ${fmtWh(e.loss_wh)}` : '');

// ---------------------------------------------------------------- models
// What a step's `model` says: runtime/name. The same list as in servers.py.
const RUNTIMES = ['ollama', 'basalt', 'llama.cpp', 'vllm', 'sglang', 'server'];
export function splitModel(model) {
  const i = (model || '').indexOf('/'), head = (model || '').slice(0, i);
  return i > 0 && RUNTIMES.includes(head) ? [head, model.slice(i + 1)] : ['', model || ''];
}

// ---------------------------------------------------------------- toast
export function toast(msg, kind = '') {
  let box = document.getElementById('toasts');
  if (!box) {
    box = document.createElement('div');
    box.id = 'toasts'; box.setAttribute('role', 'status');
    document.body.appendChild(box);
  }
  const t = document.createElement('div');
  t.className = `toast ${kind}`;
  t.textContent = msg;
  box.appendChild(t);
  setTimeout(() => { t.classList.add('bye'); setTimeout(() => t.remove(), 250); }, 3200);
}

// ---------------------------------------------------------------- palette
// Subsequence match; runs and word starts score higher.
function score(q, text) {
  const t = text.toLowerCase();
  let s = 0, at = -1, run = 0;
  for (const ch of q) {
    const i = t.indexOf(ch, at + 1);
    if (i < 0) return -1;
    run = i === at + 1 ? run + 1 : 0;
    s += 1 + run * 2 + (i === 0 || /[\s\-_:/]/.test(t[i - 1]) ? 4 : 0);
    at = i;
  }
  return s - t.length * 0.02;
}

let paletteOpen = false;
export async function palette(getItems, { ask = 'run a flow, open a view…', title = 'command palette' } = {}) {
  if (paletteOpen || document.querySelector('.modal-wrap')) return;
  paletteOpen = true;
  const back = document.activeElement;
  const w = document.createElement('div');
  w.className = 'pal-wrap';
  w.innerHTML = `<div class="pal" role="dialog" aria-label="${esc(title)}">
    <div class="pal-in"><span>⟩</span><input placeholder="${esc(ask)}" spellcheck="false" autocomplete="off" aria-label="command"></div>
    <div class="pal-list" role="listbox"></div>
    <div class="pal-foot"><kbd>↑↓</kbd> move <kbd>enter</kbd> go <kbd>esc</kbd> close</div></div>`;
  document.body.appendChild(w);
  const inp = w.querySelector('input'), list = w.querySelector('.pal-list');
  let items = [], hits = [], cur = 0;
  const close = () => { paletteOpen = false; w.remove(); back?.focus?.(); };
  const go = i => { const h = hits[i]; if (h) { close(); h.run(); } };
  const mark = () => {
    list.querySelectorAll('.pal-row').forEach((r, i) => r.classList.toggle('sel', i === cur));
    list.querySelector('.sel')?.scrollIntoView({ block: 'nearest' });
  };
  const paint = () => {
    const q = inp.value.trim().toLowerCase().replace(/\s+/g, '');
    hits = q ? items.map(it => [Math.max(score(q, it.label), it.deep ? score(q, it.hint) - 6 : -1), it]).filter(x => x[0] >= 0)
      .sort((a, b) => b[0] - a[0]).map(x => x[1]) : items;
    hits = hits.slice(0, 60); cur = 0;
    list.innerHTML = hits.map((h, i) => `<div class="pal-row" role="option" data-i="${i}"><i>${h.icon || ''}</i><span>${esc(h.label)}</span><em>${esc(h.hint || '')}</em></div>`).join('')
      || '<div class="pal-none">nothing matches</div>';
    mark();
  };
  inp.oninput = paint;
  inp.onkeydown = e => {
    if (e.key === 'Escape') close();
    else if (e.key === 'ArrowDown' || (e.ctrlKey && e.key === 'n')) cur = Math.min(cur + 1, hits.length - 1);
    else if (e.key === 'ArrowUp' || (e.ctrlKey && e.key === 'p')) cur = Math.max(cur - 1, 0);
    else if (e.key === 'Enter') { e.stopPropagation(); return go(cur); }
    else return;
    e.preventDefault(); e.stopPropagation(); mark();
  };
  w.onpointerdown = e => { if (e.target === w) close(); };
  list.onclick = e => { const r = e.target.closest('.pal-row'); if (r) go(+r.dataset.i); };
  list.onpointermove = e => { const r = e.target.closest('.pal-row'); if (r && +r.dataset.i !== cur) { cur = +r.dataset.i; mark(); } };
  inp.focus();
  items = await getItems();
  if (paletteOpen) paint();
}

// ---------------------------------------------------------------- shortcuts
const KEYS = [
  ['ctrl k', 'command palette'], ['g f', 'flows'], ['g r', 'runs'], ['g t', 'triggers'],
  ['?', 'this sheet'], null,
  ['ctrl s', 'editor: save'], ['ctrl z', 'editor: undo'], ['ctrl shift z', 'editor: redo'],
  ['a', 'editor: add the next step'], ['b', 'editor: add a step alongside'], ['t', 'editor: try this step'],
  ['arrows', 'editor: walk between steps'], ['enter', 'editor: edit this step'], ['esc', 'editor: back to the canvas'],
  ['ctrl d', 'editor: duplicate step'], ['del', 'editor: delete, the line stays connected'],
  ['f', 'canvas: fit to view'], ['l', 'editor: tidy layout'],
];
export function helpSheet() {
  if (document.querySelector('.modal-wrap')) return;
  const w = document.createElement('div');
  w.className = 'modal-wrap';
  w.innerHTML = `<div class="modal keys" role="dialog" aria-label="keyboard shortcuts"><h4>keyboard</h4>${KEYS.map(k => k
    ? `<div class="krow"><span>${k[0].split(' ').map(x => `<kbd>${x}</kbd>`).join(' ')}</span><em>${k[1]}</em></div>` : '<hr>').join('')}</div>`;
  const close = () => { w.remove(); document.removeEventListener('keydown', kd, true); };
  const kd = e => { if (['Escape', '?', 'Enter'].includes(e.key)) { e.stopPropagation(); close(); } };
  document.addEventListener('keydown', kd, true);
  w.onclick = close;
  document.body.appendChild(w);
}
export const typing = e => !!e.target.closest?.('input,textarea,select,[contenteditable]');

export function globalKeys({ onPalette, go }) {
  let g = 0;
  document.addEventListener('keydown', e => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); onPalette(); return; }
    if (typing(e) || e.ctrlKey || e.metaKey || e.altKey || document.querySelector('.modal-wrap,.pal-wrap')) return;
    if (e.key === '?') { helpSheet(); return; }
    if (g && Date.now() - g < 900) {
      const to = { f: '#/flows', r: '#/runs', t: '#/triggers' }[e.key];
      g = 0;
      if (to) { e.stopImmediatePropagation(); go(to); }
      return;
    }
    if (e.key === 'g') g = Date.now();
  });
}

// ---------------------------------------------------------------- card art
const KIND_COL = { agent: 'var(--cyan)', script: 'var(--dim)', notify: 'var(--violet)', fork: 'var(--accent)', join: 'var(--accent)' };
// A flow drawn from its own geometry — recognisable before you read the name.
export function thumb(t, W = 300, H = 64) {
  if (!t?.nodes?.length) return '';
  let pts = t.nodes.map(([k, x, y]) => ({ k, x, y }));
  if (pts.some(p => p.x == null)) {   // never opened in the editor: rank by depth
    const d = pts.map(() => 0);
    for (let i = 0; i < pts.length; i++) for (const [a, b] of t.edges) d[b] = Math.max(d[b], Math.min(pts.length, d[a] + 1));
    const n = {};
    pts = pts.map((p, i) => ({ k: p.k, x: d[i] * 240, y: (n[d[i]] = (n[d[i]] ?? -1) + 1) * 130 }));
  }
  const bar = k => k === 'fork' || k === 'join';
  pts.forEach(p => { p.w = bar(p.k) ? 220 : 176; p.h = bar(p.k) ? 16 : 76; });
  const x0 = Math.min(...pts.map(p => p.x)), x1 = Math.max(...pts.map(p => p.x + p.w));
  const y0 = Math.min(...pts.map(p => p.y)), y1 = Math.max(...pts.map(p => p.y + p.h));
  const s = Math.min(.17, (W - 8) / (x1 - x0), (H - 8) / (y1 - y0));
  const ox = 4 - x0 * s, oy = H / 2 - (y0 + y1) / 2 * s;
  const X = v => (v * s + ox).toFixed(1), Y = v => (v * s + oy).toFixed(1);
  const lines = t.edges.map(([a, b]) => {
    const p = pts[a], q = pts[b], back = q.x + q.w < p.x;
    const ax = back ? p.x : p.x + p.w, bx = back ? q.x + q.w : q.x, m = (ax + bx) / 2;
    return `<path d="M${X(ax)} ${Y(p.y + p.h / 2)}C${X(m)} ${Y(p.y + p.h / 2)} ${X(m)} ${Y(q.y + q.h / 2)} ${X(bx)} ${Y(q.y + q.h / 2)}"/>`;
  }).join('');
  return `<svg class="thumb" viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMinYMid meet" aria-hidden="true"><g class="tl">${lines}</g>${pts.map(p =>
    `<rect x="${X(p.x)}" y="${Y(p.y)}" width="${(p.w * s).toFixed(1)}" height="${Math.max(2, p.h * s).toFixed(1)}" rx="2" fill="${KIND_COL[p.k] || 'var(--dim)'}"/>`).join('')}</svg>`;
}

// Last runs as bars: height = duration relative to the longest, color = outcome.
export function history(runs) {
  if (!runs?.length) return '<div class="hist none">never run</div>';
  const dur = r => Math.max(0, (Date.parse(r.finished_at) || Date.now()) - Date.parse(r.started_at || r.created_at));
  const max = Math.max(...runs.map(dur), 1), last = runs.at(-1);
  return `<div class="hist">${runs.map(r =>
    `<a href="#/run/${r.id}" class="hb ${r.status}" title="${esc(`${r.status} · ${fmtDur(dur(r))} · ${stamp(r.created_at)}`)}"><i style="height:${Math.round(20 + 80 * dur(r) / max)}%"></i></a>`).join('')}
    <span>${last.status} ${ago(last.finished_at || last.created_at)}</span></div>`;
}

// QuantFlow graph — model + SVG renderer + pointer interactions.
// Vanilla: one <svg>, one <g> viewport, Pointer Events for mouse+touch.
// Model (nodes/edges/view) is pure data; renderer is replaceable.
// The canvas only reports gestures (onConnect, onInsert…). What they do to the
// flow is decided by qflow/edit.py, the same code the CLI uses.

const NODE_W = 176, NODE_H = 76, BAR_W = 220, BAR_H = 16, TERM_R = 13;

export class Graph {
  constructor(svg, opts = {}) {
    this.svg = svg;
    this.editable = opts.editable !== false;
    svg.classList.toggle('ro', !this.editable);  // read-only: click not drag
    this.onSelect = opts.onSelect || (() => {});
    this.onChange = opts.onChange || (() => {});
    this.onConnect = opts.onConnect || (() => {});    // (from, to) wire dropped on a step
    this.onPick = opts.onPick || (() => {});          // (place, world pos?) "add something here"
    this.onSplice = opts.onSplice || (() => {});      // (id, a, b) loose step dropped on a wire
    this.marks = {};          // node_id -> {level, text} problem badges
    this.onUserView = opts.onUserView || (() => {});  // user took the camera (pan/zoom/minimap)
    this.nodes = new Map();   // id -> {id,kind,x,y,w,h,props}
    this.edges = [];          // [{a,b}]
    this.view = { tx: 60, ty: 60, s: 1 };
    // toolbars wrap and panels open after the first fit
    new ResizeObserver(() => { if (this._fitted) this.fitView(); }).observe(svg);
    this.state = {};          // node_id -> run status (run view)
    this.decor = { start: [], end: [] };  // label chips on terminals
    this.sel = null;          // {type:'node'|'edge', ...}
    this._pointers = new Map();
    this._mode = null;
    this._pinch = null;
    this._build();
    this._bind();
  }

  // ---------------- model ----------------
  moveNode(id, x, y) { const n = this.nodes.get(id); if (n) { n.x = x; n.y = y; this.render(); } }
  setNodeState(id, st) {
    if (this.state[id] === st) return;
    this.state[id] = st;
    this.render();
  }
  setMarks(m) { this.marks = m; this.render(); }
  // steps that are finished when `id` starts, nearest first
  before(id) {
    const out = [], todo = [id];
    while (todo.length) {
      const x = todo.shift();
      for (const e of this.edges) if (e.b === x && !out.includes(e.a) && e.a !== id) { out.push(e.a); todo.push(e.a); }
    }
    return out.filter(i => !['start', 'end', 'fork', 'join'].includes(this.nodes.get(i)?.kind));
  }
  loose(id) { return !this.edges.some(e => e.a === id || e.b === id); }
  // the closest step in a direction, for arrow keys
  toward(id, dx, dy) {
    const c = n => ({ x: n.x + n.w / 2, y: n.y + n.h / 2 }), at = c(this.nodes.get(id));
    let best = null, cost = Infinity;
    for (const n of this.nodes.values()) {
      const x = c(n).x - at.x, y = c(n).y - at.y;
      const ahead = x * dx + y * dy, aside = Math.abs(x * dy) + Math.abs(y * dx);
      if (n.id !== id && ahead > 8 && ahead + aside * 2 < cost) { best = n.id; cost = ahead + aside * 2; }
    }
    return best;
  }
  // trigger/notify chips pinned to the start/end terminals — labels only,
  // the terminal itself stays the selectable/editing handle
  setDecor(which, items) { this.decor[which] = items || []; this.render(); }
  // how far the chips stick out beside a terminal
  _decoW(n) { return Math.max(0, ...(this.decor[n.kind] || []).map(l => chipW(l) + 8)); }

  // ---------------- spec <-> graph ----------------
  loadSpec(f, { keepView = false } = {}) {
    this.nodes.clear(); this.edges = [];
    for (const n of f.nodes || []) {
      this.addNodeSilent(n.id, n.kind, n.x, n.y, { ...n });
    }
    for (const [a, b] of f.edges || []) {
      let ea = a, eb = b;
      if (a === 'start') ea = '__start';
      if (b === 'end') eb = '__end';
      this.edges.push({ a: ea, b: eb });
    }
    // declared fork branches render as chain edges — flagged virtual so
    // they never persist (chain membership lives in `branches`, not edges)
    for (const n of f.nodes || []) {
      if (n.kind !== 'fork' || !n.branches) continue;
      const succ = this.edges.filter(e => e.a === n.id).map(e => e.b);
      for (const chain of n.branches) {
        if (!chain.length) continue;
        this.edges.push({ a: n.id, b: chain[0], v: 1 });
        for (let i = 0; i + 1 < chain.length; i++)
          this.edges.push({ a: chain[i], b: chain[i + 1], v: 1 });
        for (const s of succ)
          this.edges.push({ a: chain[chain.length - 1], b: s, v: 1 });
      }
    }
    const lay = f.layout || {};
    // terminals always render — ● anchors trigger decor/editors, ◎ anchors
    // notify decor/editors; an unwired ◎ simply carries no edge on save
    this.addNodeSilent('__start', 'start', lay.start?.x, lay.start?.y);
    this.addNodeSilent('__end', 'end', lay.end?.x, lay.end?.y);
    const unpositioned = [...this.nodes.values()].filter(n => n.kind !== 'start' && n.kind !== 'end');
    const lost = (f.nodes || []).filter(n => n.x == null || n.y == null).map(n => n.id);
    if (unpositioned.length && lost.length === unpositioned.length) this.autoLayout();
    else {
      // terminals with no saved position (older spec) — park them at the
      // graph edges instead of stacking at the origin
      const placed = unpositioned.filter(n => !lost.includes(n.id));
      const xs = placed.map(n => n.x), ys = placed.map(n => n.y);
      if (xs.length) {
        const st = this.nodes.get('__start'), en = this.nodes.get('__end');
        const cy = (Math.min(...ys) + Math.max(...ys)) / 2 + NODE_H / 2 - TERM_R;   // level with the middle
        if (st && !st.x && !st.y) { st.x = Math.min(...xs) - 140; st.y = cy; }
        if (en && !en.x && !en.y) { en.x = Math.max(...xs) + NODE_W + 140; en.y = cy; }
      }
      if (lost.length) this._place(lost);
      if (!keepView) this.fitView();
    }
    this.render();
  }
  addNodeSilent(id, kind, x, y, props = {}) {
    const dims = kind === 'fork' || kind === 'join'
      ? { w: BAR_W, h: BAR_H }
      : (kind === 'start' || kind === 'end' ? { w: TERM_R * 2, h: TERM_R * 2 }
        : { w: NODE_W, h: NODE_H });
    this.nodes.set(id, { id, kind, x: x || 0, y: y || 0, ...dims, props });
  }
  toSpec() {
    const edges = this.edges.filter(e => !e.v).map(({ a, b }) => [
      a === '__start' ? 'start' : a, b === '__end' ? 'end' : b]);
    const st = this.nodes.get('__start'), en = this.nodes.get('__end');
    const layout = {};
    if (st) layout.start = { x: Math.round(st.x), y: Math.round(st.y) };
    if (en) layout.end = { x: Math.round(en.x), y: Math.round(en.y) };
    return {
      nodes: [...this.nodes.values()]
        .filter(n => n.kind !== 'start' && n.kind !== 'end')
        .map(n => ({ ...n.props, id: n.id, kind: n.kind, x: Math.round(n.x), y: Math.round(n.y) })),
      edges,
      ...(Object.keys(layout).length ? { layout } : {}),
    };
  }
  // Steps without a position (just added here, by the CLI or by hand) go next
  // to what they are wired to. Whatever comes later moves right to make room;
  // nothing else changes place.
  _place(ids) {
    const GAP = 78, todo = new Set(ids), at = i => this.nodes.get(i);
    const wires = this.edges.filter(e => at(e.a) && at(e.b));
    const later = (id, seen = new Set()) => {
      for (const e of wires) if (e.a === id && !seen.has(e.b)) { seen.add(e.b); later(e.b, seen); }
      return seen;
    };
    while (todo.size) {
      const id = [...todo].find(i => !wires.some(e => e.b === i && todo.has(e.a))) ?? [...todo][0];
      const n = at(id);
      const ps = wires.filter(e => e.b === id && !todo.has(e.a)).map(e => at(e.a));
      const ss = wires.filter(e => e.a === id && !todo.has(e.b)).map(e => at(e.b));
      const mid = l => l.reduce((t, m) => t + m.y + m.h / 2, 0) / l.length;
      const rest = [...this.nodes.values()].filter(m => m !== n && !todo.has(m.id));
      const right = l => Math.max(...l.map(m => m.x + m.w));
      const back = ps.length && ss.length && Math.max(...ss.map(m => m.x)) < Math.min(...ps.map(m => m.x));
      if (back) n.x = (ps[0].x + ss[0].x) / 2;          // a row running leftwards
      else if (ps.length) n.x = right(ps) + GAP;
      else if (ss.length) n.x = Math.min(...ss.map(m => m.x)) - GAP - n.w;
      else n.x = rest.length ? right(rest) + GAP : 60;
      n.y = (ps.length ? mid(ps) : ss.length ? mid(ss) : rest.length ? mid(rest) : 300) - n.h / 2;
      todo.delete(id);
      if (!back) {
        const need = Math.max(0, ...ss.map(m => n.x + n.w + GAP - m.x));
        if (need) for (const i of later(id)) if (!todo.has(i)) at(i).x += need;
      }
      for (let hit, i = 0; i < 200 && (hit = rest.find(m => n.x < m.x + m.w + 20 && m.x < n.x + n.w + 20
        && n.y < m.y + m.h + 20 && m.y < n.y + n.h + 20)); i++) n.y = hit.y + hit.h + 46;
    }
  }
  // fit everything, unless that makes it too small to work on: then this step
  fitOr(id) {
    this.fitView();
    const n = this.nodes.get(id), r = this.svg.getBoundingClientRect(), s = .7;
    if (!n || this.view.s >= .5 || !r.width) return;
    this.view = { s, tx: r.width / 2 - (n.x + n.w / 2) * s, ty: r.height / 2 - (n.y + n.h / 2) * s };
    this.renderView();
  }
  // pan just enough to bring a step into view
  reveal(id) {
    const n = this.nodes.get(id), r = this.svg.getBoundingClientRect(), { s } = this.view, M = 50;
    if (!n || !r.width) return;
    const x0 = n.x * s + this.view.tx, x1 = x0 + n.w * s, y0 = n.y * s + this.view.ty, y1 = y0 + n.h * s;
    if (x1 > r.width - M) this.view.tx -= x1 - r.width + M; else if (x0 < M) this.view.tx += M - x0;
    if (y1 > r.height - M) this.view.ty -= y1 - r.height + M; else if (y0 < M) this.view.ty += M - y0;
    this.renderView();
  }
  // Columns by longest path from the start, rows ordered by their parents.
  // Deep chains would become one endless line, so those keep the snake.
  autoLayout() {
    const ids = [...this.nodes.keys()], col = {};
    const real = this.edges.filter(e => this.nodes.has(e.a) && this.nodes.has(e.b));
    for (const id of ids) col[id] = this.nodes.get(id).kind === 'start' ? 0 : 1;
    for (let pass = 0, moved = true; moved && pass <= ids.length; pass++) {
      moved = false;
      for (const e of real) if (col[e.b] < col[e.a] + 1) { col[e.b] = col[e.a] + 1; moved = true; }
    }
    const last = Math.max(...Object.values(col));
    const end = [...this.nodes.values()].find(n => n.kind === 'end');
    if (end) col[end.id] = Math.max(col[end.id], ...ids.filter(i => i !== end.id).map(i => col[i] + 1));
    if (last > 9) return this._snakeLayout();
    const cols = [];
    for (const id of ids) (cols[col[id]] ??= []).push(id);
    const row = {};
    let x = 60;
    for (const c of cols) {
      if (!c) continue;
      const rank = id => {
        const ps = real.filter(e => e.b === id && row[e.a] != null).map(e => row[e.a]);
        return ps.length ? ps.reduce((a, b) => a + b, 0) / ps.length : 0;
      };
      const order = c.map(id => [id, rank(id)]).sort((a, b) => a[1] - b[1]);
      const w = Math.max(...c.map(id => this.nodes.get(id).w));
      order.forEach(([id], i) => {
        const n = this.nodes.get(id);
        row[id] = (i - (c.length - 1) / 2) * (NODE_H + 46);
        n.x = x + (w - n.w) / 2;
        n.y = 300 + row[id] - n.h / 2;
      });
      x += w + 78;
    }
    this.fitView();
  }
  _snakeLayout() {
    // Snake (boustrophedon): execution-order walk fills rows alternating
    // direction — compact block that fills the canvas. A node is placed only
    // after all its predecessors, preferring successors of the last-placed
    // node so chains stay contiguous and joins land after their branches.
    const succ = {};
    for (const { a, b } of this.edges) (succ[a] = succ[a] || []).push(b);
    const placed = new Set(), order = [];
    const ready = () => [...this.nodes.keys()].filter(id => !placed.has(id) &&
      !this.edges.some(e => e.b === id && !placed.has(e.a)));
    while (order.length < this.nodes.size) {
      const r = ready();
      if (!r.length) { order.push(...[...this.nodes.keys()].filter(i => !placed.has(i))); break; }
      const last = order[order.length - 1];
      const pick = last && (succ[last] || []).find(m => r.includes(m)) || r[0];
      placed.add(pick); order.push(pick);
    }
    // terminals flank the snake — ● leads, ◎ trails
    const rank = id => ({ start: 0, end: 2 })[this.nodes.get(id).kind] ?? 1;
    order.sort((a, b) => rank(a) - rank(b));

    const n = order.length, cols = Math.max(1, Math.ceil(Math.sqrt(n * 1.4)));
    const CW = NODE_W + 80, CH = NODE_H + 70;
    order.forEach((id, i) => {
      const node = this.nodes.get(id);
      const r = Math.floor(i / cols), c = i % cols;
      node.x = 60 + (r % 2 ? cols - 1 - c : c) * CW + (NODE_W - node.w) / 2;
      node.y = 60 + r * CH + (NODE_H - node.h) / 2;
    });
    this.fitView();
  }
  fitView() {
    if (!this.nodes.size) return;
    const all = [...this.nodes.values()], M = 50;
    const x0 = Math.min(...all.map(n => n.x - (n.kind === 'start' ? this._decoW(n) : 0))) - M;
    const x1 = Math.max(...all.map(n => n.x + n.w + (n.kind === 'end' ? this._decoW(n) : 0))) + M;
    const y0 = Math.min(...all.map(n => n.y)) - 60, y1 = Math.max(...all.map(n => n.y + n.h)) + 60;
    const r = this.svg.getBoundingClientRect();
    if (!r.width) return;
    this._fitted = true;      // until someone pans or zooms, resizing fits again
    const s = Math.min(1.2, r.width / (x1 - x0), r.height / (y1 - y0));
    this.view = { s, tx: (r.width - (x1 - x0) * s) / 2 - x0 * s, ty: (r.height - (y1 - y0) * s) / 2 - y0 * s };
    this.render();
  }

  // ---------------- geometry ----------------
  // Each node's in/out sockets face the dominant flow direction through it:
  // rightward rows get in-left/out-right (default), leftward rows flip.
  // Vertical-dominant edges (row drops) abstain — they must not rotate a
  // node's row orientation.
  _layoutPorts() {
    for (const n of this.nodes.values()) n._td = 0;
    for (const e of this.edges) {
      const a = this.nodes.get(e.a), b = this.nodes.get(e.b);
      if (!a || !b || a === b) continue;
      const dx = (b.x + b.w / 2) - (a.x + a.w / 2), dy = (b.y + b.h / 2) - (a.y + a.h / 2);
      if (Math.abs(dx) < Math.abs(dy) * 0.55) continue;
      const s = Math.sign(dx);
      // fork/join edges are region transitions: they must not set the chain
      // node's direction, but they still orient the bar's own in/out side.
      const FJ = k => k === 'fork' || k === 'join';
      if (!FJ(b.kind)) a._td += s;
      if (!FJ(a.kind)) b._td += s;
    }
    for (const n of this.nodes.values()) {
      const fwd = n._td >= 0;   // tie/absent → rightward (matches legacy layout)
      n.outSide = fwd ? 'right' : 'left';
      n.inSide = fwd ? 'left' : 'right';
    }
  }
  socketPos(n, which) {
    const side = which === 'in' ? (n.inSide || 'left') : (n.outSide || 'right');
    return side === 'left'
      ? { x: n.x, y: n.y + n.h / 2 }
      : { x: n.x + n.w, y: n.y + n.h / 2 };
  }
  _evPos(ev) {
    const r = this.svg.getBoundingClientRect();
    return {
      x: (ev.clientX - r.left - this.view.tx) / this.view.s,
      y: (ev.clientY - r.top - this.view.ty) / this.view.s };
  }

  // ---------------- render ----------------
  _build() {
    const NS = 'http://www.w3.org/2000/svg';
    this.svg.innerHTML = '';
    const defs = document.createElementNS(NS, 'defs');
    // subtle 28px dot lattice — pans/zooms with the graph, doubles as an
    // alignment aid
    defs.innerHTML = `
      <pattern id="qf-dots" width="28" height="28" patternUnits="userSpaceOnUse">
        <circle cx="14" cy="14" r="1.2" fill="var(--grid-dot)"/>
      </pattern>`;
    this.svg.appendChild(defs);
    const bgRect = (cls, fill) => {
      const r = document.createElementNS(NS, 'rect');
      r.setAttribute('x', '-50000'); r.setAttribute('y', '-50000');
      r.setAttribute('width', '100000'); r.setAttribute('height', '100000');
      if (fill) r.setAttribute('fill', fill); else r.setAttribute('class', cls);
      return r;
    };
    this._bgl = document.createElementNS(NS, 'g');
    this._bgl.append(bgRect('gridbg'), bgRect(null, 'url(#qf-dots)'));
    this.svg.appendChild(this._bgl);
    this._vp = document.createElementNS(NS, 'g');
    this.svg.appendChild(this._vp);
    this._edgeG = document.createElementNS(NS, 'g');
    this._nodeG = document.createElementNS(NS, 'g');
    this._tempG = document.createElementNS(NS, 'g');
    this._vp.append(this._edgeG, this._nodeG, this._tempG);
  }
  // Any number of model changes in a frame cost one repaint.
  render() {
    this._applyView();
    this._raf ??= requestAnimationFrame(() => { this._raf = null; this._paint(); });
  }
  // Pan/zoom only moves the camera — two transforms, no DOM rebuild.
  renderView() {
    this._applyView();
    this._vraf ??= requestAnimationFrame(() => { this._vraf = null; this._drawMinimap(); });
  }
  _applyView() {
    const { tx, ty, s } = this.view;
    this._vp.setAttribute('transform', `translate(${tx},${ty}) scale(${s})`);
    this._bgl.setAttribute('transform', `translate(${tx},${ty}) scale(${s})`);
  }
  _paint() {
    const NS = 'http://www.w3.org/2000/svg';
    this._layoutPorts();

    // edges
    this._edgeG.innerHTML = '';
    for (const e of this.edges) {
      const na = this.nodes.get(e.a), nb = this.nodes.get(e.b);
      if (!na || !nb) continue;
      const p = this._edgePath(na, nb);
      const el = document.createElementNS(NS, 'path');
      el.setAttribute('d', p);
      const stB = this.state[e.b];
      let cls = 'edge';
      if (e.v) cls += ' virtual';
      else if (na.kind === 'fork' && na.props?.branches?.length) cls += ' implied';
      if (this.sel?.type === 'edge' && this.sel.a === e.a && this.sel.b === e.b) cls += ' hot';
      else if (stB === 'running') cls += ' active';
      else if (stB === 'done') cls += ' done';
      else if (stB === 'failed') cls += ' fail';
      el.setAttribute('class', cls);
      const wire = document.createElementNS(NS, 'g');
      wire.setAttribute('class', 'wire');
      wire.dataset.a = e.a; wire.dataset.b = e.b;
      const hit = document.createElementNS(NS, 'path');
      hit.setAttribute('d', p); hit.setAttribute('class', `edge-hit${e.v ? ' v' : ''}`);
      hit.dataset.a = e.a; hit.dataset.b = e.b;
      wire.append(hit, el);
      if (this.editable && !cls.includes('implied')) {
        const m = this._curve(na, nb, .5);
        wire.insertAdjacentHTML('beforeend', `<g class="plus" transform="translate(${m.x},${m.y})"
          role="button" aria-label="add a step here"><title>add a step here</title>
          <circle class="pad" r="16"/><circle r="9"/><path d="M-4 0H4M0 -4V4"/></g>`);
      }
      this._edgeG.append(wire);
    }

    // nodes
    this._nodeG.innerHTML = '';
    for (const n of this.nodes.values()) {
      const g = document.createElementNS(NS, 'g');
      const st = this.state[n.id];
      const sel = this.sel?.type === 'node' && this.sel.id === n.id;
      g.setAttribute('class', `node ${n.kind}${st ? ' ' + st : ''}${sel ? ' sel' : ''}`);
      g.setAttribute('transform', `translate(${n.x},${n.y})`);
      g.dataset.id = n.id;

      if (n.kind === 'start' || n.kind === 'end') {
        g.innerHTML = `<circle class="body" cx="${n.w / 2}" cy="${n.h / 2}" r="${TERM_R}" ${n.kind === 'end' ? 'stroke-width="3"' : 'fill="var(--accent)" stroke="var(--line)"'}/>` +
          (n.kind === 'end' ? `<circle cx="${n.w / 2}" cy="${n.h / 2}" r="${TERM_R - 5}" fill="var(--accent)"/>` : '');
        // decor chips — triggers on start ●, notify on end ◎
        const deco = this.decor?.[n.kind] || [];
        const dir = n.kind === 'start' ? -1 : 1;   // left of start, right of end
        deco.forEach((label, i) => {
          const w = chipW(label);
          const cx = n.w / 2, cy = n.h / 2 - (deco.length - 1) * 10 + i * 20;
          const d = document.createElementNS(NS, 'g');
          d.setAttribute('class', `deco ${n.kind}-deco`);
          d.setAttribute('transform', `translate(${cx + dir * (TERM_R + 8 + (dir < 0 ? w : 0))},${cy - 8})`);
          d.innerHTML = `<rect width="${w}" height="16" rx="8"/><text x="8" y="11.5">${esc(label)}</text>`;
          g.appendChild(d);
        });
      } else if (n.kind === 'fork' || n.kind === 'join') {
        // parallel forks are loud: ∥ glyph in the bar + amber label — the
        // user must see that chains share the box (VRAM sums, side effects
        // race) before they run it
        const par = n.kind === 'fork' && n.props?.parallel;
        g.innerHTML = `
          <rect class="body${par ? ' par' : ''}" width="${n.w}" height="${n.h}" rx="4"/>
          ${par ? `<text class="par-glyph" x="${n.w / 2}" y="${n.h / 2 + 3.5}" text-anchor="middle">∥</text>` : ''}
          <text class="fork-label${par ? ' par' : ''}" x="${n.w / 2}" y="${n.h + 14}" text-anchor="middle">${par ? '∥ ' : ''}${n.kind}${n.kind === 'fork' ? ' ▸▸▸' : ' ▸▸▮'}</text>` +
          (par ? '<title>parallel fork — branches run concurrently; VRAM need = Σ branch peaks</title>' : '');
      } else {
        const title = clip(n.props?.name || n.id, 21);
        // the sub line: agent = model (wrapped to 2 lines at / : - _ boundaries),
        // script = first run line. Middle-truncate when even line 2 overflows.
        const wrapSub = (s, max = 27) => {
          if (s.length <= max) return [s];
          const cut = Math.max(s.slice(0, max + 1).lastIndexOf('/'), s.slice(0, max + 1).lastIndexOf(':'),
            s.slice(0, max + 1).lastIndexOf('-'), s.slice(0, max + 1).lastIndexOf('_'));
          const l1 = cut > 6 ? s.slice(0, cut + 1) : s.slice(0, max);
          let l2 = s.slice(l1.length);
          if (l2.length > max) l2 = l2.slice(0, 14) + '(…)' + l2.slice(-11);
          return [l1, l2];
        };
        let subHtml;
        if (n.kind === 'agent') {
          const L = wrapSub((n.props?.model || 'no model').replace('ollama/', ''));
          subHtml = L.length === 1 ? `<text class="sub" x="10" y="62">${esc(L[0])}</text>`
            : `<text class="sub" x="10" y="58">${esc(L[0])}<tspan x="10" dy="11">${esc(L[1])}</tspan></text>`;
        } else if (n.kind === 'notify') {
          subHtml = `<text class="sub" x="10" y="62">${esc(clip(n.props?.message || n.props?.channel || 'notify', 27))}</text>`;
        } else {
          subHtml = `<text class="sub" x="10" y="62">${esc(clip(firstLine(n.props?.run) || 'script', 27))}</text>`;
        }
        // header icon, right side: agent → robot head (3 "brain dots" pulse when
        // running); script → two gears (counter-spin when running). The animated
        // shapes sit in nested <g>s so CSS transform never fights the translate.
        const bot = `<g transform="translate(146,3)"><g class="bot">
          <path d="M9.5 8V3.6" class="bot-ant"/><circle cx="9.5" cy="2" r="1.4" class="bot-tip"/>
          <rect class="bot-ear" x="-2.4" y="10.4" width="2.4" height="3.4" rx="0.8"/>
          <rect class="bot-ear" x="19" y="10.4" width="2.4" height="3.4" rx="0.8"/>
          <rect x="0" y="8" width="19" height="11.6" rx="4.2" class="bot-head"/>
          <circle class="bd b1" cx="4.9" cy="13.9" r="1.75"/><circle class="bd b2" cx="9.5" cy="13.9" r="1.75"/><circle class="bd b3" cx="14.1" cy="13.9" r="1.75"/>
        </g></g>`;
        const gear = (t, cls, r) => `<g transform="${t}"><g class="gear ${cls}">
          <rect x="${-r - 1.5}" y="-1.2" width="${(r + 1.5) * 2}" height="2.4" rx="1.2"/>
          <rect x="${-r - 1.5}" y="-1.2" width="${(r + 1.5) * 2}" height="2.4" rx="1.2" transform="rotate(45)"/>
          <rect x="${-r - 1.5}" y="-1.2" width="${(r + 1.5) * 2}" height="2.4" rx="1.2" transform="rotate(90)"/>
          <rect x="${-r - 1.5}" y="-1.2" width="${(r + 1.5) * 2}" height="2.4" rx="1.2" transform="rotate(135)"/>
          <circle class="gb" r="${r}"/><circle class="gh" r="${r * 0.36}"/>
        </g></g>`;
        const bell = `<g transform="translate(148,4)"><g class="bell">
          <path d="M8 1.2a5 5 0 0 1 5 5v2.9l1.7 2.6H1.3L3 9.1V6.2a5 5 0 0 1 5-5z"/>
          <circle cx="8" cy="14.2" r="1.5"/>
        </g></g>`;
        const icon = n.kind === 'agent' ? bot
          : n.kind === 'notify' ? bell
          : gear('translate(149,13.4)', 'g1', 4.6) + gear('translate(159.7,14.9)', 'g2', 3.1);
        const hdr = n.kind === 'agent' ? '⟩ quant' : n.kind === 'notify' ? '◔ notify' : '≡ script';
        g.innerHTML = `
          <rect class="body" width="${n.w}" height="${n.h}" rx="10"/>
          <path class="hdrbar" d="M0 26V10A10 10 0 0 1 10 0H${n.w - 10}A10 10 0 0 1 ${n.w} 10V26Z"/>
          <text class="hdr" x="10" y="17">${hdr}</text>${icon}
          <text class="title" x="10" y="44">${esc(title)}</text>${subHtml}`;
      }
      // sockets — in/out sit on the node's flow-facing sides (_layoutPorts)
      if (n.kind !== 'start') {
        const c = document.createElementNS(NS, 'circle');
        c.setAttribute('class', 'socket in');
        c.setAttribute('cx', n.inSide === 'right' ? n.w : 0); c.setAttribute('cy', n.h / 2);
        c.dataset.node = n.id; c.dataset.which = 'in';
        g.appendChild(c);
      }
      if (n.kind !== 'end') {
        const c = document.createElementNS(NS, 'circle');
        c.setAttribute('class', 'socket out');
        c.setAttribute('cx', n.outSide === 'left' ? 0 : n.w); c.setAttribute('cy', n.h / 2);
        c.dataset.node = n.id; c.dataset.which = 'out';
        g.appendChild(c);
      }
      if (this.editable && !['start', 'end', 'fork', 'join'].includes(n.kind))
        g.insertAdjacentHTML('beforeend', `<g class="beside" transform="translate(${n.w / 2},${n.h})">
          <title>run something at the same time as ${esc(n.id)}</title>
          <rect class="pad" x="-60" y="-4" width="120" height="32"/><rect x="-39" y="6" width="78" height="18" rx="9"/>
          <text y="18.5" text-anchor="middle">+ alongside</text></g>`);
      const mark = this.marks[n.id];
      if (mark) g.insertAdjacentHTML('beforeend', `<g class="mark ${mark.level}" transform="translate(${n.w - 3},3)">
        <title>${esc(mark.text)}</title><circle r="8.5"/><text y="4" text-anchor="middle">!</text></g>`);
      this._nodeG.appendChild(g);
    }
    this._drawMinimap();
  }
  _curve(na, nb, t) {   // a point on the wire
    const [x0, y0, x1, y1, x2, y2, x3, y3] = this._edgePath(na, nb).match(/-?[\d.]+(?:e-?\d+)?/g).map(Number);
    const u = 1 - t, q = (a, b, c, d) => u * u * u * a + 3 * u * u * t * b + 3 * u * t * t * c + t * t * t * d;
    return { x: q(x0, x1, x2, x3), y: q(y0, y1, y2, y3) };
  }
  // the wire near a screen position, for dropping things onto it
  wireAt(cx, cy) {
    const p = this._evPos({ clientX: cx, clientY: cy });
    let best = null, near = 34;
    for (const e of this.edges) {
      const a = this.nodes.get(e.a), b = this.nodes.get(e.b);
      if (!a || !b || (!e.v && a.kind === 'fork' && a.props?.branches?.length)) continue;
      for (let t = .1; t < .95; t += .08) {
        const q = this._curve(a, b, t), d = Math.hypot(q.x - p.x, q.y - p.y);
        if (d < near) { near = d; best = e; }
      }
    }
    return best;
  }
  aim(el) {   // light up what a drop would hit
    if (this._aim === el) return;
    this._aim?.classList.remove('aim'); this._aim = el; el?.classList.add('aim');
  }
  aimWire(e) { this.aim(e && this._edgeG.querySelector(`.wire[data-a="${e.a}"][data-b="${e.b}"]`)); }
  _edgePath(na, nb) {
    const p0 = this.socketPos(na, 'out'), p1 = this.socketPos(nb, 'in');
    const d = Math.max(48, Math.abs(p1.x - p0.x) * 0.45);
    const o = na.outSide === 'left' ? -1 : 1;    // control exits toward out-side
    const i = nb.inSide === 'right' ? 1 : -1;    // control approaches in-side
    return `M ${p0.x} ${p0.y} C ${p0.x + o * d} ${p0.y}, ${p1.x + i * d} ${p1.y}, ${p1.x} ${p1.y}`;
  }
  _drawMinimap() {
    const mm = document.getElementById('minimap');
    if (!mm) return;
    if (!this.nodes.size) { mm.innerHTML = ''; return; }
    const ns = [...this.nodes.values()];
    let x0 = Math.min(...ns.map(n => n.x)) - 40, y0 = Math.min(...ns.map(n => n.y)) - 40;
    let x1 = Math.max(...ns.map(n => n.x + n.w)) + 40, y1 = Math.max(...ns.map(n => n.y + n.h)) + 40;
    // uniform scale: fit 150 wide, 60–240 tall — pad the world window's
    // short axis rather than leaving dead space inside the minimap
    const W = 150;
    let sc = W / (x1 - x0), H = (y1 - y0) * sc;
    if (H < 60) { y0 -= (60 / sc - (y1 - y0)) / 2; H = 60; }
    else if (H > 240) { H = 240; sc = H / (y1 - y0); x0 -= (W / sc - (x1 - x0)) / 2; }
    mm.setAttribute('width', W); mm.setAttribute('height', H);
    this._mm = { x0, y0, sc };
    const cr = this.svg.getBoundingClientRect();
    const vp = `<rect class="mm-vp" x="${(-this.view.tx / this.view.s - x0) * sc}" y="${(-this.view.ty / this.view.s - y0) * sc}" width="${cr.width / this.view.s * sc}" height="${cr.height / this.view.s * sc}"/>`;
    mm.innerHTML = [...this.nodes.values()].map(n =>
      `<rect x="${(n.x - x0) * sc}" y="${(n.y - y0) * sc}" width="${Math.max(4, n.w * sc)}" height="${Math.max(3, n.h * sc)}" rx="2" fill="var(--dim)" opacity=".8"/>`).join('') + vp;
  }

  // ---------------- interactions ----------------
  _bind() {
    const svg = this.svg;
    svg.addEventListener('pointerdown', e => this._down(e));
    svg.addEventListener('pointermove', e => this._move(e));
    svg.addEventListener('pointerup', e => this._up(e));
    svg.addEventListener('pointercancel', e => this._up(e));
    svg.addEventListener('wheel', e => this._wheel(e), { passive: false });
    svg.addEventListener('contextmenu', e => e.preventDefault());

    const mm = document.getElementById('minimap');
    if (mm) {
      const jump = ev => {
        if (!this._mm) return;
        const r = mm.getBoundingClientRect(), cr = svg.getBoundingClientRect();
        const wx = this._mm.x0 + (ev.clientX - r.left) / this._mm.sc;
        const wy = this._mm.y0 + (ev.clientY - r.top) / this._mm.sc;
        this._fitted = false;
        this.view.tx = cr.width / 2 - wx * this.view.s;
        this.view.ty = cr.height / 2 - wy * this.view.s;
        this.onUserView();
        this.renderView();
      };
      mm.addEventListener('pointerdown', ev => {
        ev.preventDefault();
        try { mm.setPointerCapture(ev.pointerId); } catch { }
        jump(ev);
        const mv = e => { if (e.buttons) jump(e); };
        mm.addEventListener('pointermove', mv);
        mm.addEventListener('pointerup', () => mm.removeEventListener('pointermove', mv), { once: true });
      });
    }
  }
  _down(ev) {
    try { this.svg.setPointerCapture(ev.pointerId); } catch { /* non-real/pen pointer — proceed without capture */ }
    this._pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    const t = ev.target;
    const sock = t.closest?.('.socket');
    const nodeEl = t.closest?.('.node');
    const edgeHit = t.closest?.('.edge-hit');

    if (this._pointers.size === 2) {   // second finger → pinch
      const [p1, p2] = [...this._pointers.values()];
      this._pinch = { d: Math.hypot(p1.x - p2.x, p1.y - p2.y), s: this.view.s };
      this._mode = 'pinch';
      return;
    }
    if (this.editable && ev.button === 0) {
      const plus = t.closest?.('.plus'), side = t.closest?.('.beside');
      if (plus || side) {
        this._mode = 'press';
        this._press = plus ? { between: [plus.parentNode.dataset.a, plus.parentNode.dataset.b] }
          : { beside: nodeEl.dataset.id };
        return;
      }
      if (sock?.dataset.which === 'out') {
        this._mode = 'connect';
        this._from = sock.dataset.node;
        this._at0 = { x: ev.clientX, y: ev.clientY };
        return;
      }
    }
    if (nodeEl) {
      const id = nodeEl.dataset.id;
      if (this.editable) {
        this._mode = 'drag';
        const n = this.nodes.get(id);
        const p = this._evPos(ev);
        this._drag = { id, dx: p.x - n.x, dy: p.y - n.y,
          loose: !['start', 'end', 'fork', 'join'].includes(n.kind) && this.loose(id) };
        this.svg.style.cursor = 'grabbing';
      }
      this.sel = { type: 'node', id };
      this.onSelect(this.sel);
      this.render();
      return;
    }
    if (edgeHit && !edgeHit.classList.contains('v')) {
      this.sel = { type: 'edge', a: edgeHit.dataset.a, b: edgeHit.dataset.b };
      this.onSelect(this.sel);
      this.render();
      return;
    }
    ev.preventDefault();  // stop text selection during pan
    this._mode = 'pan';
    this._pan = { x: ev.clientX, y: ev.clientY, tx: this.view.tx, ty: this.view.ty };
    this.svg.style.cursor = 'grabbing';
    if (this.sel) { this.sel = null; this.onSelect(null); this.render(); }
  }
  _move(ev) {
    if (!this._pointers.has(ev.pointerId)) return;
    this._pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });

    if (this._mode === 'pinch' && this._pinch) {
      const [p1, p2] = [...this._pointers.values()];
      const d = Math.hypot(p1.x - p2.x, p1.y - p2.y);
      const ns = Math.max(0.25, Math.min(2.5, this._pinch.s * d / (this._pinch.d || 1)));
      const mid = { x: (p1.x + p2.x) / 2, y: (p1.y + p2.y) / 2 };
      const r = this.svg.getBoundingClientRect();
      const wx = (mid.x - r.left - this.view.tx) / this.view.s;
      const wy = (mid.y - r.top - this.view.ty) / this.view.s;
      this._fitted = false;
      this.view.s = ns;
      this.view.tx = mid.x - r.left - wx * ns;
      this.view.ty = mid.y - r.top - wy * ns;
      this.onUserView();
      this.renderView();
      return;
    }
    if (this._mode === 'pan') {
      this._fitted = false;
      this.view.tx = this._pan.tx + ev.clientX - this._pan.x;
      this.view.ty = this._pan.ty + ev.clientY - this._pan.y;
      this.onUserView();
      this.renderView();
    } else if (this._mode === 'drag' && this._drag) {
      const p = this._evPos(ev);
      const nx = p.x - this._drag.dx, ny = p.y - this._drag.dy;
      const n = this.nodes.get(this._drag.id);
      if (Math.abs(nx - n.x) + Math.abs(ny - n.y) > 2) this._drag.moved = true;
      if (this._drag.moved) {
        this.moveNode(this._drag.id, nx, ny);
        if (this._drag.loose) {
          this._drag.onto = this.wireAt(ev.clientX, ev.clientY);
          requestAnimationFrame(() => this._drag && this.aimWire(this._drag.onto));   // after the repaint
        }
      }
    } else if (this._mode === 'connect') {
      const n = this.nodes.get(this._from);
      const p0 = this.socketPos(n, 'out'), p1 = this._evPos(ev);
      const o = n.outSide === 'left' ? -1 : 1;
      const dx = Math.max(48, Math.abs(p1.x - p0.x) * 0.45);
      this._tempG.innerHTML = `<path class="temp-edge" d="M ${p0.x} ${p0.y} C ${p0.x + o * dx} ${p0.y}, ${p1.x - o * dx} ${p1.y}, ${p1.x} ${p1.y}"/>`;
      const over = this._nodeUnder(ev);
      this.aim(over && over.dataset.id !== this._from ? over : null);
    }
  }
  // the whole step is a target, not just its 12px socket
  _nodeUnder(ev) {
    const el = document.elementFromPoint(ev.clientX, ev.clientY);
    return this.svg.contains(el) ? el.closest('.node') : null;
  }
  _up(ev) {
    this._pointers.delete(ev.pointerId);
    const mode = this._mode, from = this._from, drag = this._drag, press = this._press;
    const over = this._nodeUnder(ev)?.dataset.id;
    this._mode = null; this._drag = null; this._from = null; this._press = null;
    this._tempG.innerHTML = '';
    this.aim(null);
    if (ev.type === 'pointerup') {
      if (mode === 'press') this.onPick(press);
      if (mode === 'connect') {
        const far = Math.hypot(ev.clientX - this._at0.x, ev.clientY - this._at0.y) > 10;
        if (over && over !== from) this.onConnect(from, over);
        else if (!far) this.onPick({ after: from });             // tapped the socket
        else if (!over && this.svg.contains(document.elementFromPoint(ev.clientX, ev.clientY)))
          this.onPick({ from }, this._evPos(ev));                // pulled a wire into the open
      }
    }
    if (mode === 'drag' && drag?.moved) {
      if (drag.onto) this.onSplice(drag.id, drag.onto.a, drag.onto.b); else this.onChange();
    }
    this.svg.style.cursor = '';
    if (this._pointers.size < 2) this._pinch = null;
  }
  _wheel(ev) {
    ev.preventDefault();
    const r = this.svg.getBoundingClientRect();
    const wx = (ev.clientX - r.left - this.view.tx) / this.view.s;
    const wy = (ev.clientY - r.top - this.view.ty) / this.view.s;
    // proportional: a trackpad's tiny deltas zoom gently, a wheel notch by ~10%
    const dy = Math.max(-60, Math.min(60, ev.deltaMode === 1 ? ev.deltaY * 20 : ev.deltaY * (ev.ctrlKey ? 6 : 1)));
    const ns = Math.max(0.2, Math.min(2.5, this.view.s * Math.exp(-dy * 0.0018)));
    this._fitted = false;
    this.view.s = ns;
    this.view.tx = ev.clientX - r.left - wx * ns;
    this.view.ty = ev.clientY - r.top - wy * ns;
    this.onUserView();
    this.renderView();
  }
}

const chipW = label => Math.min(120, label.length * 6.6 + 16);
const clip = (s, n) => s.length > n ? s.slice(0, n - 1) + '…' : s;
// what a script does, not its preamble
const firstLine = s => (s || '').split('\n').map(l => l.trim())
  .find(l => l && !l.startsWith('#') && !/^set [-+]/.test(l) && l !== '{');

function esc(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Flow spec — YAML schema, loading, validation.

A flow is a UML activity diagram in YAML: action nodes (agent / script),
fork/join bars for parallel regions, start/end terminals, edges.

The parser accepts the full v1 schema (including fork/join) so specs stay
forward-valid; executors decide which shapes they support.

See PLAN.md for the design.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

TEMPLATES = Path(__file__).parent / "templates"

KINDS = {"script", "agent", "fork", "join", "notify"}
VIRTUAL = {"start", "end"}  # terminal node ids allowed in edges only
ON_FAIL = {"stop", "continue"}
SANDBOX_KEYS = {"net", "write", "read", "tools", "env", "open", "show"}
NODE_KEYS = {
    "id", "kind", "run", "workdir", "agent", "model", "prompt",
    "produces", "timeout_min", "on_fail", "sandbox", "branches", "parallel", "note",
    "description",
    "message", "channel", "url",   # notify node
    "x", "y",  # canvas positions — persisted in the spec, ignored by the engine
}
FLOW_KEYS = {"id", "name", "description", "vram_gb", "schedule", "on_fail",
             "on_vram", "nodes", "edges", "start", "end", "layout",
             "triggers", "notify"}

TRIGGER_KINDS = {"cron", "file", "flow", "webhook", "manual"}
# marker key → kind, for the short form `- cron: "…"` / `- file: ~/x` / `- flow: fid`
_TRIGGER_MARKERS = {"cron": "cron", "expr": "cron",
                    "file": "file", "glob": "file", "paths": "file",
                    "flow": "flow",
                    "webhook": "webhook", "name": "webhook"}
_FLOW_STATUSES = {"completed", "failed", "aborted", "*"}
NODE_NOTIFY_CHANNELS = {"desktop", "webhook", "command"}  # smtp = flow-level only
NOTIFY_ON = {"completed", "failed", "aborted"}
NOTIFY_CHANNEL_TYPES = {"desktop", "webhook", "smtp", "command"}

_ID_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CRON_RE = re.compile(r"^(\S+ +){4}\S+$")
_URL_RE = re.compile(r"^https?://\S+$")

MAX_TRIGGERS = 32
MAX_NOTIFY_CHANNELS = 16

# structural sanity caps — a spec is a diagram, not a dataset
MAX_NODES = 500
MAX_EDGES = 2000
MAX_PRODUCES = 200
MAX_BRANCH_CHAINS = 64

# Validator lint — dangerous-looking commands in `run:` strings.
# These are warnings (silence per-node with `allow: ["..."]` — deferred) —
# the real boundary is the sandbox, not the lint.
_LINT: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\brm\s+(-[a-zA-Z]*f|--force)"), "rm -rf-like delete"),
    (re.compile(r"\bsudo\b"), "sudo"),
    (re.compile(r"\b(curl|wget)\b[^|]*\|\s*(ba)?sh\b"), "pipe-to-shell install"),
    (re.compile(r"\bmkfs\b|\bdd\s+.*of=/dev/"), "disk-level write"),
    (re.compile(r"\bchmod\s+777\b"), "chmod 777"),
    (re.compile(r">\s*/dev/sd[a-z]"), "raw disk redirect"),
]


def wires(branches: dict[str, list[list[str]]],
          edges: list) -> list[tuple[str, str]]:
    """Every connection: the edges, plus those a fork's `branches:` imply."""
    out = [(a, b) for a, b in edges]
    for fork, chains in branches.items():
        after = [b for a, b in edges if a == fork]
        for chain in chains or []:
            if chain:
                out += zip([fork, *chain], chain)
                out += [(chain[-1], b) for b in after]
    return out


def before(kinds: dict[str, str], branches: dict[str, list[list[str]]],
           edges: list, nid: str) -> list[str]:
    """Steps (not bars) that are finished when `nid` starts, nearest first."""
    prev: dict[str, list[str]] = {}
    for a, b in wires(branches, edges):
        prev.setdefault(b, []).append(a)
    out: list[str] = []
    todo = list(prev.get(nid, []))
    while todo:
        x = todo.pop(0)
        if x not in out and x != nid:
            out.append(x)
            todo += prev.get(x, [])
    return [x for x in out if kinds.get(x, "fork") not in ("fork", "join")]


@dataclass
class Node:
    id: str
    kind: str
    run: str = ""
    workdir: str = ""
    agent: str = ""
    model: str = ""
    prompt: str = ""
    produces: list[str] = field(default_factory=list)
    timeout_min: float = 0.0  # 0 = no timeout (opt-in kill cap)
    on_fail: str = "stop"
    sandbox: dict[str, Any] = field(default_factory=dict)
    branches: list[list[str]] = field(default_factory=list)
    parallel: bool = False  # fork-only: run declared branches: chains concurrently
    note: str = ""
    description: str = ""
    message: str = ""          # notify node: message template
    channel: str = ""          # notify node: desktop | webhook | command
    url: str = ""              # notify node: webhook target
    x: float | None = None
    y: float | None = None


@dataclass
class Flow:
    id: str
    name: str
    path: Path
    nodes: dict[str, Node]
    edges: list[tuple[str, str]]
    vram_gb: float | None = None
    schedule: str = ""
    description: str = ""
    on_fail: str = "stop"
    on_vram: str = "fail"  # fail | warn — what to do when a fork exceeds budget
    layout: dict[str, Any] = field(default_factory=dict)  # terminal positions: {start:{x,y}, end:{x,y}}
    triggers: list[dict[str, Any]] = field(default_factory=list)  # normalized trigger dicts
    notify: dict[str, Any] = field(default_factory=dict)          # {on: [...], channels: [...]}

    def predecessors(self) -> dict[str, list[str]]:
        preds: dict[str, list[str]] = {n: [] for n in self.nodes}
        for a, b in self.edges:
            if a in VIRTUAL or b in VIRTUAL:
                continue
            if b in preds:
                preds[b].append(a)
        return preds

    def successors(self) -> dict[str, list[str]]:
        succ: dict[str, list[str]] = {n: [] for n in self.nodes}
        for a, b in self.edges:
            if a in VIRTUAL or b in VIRTUAL:
                continue
            if a in succ:
                succ[a].append(b)
        return succ

    def levels(self) -> list[list[str]]:
        """Topological levels (Kahn). Raises ValueError on cycles."""
        succ = self.successors()
        indeg = {n: 0 for n in self.nodes}
        for a, b in self.edges:
            if a in indeg and b in indeg:
                indeg[b] += 1
        ready = sorted(n for n, d in indeg.items() if d == 0)
        out: list[list[str]] = []
        done = 0
        while ready:
            out.append(ready)
            nxt: list[str] = []
            for n in ready:
                done += 1
                for m in succ[n]:
                    indeg[m] -= 1
                    if indeg[m] == 0:
                        nxt.append(m)
            ready = sorted(nxt)
        if done != len(self.nodes):
            raise ValueError("cycle detected — flow graph must be a DAG")
        return out

    def wires(self) -> list[tuple[str, str]]:
        return wires({n.id: n.branches for n in self.nodes.values()}, self.edges)

    def before(self, nid: str) -> list[str]:
        """Steps whose files `nid` can count on, nearest first."""
        return before({n.id: n.kind for n in self.nodes.values()},
                      {n.id: n.branches for n in self.nodes.values()}, self.edges, nid)

    def only(self, nid: str) -> "Flow":
        """This flow with a single step in it — for trying that step alone."""
        return replace(self, nodes={nid: self.nodes[nid]},
                       edges=[("start", nid), (nid, "end")], triggers=[], notify={})

    def branch_nodes(self) -> set[str]:
        """Node ids that live inside some fork's branches."""
        out: set[str] = set()
        for n in self.nodes.values():
            for br in n.branches:
                out.update(br)
        return out

    def resolve_branches(self, fork: Node) -> list[list[str]]:
        """A fork's branch chains.

        Declared `branches:` win; otherwise derived from the graph: each
        outgoing edge of the fork starts a branch, which chains until a node
        with >1 predecessor (the join) or a dead end.
        """
        if fork.branches:
            return fork.branches
        succ = self.successors()
        preds = self.predecessors()
        chains: list[list[str]] = []
        for head in succ.get(fork.id, []):
            chain = [head]
            seen = {head}
            cur = head
            while True:
                nxt = [s for s in succ.get(cur, []) if len(preds.get(s, [])) <= 1 and s not in seen]
                if not nxt:
                    break
                cur = nxt[0]
                seen.add(cur)
                chain.append(cur)
            chains.append(chain)
        return chains


@dataclass
class SpecResult:
    flow: Flow | None
    errors: list[str]
    warnings: list[str]

    @property
    def ok(self) -> bool:
        return self.flow is not None and not self.errors


def _err(errors: list[str], where: str, msg: str) -> None:
    errors.append(f"{where}: {msg}")


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _no_dup_keys(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False):
    mapping = {}
    for k_node, v_node in node.value:
        key = loader.construct_object(k_node, deep=True)
        if key in mapping:
            raise yaml.YAMLError(f"duplicate key '{key}' (line {k_node.start_mark.line + 1})")
        mapping[key] = loader.construct_object(v_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_dup_keys)


def _norm_trigger(rt: Any, where: str, errors: list[str],
                  warnings: list[str]) -> dict[str, Any] | None:
    """Normalize one `triggers:` entry. Shorthand forms:
        - cron: "0 7 * * *"      - file: ~/x/*.jsonl      - flow: other-id
        - webhook: deploy        - manual: true
    Long form: `- kind: cron, expr: "…"` (+ any kind fields)."""
    if not isinstance(rt, dict):
        _err(errors, where, "trigger must be a mapping")
        return None
    kind = rt.get("kind")
    if kind is None:
        for k in rt:
            if k in _TRIGGER_MARKERS:
                kind = _TRIGGER_MARKERS[k]
                break
    if kind not in TRIGGER_KINDS:
        _err(errors, where, f"trigger kind must be one of {sorted(TRIGGER_KINDS)}")
        return None
    t: dict[str, Any] = {"kind": kind}
    if kind == "cron":
        expr = str(rt.get("expr") or rt.get("cron") or "")
        if not _CRON_RE.match(expr):
            _err(errors, where, f"cron trigger needs a 5-field expression, got '{expr}'")
        else:
            try:
                from croniter import croniter
                if not croniter.is_valid(expr):
                    _err(errors, where, f"cron expression '{expr}' is not valid")
            except ImportError:
                pass
        t["expr"] = expr
    elif kind == "file":
        globs = rt.get("paths") or rt.get("globs") or rt.get("glob") or rt.get("file")
        if isinstance(globs, str):
            globs = [globs]
        if not isinstance(globs, list) or not globs or not all(
                isinstance(x, str) for x in globs):
            _err(errors, where, "file trigger needs 'glob'/'paths' — e.g. glob: ~/out/*.jsonl")
            globs = []
        t["globs"] = globs
        deb = rt.get("debounce_s", 5)
        if not isinstance(deb, (int, float)) or deb < 0:
            _err(errors, where, "debounce_s must be a non-negative number")
            deb = 5
        t["debounce_s"] = float(deb)
    elif kind == "flow":
        fid = str(rt.get("flow") or "")
        if not _ID_RE.match(fid):
            _err(errors, where, "flow trigger needs 'flow: <flow-id>'")
        st = str(rt.get("status") or "completed")
        if st not in _FLOW_STATUSES:
            _err(errors, where, f"flow trigger status must be one of {sorted(_FLOW_STATUSES)}")
            st = "completed"
        t["flow"], t["status"] = fid, st
        t["pass_artifacts"] = bool(rt.get("pass_artifacts", True))
    elif kind == "webhook":
        name = str(rt.get("name") or rt.get("webhook") or "")
        if not _ID_RE.match(name):
            _err(errors, where, "webhook trigger needs 'name' (slug) — POST /api/hooks/<flow>/<name>")
        t["name"] = name
    elif kind == "manual":
        warnings.append(f"{where}: manual launching is always available — "
                        "a 'manual' trigger entry has no effect")
    en = rt.get("enabled", True)
    if not isinstance(en, bool):
        _err(errors, where, "trigger 'enabled' must be true or false")
        en = True
    cd = rt.get("cooldown_s", 0)
    if not isinstance(cd, (int, float)) or cd < 0:
        _err(errors, where, "cooldown_s must be a non-negative number")
        cd = 0
    t["enabled"], t["cooldown_s"] = en, float(cd)
    return t


def _norm_channel(rc: Any, where: str, errors: list[str],
                  allowed: set[str] = NOTIFY_CHANNEL_TYPES) -> dict[str, Any] | None:
    """Normalize one notify channel. Forms:
        - desktop                        # bare string
        - webhook: https://ntfy.sh/x     # one-key mapping
        - {type: smtp, host: …, to: …}   # long form"""
    if isinstance(rc, str):
        ctype, opts = rc, {}
    elif isinstance(rc, dict):
        ctype = rc.get("type") or rc.get("channel") or rc.get("kind")
        if ctype is None:
            opts = rc
            ctype = next((k for k in rc if k in NOTIFY_CHANNEL_TYPES), None)
            if ctype:
                inner = rc.get(ctype)
                if isinstance(inner, dict):
                    opts = inner
                elif isinstance(inner, str):
                    # `- webhook: https://…` / `- command: bash x` — the bare
                    # value is the channel's main field
                    opts = {"url" if ctype == "webhook" else "run": inner}
                else:
                    opts = {}
        else:
            opts = {k: v for k, v in rc.items() if k not in ("type", "channel", "kind")}
    else:
        _err(errors, where, "channel must be a name or a mapping")
        return None
    if ctype not in allowed:
        _err(errors, where, f"channel must be one of {sorted(allowed)}")
        return None
    ch: dict[str, Any] = {"type": ctype}
    if ctype == "webhook":
        url = str(opts.get("url") or "")
        if not _URL_RE.match(url):
            _err(errors, where, "webhook channel needs url: https://…")
        ch["url"] = url
    elif ctype == "command":
        run = str(opts.get("run") or opts.get("command") or "")
        if not run.strip():
            _err(errors, where, "command channel needs 'run:'")
        ch["run"] = run
    elif ctype == "smtp":
        ch["to"] = str(opts.get("to") or "")
        ch["host"] = str(opts.get("host") or "")
        if not ch["to"] or not ch["host"]:
            _err(errors, where, "smtp channel needs at least to: and host:")
        port = opts.get("port", 587)
        if not isinstance(port, int) or not (0 < port < 65536):
            _err(errors, where, "smtp port must be an int 1-65535")
            port = 587
        ch["port"] = port
        ch["starttls"] = bool(opts.get("starttls", True))
        ch["user"] = str(opts.get("user") or "")
        ch["from"] = str(opts.get("from") or ch["user"] or "qflow")
        ps = opts.get("password_secret")
        if ps is not None and not _ENV_NAME_RE.match(str(ps)):
            _err(errors, where, "smtp password_secret must be a secrets.toml name")
        elif ps:
            ch["password_secret"] = str(ps)
    elif ctype == "desktop":
        if opts.get("title"):
            ch["title"] = str(opts["title"])
    return ch


def _norm_notify(raw: Any, fid: str, errors: list[str],
                 warnings: list[str]) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        _err(errors, fid, "notify must be a mapping {on: [...], channels: [...]}")
        return {}
    out: dict[str, Any] = {}
    # YAML 1.1 parses the bare key `on:` as boolean True — accept both
    on = raw.get("on", raw.get(True, ["failed"]))
    if not isinstance(on, list) or not on:
        _err(errors, fid, "notify.on must be a non-empty list of run statuses")
        on = []
    bad = [s for s in on if s not in NOTIFY_ON]
    if bad:
        _err(errors, fid, f"notify.on entries must be in {sorted(NOTIFY_ON)}: {bad}")
    out["on"] = [s for s in on if s in NOTIFY_ON]
    if raw.get("message"):
        out["message"] = str(raw["message"])
    chans = raw.get("channels", [])
    if not isinstance(chans, list):
        _err(errors, fid, "notify.channels must be a list")
        chans = []
    if len(chans) > MAX_NOTIFY_CHANNELS:
        _err(errors, fid, f"too many notify channels (max {MAX_NOTIFY_CHANNELS})")
        chans = chans[:MAX_NOTIFY_CHANNELS]
    out["channels"] = [
        c for i, rc in enumerate(chans)
        if (c := _norm_channel(rc, f"{fid}.notify.channels[{i}]", errors)) is not None]
    if out["on"] and not out["channels"]:
        warnings.append(f"{fid}: notify.on set but no valid channels — nothing will be sent")
    return out


_cache: dict[Path, tuple[tuple[int, int], SpecResult]] = {}


def load(path: str | Path) -> SpecResult:
    """Parse + validate a flow YAML. Always returns a SpecResult.

    Unchanged files come from a cache — the trigger engine re-reads the whole
    store every tick and the UI on every visit. Treat results as read-only.
    """
    p = Path(path)
    try:
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size)
        hit = _cache.get(p)
        if hit and hit[0] == sig:
            return hit[1]
        text = p.read_text()
    except FileNotFoundError:
        _cache.pop(p, None)
        return SpecResult(None, [f"{p}: no such file"], [])
    except (OSError, UnicodeDecodeError) as e:
        return SpecResult(None, [f"{p}: unreadable — {e}"], [])
    r = loads(text, p)
    _cache[p] = (sig, r)
    return r


def loads(text: str, path: str | Path = "flow.yaml") -> SpecResult:
    """Parse + validate YAML text. `path` only labels messages."""
    p = Path(path)
    errors: list[str] = []
    warnings: list[str] = []
    try:
        raw = yaml.load(text, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as e:
        return SpecResult(None, [f"{p}: YAML error — {e}"], [])
    if not isinstance(raw, dict):
        return SpecResult(None, [f"{p}: top level must be a mapping"], [])

    for k in raw:
        if k not in FLOW_KEYS:
            warnings.append(f"{p}: unknown top-level key '{k}'")

    fid = raw.get("id")
    if not fid or not isinstance(fid, str) or not _ID_RE.match(fid):
        _err(errors, fid or "(flow)", "missing/invalid 'id' (slug: [a-zA-Z][a-zA-Z0-9_-]*)")
        fid = p.stem

    on_fail = raw.get("on_fail", "stop")
    if on_fail not in ON_FAIL:
        _err(errors, fid, f"on_fail must be one of {sorted(ON_FAIL)}")

    on_vram = raw.get("on_vram", "fail")
    if on_vram not in ("fail", "warn"):
        _err(errors, fid, "on_vram must be 'fail' or 'warn'")

    vram = raw.get("vram_gb")
    if vram is not None and (not isinstance(vram, (int, float)) or vram <= 0):
        _err(errors, fid, "vram_gb must be a positive number")
        vram = None

    sched = raw.get("schedule", "")
    if sched:
        if not _CRON_RE.match(str(sched)):
            _err(errors, fid, f"schedule '{sched}' doesn't look like 5-field cron")
        else:
            try:
                from croniter import croniter
                if not croniter.is_valid(str(sched)):
                    _err(errors, fid, f"schedule '{sched}' is not a valid cron expression")
            except ImportError:
                pass

    # ---------------- triggers ----------------
    # `schedule:` is the v1 spelling — normalized into a cron trigger so
    # `triggers:` is the single canonical list the engine reads.
    triggers: list[dict[str, Any]] = []
    raw_trigs = raw.get("triggers")
    if raw_trigs is not None:
        if not isinstance(raw_trigs, list):
            _err(errors, fid, "'triggers' must be a list")
        else:
            if len(raw_trigs) > MAX_TRIGGERS:
                _err(errors, fid, f"too many triggers (max {MAX_TRIGGERS})")
                raw_trigs = raw_trigs[:MAX_TRIGGERS]
            for i, rt in enumerate(raw_trigs):
                t = _norm_trigger(rt, f"{fid}.triggers[{i}]", errors, warnings)
                if t is not None and t["kind"] != "manual":
                    triggers.append(t)
    if sched and any(t["kind"] == "cron" for t in triggers):
        warnings.append(f"{fid}: both 'schedule' and a cron trigger set — "
                        "schedule is folded in as one more cron trigger")
    if sched:
        triggers.insert(0, {"kind": "cron", "expr": str(sched),
                            "enabled": True, "cooldown_s": 0.0, "_legacy": True})

    notify = _norm_notify(raw.get("notify"), fid, errors, warnings)

    # ---------------- nodes ----------------
    raw_nodes = raw.get("nodes")
    nodes: dict[str, Node] = {}
    if not isinstance(raw_nodes, list) or not raw_nodes:
        _err(errors, fid, "'nodes' must be a non-empty list")
        raw_nodes = []
    elif len(raw_nodes) > MAX_NODES:
        _err(errors, fid, f"too many nodes (max {MAX_NODES})")
        raw_nodes = raw_nodes[:MAX_NODES]
    for i, rn in enumerate(raw_nodes):
        where = f"{fid}.nodes[{i}]"
        if not isinstance(rn, dict):
            _err(errors, where, "node must be a mapping")
            continue
        for k in rn:
            if k not in NODE_KEYS:
                warnings.append(f"{where}: unknown key '{k}'")
        nid = rn.get("id")
        if not nid or not isinstance(nid, str) or not _ID_RE.match(nid):
            _err(errors, where, "missing/invalid node id")
            continue
        if nid in VIRTUAL:
            _err(errors, nid, f"'{nid}' is a reserved terminal id")
            continue
        if nid in nodes:
            _err(errors, nid, "duplicate node id")
            continue
        kind = rn.get("kind")
        if kind not in KINDS:
            _err(errors, nid, f"kind must be one of {sorted(KINDS)}")
            continue
        node = Node(id=nid, kind=kind)
        node.on_fail = rn.get("on_fail", on_fail)
        if node.on_fail not in ON_FAIL:
            _err(errors, nid, f"on_fail must be one of {sorted(ON_FAIL)}")
        tm = rn.get("timeout_min", 0)
        if not isinstance(tm, (int, float)) or tm < 0:
            _err(errors, nid, "timeout_min must be a non-negative number (0 = no timeout)")
        else:
            node.timeout_min = float(tm)
        wd = rn.get("workdir", "")
        node.workdir = str(Path(wd).expanduser()) if wd else ""
        node.note = str(rn.get("note", ""))
        node.description = str(rn.get("description") or "")
        for ax in ("x", "y"):
            if isinstance(rn.get(ax), (int, float)):
                setattr(node, ax, float(rn[ax]))

        prod = rn.get("produces", [])
        if prod and (not isinstance(prod, list) or not all(isinstance(x, str) for x in prod)):
            _err(errors, nid, "produces must be a list of paths")
        elif len(prod) > MAX_PRODUCES:
            _err(errors, nid, f"produces is too long (max {MAX_PRODUCES})")
        else:
            node.produces = prod or []

        sb = rn.get("sandbox", {})
        if sb is not None and not isinstance(sb, dict):
            _err(errors, nid, "sandbox must be a mapping")
            sb = {}
        sb = sb or {}
        for k in sb:
            if k not in SANDBOX_KEYS:
                warnings.append(f"{nid}.sandbox: unknown key '{k}'")
        if "net" in sb and sb["net"] not in ("none", "full"):
            _err(errors, nid, "sandbox.net must be 'none' or 'full'")
        env_names = sb.get("env") or []
        if not isinstance(env_names, list) or not all(
                isinstance(x, str) and _ENV_NAME_RE.match(x) for x in env_names):
            _err(errors, nid, "sandbox.env must be a list of env names [A-Za-z_][A-Za-z0-9_]*")
        elif env_names and (sb.get("net") == "full" or
                            (kind == "agent" and "net" not in sb)):
            warnings.append(
                f"{nid}: env secrets + net access — a secret in the sandbox can "
                "be sent anywhere; make sure this node needs both")
        for lk in ("read", "write", "tools", "show"):
            lv = sb.get(lk)
            if lv is not None and (not isinstance(lv, list) or not all(
                    isinstance(x, str) for x in lv)):
                _err(errors, nid, f"sandbox.{lk} must be a list of paths/names")
        node.sandbox = sb

        if kind == "script":
            node.run = str(rn.get("run", "") or "")
            if not node.run.strip():
                _err(errors, nid, "has no command yet ('run' is empty)")
            for rx, what in _LINT:
                if rx.search(node.run):
                    warnings.append(f"{nid}: looks like {what} — sandbox is your real boundary")
        elif kind == "agent":
            node.agent = str(rn.get("agent", "") or "")
            node.model = str(rn.get("model", "") or "")
            node.prompt = str(rn.get("prompt", "") or "")
            if not node.agent and not node.prompt:
                _err(errors, nid, "doesn't say what to do yet (needs a 'prompt' or an 'agent')")
            if not node.workdir:
                warnings.append(f"{nid}: no workdir — the agent starts in the empty run folder")
        elif kind == "notify":
            node.message = str(rn.get("message", "") or "")
            node.channel = str(rn.get("channel", "") or "")
            node.url = str(rn.get("url", "") or "")
            node.run = str(rn.get("run", "") or "")  # command channel payload
            if node.channel not in NODE_NOTIFY_CHANNELS:
                _err(errors, nid,
                     f"notify node channel must be one of {sorted(NODE_NOTIFY_CHANNELS)}")
            elif node.channel == "webhook" and not _URL_RE.match(node.url):
                _err(errors, nid, "webhook notify node needs url: https://…")
            elif node.channel == "command" and not node.run.strip():
                _err(errors, nid, "command notify node needs 'run:'")
        elif kind == "fork":
            par = rn.get("parallel", False)
            if not isinstance(par, bool):
                _err(errors, nid, "'parallel' must be true or false")
            else:
                node.parallel = par
            brs = rn.get("branches")
            if brs is not None and not isinstance(brs, list):
                _err(errors, nid, "'branches' must be a list of node-id chains")
                brs = []
            elif brs and len(brs) > MAX_BRANCH_CHAINS:
                _err(errors, nid, f"too many branch chains (max {MAX_BRANCH_CHAINS})")
                brs = brs[:MAX_BRANCH_CHAINS]
            brs = brs or []  # absent → derived from edges at run time
            seen_in_fork: set[str] = set()
            parsed: list[list[str]] = []
            for bi, br in enumerate(brs):
                if not isinstance(br, list) or not br:
                    if brs:
                        _err(errors, nid, f"branches[{bi}] must be a non-empty list of node ids")
                    continue
                chain = []
                for bid in br:
                    if not isinstance(bid, str):
                        _err(errors, nid, f"branches[{bi}]: node id must be a string")
                        continue
                    if bid in seen_in_fork:
                        _err(errors, nid, f"'{bid}' appears in two branches of one fork")
                    seen_in_fork.add(bid)
                    chain.append(bid)
                parsed.append(chain)
            node.branches = parsed
        if kind != "fork" and rn.get("parallel"):
            warnings.append(f"{nid}: 'parallel' is fork-only — ignored on {kind}")
        nodes[nid] = node

    # ---------------- edges ----------------
    edges: list[tuple[str, str]] = []
    raw_edges = raw.get("edges", [])
    if not isinstance(raw_edges, list):
        _err(errors, fid, "'edges' must be a list of [from, to] pairs")
        raw_edges = []
    elif len(raw_edges) > MAX_EDGES:
        _err(errors, fid, f"too many edges (max {MAX_EDGES})")
        raw_edges = raw_edges[:MAX_EDGES]
    branch_members = {
        n for nd in nodes.values() for br in nd.branches for n in br
    }
    for i, e in enumerate(raw_edges):
        if not (isinstance(e, (list, tuple)) and len(e) == 2):
            _err(errors, f"{fid}.edges[{i}]", "edge must be a [from, to] pair")
            continue
        a, b = e
        for x in (a, b):
            if x not in nodes and x not in VIRTUAL:
                _err(errors, f"{fid}.edges[{i}]", f"unknown node '{x}'")
        if a == b:
            _err(errors, f"{fid}.edges[{i}]", "self-loop")
        for x in (a, b):
            if x in branch_members:
                warnings.append(
                    f"{fid}.edges[{i}]: '{x}' is inside a fork's branches — "
                    "branch-internal wiring is implied by the chain, explicit edges are ignored"
                )
        edges.append((str(a), str(b)))

    # branch ids must be real nodes, and each chain must be linear (each node
    # has at most the chain's neighbours as in-branch relatives — enforced
    # naturally since chains run sequentially)
    for nd in nodes.values():
        if nd.kind != "fork":
            continue
        for br in nd.branches:
            for bid in br:
                if bid not in nodes:
                    _err(errors, nd.id, f"branch references unknown node '{bid}'")
                elif nodes[bid].kind in ("fork", "join"):
                    _err(errors, nd.id, f"branch node '{bid}' may not be a {nodes[bid].kind}")

    # a node may not live in two different forks' declared branches
    owner: dict[str, str] = {}
    for nd in nodes.values():
        if nd.kind != "fork":
            continue
        for br in nd.branches:
            for bid in br:
                if bid in owner and owner[bid] != nd.id:
                    _err(errors, bid,
                         f"node is in branches of both '{owner[bid]}' and '{nd.id}'")
                owner[bid] = nd.id

    # fork/join pairing: every fork should reach a join (warn only — a fork
    # may legitimately fan out to independent tails in later engine versions)
    if any(n.kind == "fork" for n in nodes.values()) and not any(
        n.kind == "join" for n in nodes.values()
    ):
        warnings.append(f"{fid}: fork without join — branches will never reconverge")

    flow = Flow(
        id=fid,
        name=str(raw.get("name") or fid),
        path=p,
        nodes=nodes,
        edges=edges,
        vram_gb=vram,
        schedule=str(sched or ""),
        description=str(raw.get("description") or ""),
        on_fail=on_fail,
        on_vram=on_vram,
        layout=raw.get("layout") if isinstance(raw.get("layout"), dict) else {},
        triggers=triggers,
        notify=notify,
    )

    # cycle / DAG check
    if nodes and not errors:
        try:
            flow.levels()
        except ValueError as e:
            _err(errors, fid, str(e))

    # fork sanity: needs at least one resolvable branch
    if flow:
        for nd in flow.nodes.values():
            if nd.kind == "fork" and not flow.resolve_branches(nd):
                _err(errors, nd.id, "fork has no branches (declare 'branches:' or wire edges out of it)")
            elif nd.kind == "fork" and nd.parallel and not nd.branches:
                warnings.append(
                    f"{nd.id}: 'parallel: true' on an edge fan-out fork has no "
                    "effect — declare 'branches:' to run chains concurrently")

    return SpecResult(flow if not errors else None, errors, warnings)


def flow_files(flows_dir: Path) -> list[Path]:
    """Every spec in the store — dotfiles (editor swap, temp files) excluded."""
    if not flows_dir.is_dir():
        return []
    return sorted(f for f in flows_dir.glob("*.y*ml")
                  if not f.name.startswith(".") and f.is_file())


def find_flow(ref: str, flows_dir: Path, *, paths: bool = True) -> Path | None:
    """Resolve a flow reference: explicit path, or id/name inside flows_dir.

    `paths=False` (HTTP) looks in the store only — otherwise an id that happens
    to match something in the daemon's cwd would resolve to that instead.
    """
    if paths:
        p = Path(ref).expanduser()
        if p.is_file():
            return p
    for cand in (flows_dir / f"{ref}.yaml", flows_dir / f"{ref}.yml"):
        if cand.is_file():
            return cand
    for f in flow_files(flows_dir):
        r = load(f)
        if r.flow and (r.flow.id == ref or r.flow.name == ref):
            return f
    return None

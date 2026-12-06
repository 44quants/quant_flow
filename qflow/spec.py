"""Flow spec — YAML schema, loading, validation.

A flow is a UML activity diagram in YAML: action nodes (agent / script),
fork/join bars for parallel regions, start/end terminals, edges.

The parser accepts the full v1 schema (including fork/join) so specs stay
forward-valid; executors decide which shapes they support.

See PLAN.md for the design.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

KINDS = {"script", "agent", "fork", "join"}
VIRTUAL = {"start", "end"}  # terminal node ids allowed in edges only
ON_FAIL = {"stop", "continue"}
SANDBOX_KEYS = {"net", "write", "read", "tools", "env", "open"}
NODE_KEYS = {
    "id", "kind", "run", "workdir", "agent", "model", "prompt",
    "produces", "timeout_min", "on_fail", "sandbox", "branches", "parallel", "note",
    "x", "y",  # canvas positions — persisted in the spec, ignored by the engine
}
FLOW_KEYS = {"id", "name", "description", "vram_gb", "schedule", "on_fail",
             "on_vram", "nodes", "edges", "start", "end", "layout"}

_ID_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CRON_RE = re.compile(r"^(\S+ +){4}\S+$")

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
    parallel: bool = False  # fork-only: reserved — execution is always sequential for now
    note: str = ""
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


def load(path: str | Path) -> SpecResult:
    """Parse + validate a flow YAML. Always returns a SpecResult."""
    p = Path(path)
    errors: list[str] = []
    warnings: list[str] = []
    if not p.exists():
        return SpecResult(None, [f"{p}: no such file"], [])
    try:
        raw = yaml.load(p.read_text(), Loader=_UniqueKeyLoader)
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
        node.sandbox = sb

        if kind == "script":
            node.run = str(rn.get("run", "") or "")
            if not node.run.strip():
                _err(errors, nid, "script node requires 'run'")
            for rx, what in _LINT:
                if rx.search(node.run):
                    warnings.append(f"{nid}: '{node.run[:60]}' looks like {what} — sandbox is your real boundary")
        elif kind == "agent":
            node.agent = str(rn.get("agent", "") or "")
            node.model = str(rn.get("model", "") or "")
            node.prompt = str(rn.get("prompt", "") or "")
            if not node.agent and not node.prompt:
                _err(errors, nid, "agent node requires 'agent' and/or 'prompt'")
            if not node.workdir:
                warnings.append(f"{nid}: no workdir — agent runs in CWD")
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

    return SpecResult(flow if not errors else None, errors, warnings)


def find_flow(ref: str, flows_dir: Path) -> Path | None:
    """Resolve a flow reference: explicit path, or id/name inside flows_dir."""
    p = Path(ref).expanduser()
    if p.exists():
        return p
    for cand in (flows_dir / f"{ref}.yaml", flows_dir / f"{ref}.yml"):
        if cand.exists():
            return cand
    if flows_dir.is_dir():
        for f in sorted(flows_dir.glob("*.y*ml")):
            r = load(f)
            if r.flow and (r.flow.id == ref or r.flow.name == ref):
                return f
    return None

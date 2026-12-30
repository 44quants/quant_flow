# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Editing a flow, one gesture at a time.

The canvas (POST /api/flows/edit) and the CLI (`qflow add`, `move`, `drop`…)
both go through `apply(doc, op)`, so a "+" on a wire and a shell command mean
the same thing. `doc` is a flow as plain data, the way YAML spells it; it is
never changed in place.

Steps keep each other wired: adding one splices it into the line, removing one
closes the gap. Whether steps are held together by edges or live in a fork's
`branches:` is a storage detail that no caller has to know about.
"""
from __future__ import annotations

import copy
import re
import secrets
from pathlib import Path
from typing import Any

import yaml

from .spec import (KINDS, NODE_KEYS, SANDBOX_KEYS, _ID_RE, _UniqueKeyLoader,
                   before, wires)

STEPS_FILE = Path(__file__).parent / "steps.yaml"
BARS = {"fork", "join"}
LISTS = {"produces", "sandbox.write", "sandbox.read", "sandbox.env",
         "sandbox.tools", "sandbox.show"}
BOOLS = {"parallel", "sandbox.open"}
NUMBERS = {"timeout_min", "x", "y", "vram_gb"}


class EditError(ValueError):
    """The edit makes no sense — the message is written for the person."""


def step_library() -> list[dict[str, Any]]:
    """Ready-made steps: [{id, name, hint, node…}] — see steps.yaml."""
    return yaml.safe_load(STEPS_FILE.read_text())


def slug(text: str) -> str:
    """'Fetch the page!' → 'fetch-the-page' — people name things, ids follow."""
    s = re.sub(r"[^a-zA-Z0-9_]+", "-", text.strip()).strip("-")
    if s and not s[0].isalpha():
        s = f"step-{s}"
    return s


# ---------------------------------------------------------------- the document

class Doc:
    """A flow under edit, plus the questions every operation asks."""

    def __init__(self, doc: dict):
        self.d = copy.deepcopy(doc)
        self.d["nodes"] = [n for n in self.d.get("nodes") or [] if isinstance(n, dict)]
        self.edges: list[list[str]] = [list(e) for e in self.d.get("edges") or []]
        self.d["edges"] = self.edges
        self.name_ends()

    # -- lookup

    def ids(self) -> list[str]:
        return [n["id"] for n in self.d["nodes"]]

    def node(self, nid: str) -> dict:
        for n in self.d["nodes"]:
            if n["id"] == nid:
                return n
        raise EditError(f"there is no step called '{nid}'"
                        + (f" — this flow has: {', '.join(self.ids())}" if self.ids() else ""))

    def known(self, nid: str) -> str:
        if nid not in ("start", "end"):
            self.node(nid)
        return nid

    def kind(self, nid: str) -> str:
        return nid if nid in ("start", "end") else self.node(nid)["kind"]

    def chain_of(self, nid: str) -> tuple[dict, list[str]] | None:
        """(fork, chain) when the step lives inside a parallel branch."""
        for f in self.d["nodes"]:
            for chain in f.get("branches") or []:
                if nid in chain:
                    return f, chain
        return None

    def preds(self, nid: str) -> list[str]:
        return [a for a, b in self.edges if b == nid]

    def succs(self, nid: str) -> list[str]:
        return [b for a, b in self.edges if a == nid]

    def loose(self, nid: str) -> bool:
        """Not wired to anything."""
        return not (self.preds(nid) or self.succs(nid) or self.chain_of(nid)
                    or self.node(nid).get("branches"))

    def wires(self) -> list[tuple[str, str]]:
        """Every connection there is, the ones implied by `branches:` included."""
        return wires({n["id"]: n.get("branches") or [] for n in self.d["nodes"]}, self.edges)

    def before(self, nid: str) -> list[str]:
        """Steps that are finished by the time `nid` starts, nearest first."""
        return before({n["id"]: n.get("kind", "") for n in self.d["nodes"]},
                      {n["id"]: n.get("branches") or [] for n in self.d["nodes"]},
                      self.edges, nid)

    def reaches(self, a: str, b: str) -> bool:
        nxt: dict[str, list[str]] = {}
        for x, y in self.wires():
            nxt.setdefault(x, []).append(y)
        todo, seen = [a], set()
        while todo:
            x = todo.pop()
            if x == b:
                return True
            if x not in seen:
                seen.add(x)
                todo += nxt.get(x, [])
        return False

    def unique(self, base: str) -> str:
        base = base if _ID_RE.match(base) else "step"
        taken = {*self.ids(), "start", "end"}
        nid, n = base, 2
        while nid in taken:
            nid, n = f"{base}-{n}", n + 1
        return nid

    # -- primitives

    def link(self, a: str, b: str) -> None:
        if a != b and [a, b] not in self.edges and (a, b) != ("start", "end"):
            self.edges.append([a, b])

    def unlink(self, nid: str) -> None:
        self.edges[:] = [e for e in self.edges if nid not in e]

    def name_ends(self) -> None:
        """Hand-written specs may leave `start`/`end` out. Spell them out, so
        that "the last step" and "the first step" have an answer."""
        if any(x in ("start", "end") for e in self.edges for x in e):
            return
        for nid in self.ids():
            if self.chain_of(nid):
                continue
            if not self.preds(nid):
                self.link("start", nid)
            if not self.succs(nid):
                self.link(nid, "end")


# ---------------------------------------------------------------- placing a step

def _insert(d: Doc, first: str, last: str, at: dict) -> None:
    """Splice a step (first == last) or a fork…join block into the line."""
    block = first != last or d.kind(first) in BARS

    def into_chain(fork: dict, chain: list[str], i: int) -> None:
        if block:
            raise EditError("parallel branches can't be nested — add this before the "
                            f"fork '{fork['id']}' or after its join")
        chain.insert(i, first)

    if "between" in at:
        a, b = at["between"]
        d.known(a), d.known(b)
        if [a, b] in d.edges:
            i = d.edges.index([a, b])
            d.edges[i:i + 1] = [[a, first], [last, b]]
            return
        if (a, b) not in d.wires():
            raise EditError(f"'{a}' and '{b}' aren't connected")
        ca, cb = d.chain_of(a), d.chain_of(b)
        if ca:
            into_chain(ca[0], ca[1], ca[1].index(a) + 1)
        elif cb:
            into_chain(cb[0], cb[1], 0)
        return

    if "beside" in at:
        x = d.known(at["beside"])
        if block or d.kind(x) in BARS | {"start", "end"}:
            raise EditError("only two plain steps can run side by side")
        if hit := d.chain_of(x):
            hit[0]["branches"].append([first])
            return
        f, j = d.unique("fork"), d.unique("join")
        d.d["nodes"] += [{"id": f, "kind": "fork", "parallel": True,
                          "branches": [[x], [first]]}, {"id": j, "kind": "join"}]
        for e in d.edges:
            e[0] = j if e[0] == x else e[0]
            e[1] = f if e[1] == x else e[1]
        d.link(f, j)
        if not d.preds(f):
            d.link("start", f)
        if not d.succs(j):
            d.link(j, "end")
        return

    if "before" in at and at["before"] != "end":
        x = d.known(at["before"])
        if x == "start":
            raise EditError("nothing can run before the start")
        if hit := d.chain_of(x):
            into_chain(hit[0], hit[1], hit[1].index(x))
            return
        for e in d.edges:
            e[1] = first if e[1] == x else e[1]
        if not d.preds(first):
            d.link("start", first)
        d.link(last, x)
        return

    if "after" in at or "from" in at:
        # after: the next step in line. from: one more path out of x.
        x = d.known(at.get("after") or at.get("from"))
        if x == "end":
            raise EditError("nothing can run after the end")
        if hit := d.chain_of(x):
            into_chain(hit[0], hit[1], hit[1].index(x) + 1)
            return
        if d.kind(x) == "fork" and not block and (d.node(x).get("branches") or not d.succs(x)):
            d.node(x).setdefault("branches", []).append([first])
            if not d.succs(x):
                d.link(x, "end")
            return
        onward = d.succs(x)
        if "from" in at and [b for b in onward if b != "end"]:
            # rejoin where the other paths do; else this path runs to the end
            d.link(last, _meeting_point(d, x) or "end")
            d.link(x, first)
            return
        for e in d.edges:
            e[0] = last if e[0] == x else e[0]
        if not onward:
            d.link(last, "end")
        d.link(x, first)
        return

    # nowhere in particular: the new last step
    mine = {first, last}
    tails = d.preds("end") or [n for n in d.ids() if n not in mine and not d.succs(n)
                               and not d.loose(n) and not d.chain_of(n)]
    d.edges[:] = [e for e in d.edges if e[1] != "end"]
    for t in [t for t in tails if t not in mine] or ["start"]:
        d.link(t, first)
    d.link(last, "end")


def _meeting_point(d: Doc, x: str) -> str | None:
    """The join where the paths out of an edge fan-out come together."""
    ends = set()
    for b in d.succs(x):
        seen = set()
        while b not in seen and b != "end" and d.kind(b) != "join" and len(d.succs(b)) == 1:
            seen.add(b)
            b = d.succs(b)[0]
        ends.add(b)
    hit = ends.pop() if len(ends) == 1 else None
    return hit if hit and hit != "end" and d.kind(hit) == "join" else None


def _detach(d: Doc, nid: str) -> None:
    """Take a step out of the line and close the gap. The node itself stays."""
    if hit := d.chain_of(nid):
        fork, chain = hit
        chain.remove(nid)
        fork["branches"] = [c for c in fork["branches"] if c]
        if len(fork["branches"]) < 2:
            _dissolve(d, fork["id"])
        return
    if d.node(nid).get("branches"):
        _spell_out(d, d.node(nid))
    ins, outs = d.preds(nid), d.succs(nid)
    d.unlink(nid)
    for a in ins:
        for b in outs:
            if not d.reaches(a, b):
                d.link(a, b)


def _spell_out(d: Doc, fork: dict) -> None:
    """Turn a fork's declared chains into ordinary edges."""
    after = d.succs(fork["id"])
    d.edges[:] = [e for e in d.edges if e[0] != fork["id"]]
    for chain in fork.pop("branches", None) or []:
        for a, b in zip([fork["id"], *chain], chain):
            d.link(a, b)
        for b in after:
            d.link(chain[-1], b)
    if not d.succs(fork["id"]):
        for b in after:
            d.link(fork["id"], b)
    fork.pop("parallel", None)


def _dissolve(d: Doc, fork_id: str) -> None:
    """One branch isn't parallel: drop the bars, keep the line."""
    fork = d.node(fork_id)
    after = d.succs(fork_id)
    _spell_out(d, fork)
    joins = [b for b in after if b != "end" and d.kind(b) == "join" and len(d.preds(b)) == 1]
    for bar in [fork_id, *joins]:
        _detach(d, bar)
        d.d["nodes"].remove(d.node(bar))


# ---------------------------------------------------------------- operations

def _add(d: Doc, op: dict) -> str:
    lib = {s["id"]: s for s in step_library()}
    what = op.get("step") or "script"
    if what not in lib:
        raise EditError(f"no step type '{what}' — there is: {', '.join(lib)}")
    s = lib[what]
    at = {k: op["at"][k] for k in ("between", "beside", "before", "after", "from")
          if (op.get("at") or {}).get(k)}
    if "block" in s:                           # fork + branches + join in one go
        names: dict[str, str] = {}
        for n in s["block"]:
            names[n["id"]] = d.unique(n["id"])
            d.d["nodes"].append({**copy.deepcopy(n), "id": names[n["id"]]})
        fork = d.node(names[s["block"][0]["id"]])
        fork["branches"] = [[names[i] for i in c] for c in fork["branches"]]
        first, last = fork["id"], names[s["block"][-1]["id"]]
        _insert(d, first, last, at)
        d.edges.append([first, last])
        return fork["branches"][0][0]
    node = copy.deepcopy(s["node"])
    name = slug(op.get("name") or "")
    if op.get("name") and name in d.ids():
        raise EditError(f"'{name}' is already a step here")
    node = {"id": d.unique(name or what), **node}
    for ax in ("x", "y"):
        if isinstance(op.get(ax), (int, float)):
            node[ax] = round(op[ax])
    d.d["nodes"].append(node)
    if op.get("at") is not False:              # at: false → drop it, unwired
        _insert(d, node["id"], node["id"], at)
    if "run_after" in s:                       # a variant that reads the step before
        prev = d.before(node["id"])
        if prev:
            node["run"] = s["run_after"].replace("{prev}", prev[0])
    for k, v in (op.get("set") or {}).items():
        put(node, k, v)
    return node["id"]


def _remove(d: Doc, op: dict) -> None:
    n = d.node(op.get("node", ""))
    _detach(d, n["id"])
    if n in d.d["nodes"]:                      # dissolving a fork may have taken it
        d.d["nodes"].remove(n)


def _move(d: Doc, op: dict) -> str:
    nid = d.node(op.get("node", ""))["id"]
    at = op.get("at") or {}
    if d.kind(nid) in BARS:
        raise EditError("bars stay where they are — move the steps around them")
    if nid in at.values() or nid in (at.get("between") or []):
        raise EditError("a step can't be placed next to itself")
    if not d.loose(nid):
        _detach(d, nid)
    _insert(d, nid, nid, at)
    return nid


def _rename(d: Doc, op: dict) -> str:
    n, new = d.node(op.get("node", "")), slug(op.get("to") or "")
    old = n["id"]
    if new == old:
        return old
    if not new or new in ("start", "end"):
        raise EditError("a step name needs at least one letter, and can't be start or end")
    if new in d.ids():
        raise EditError(f"'{new}' is already a step here")
    n["id"] = new
    for e in d.edges:
        e[:] = [new if x == old else x for x in e]
    # files travel as …/artifacts/<step>/… — a rename must not cut that cord
    ref = re.compile(rf"(?<=artifacts/){re.escape(old)}(?![\w-])")
    for x in d.d["nodes"]:
        if x.get("branches"):
            x["branches"] = [[new if i == old else i for i in c] for c in x["branches"]]
        for k in ("run", "prompt"):
            if x.get(k):
                x[k] = ref.sub(new, x[k])
    return new


def _connect(d: Doc, op: dict) -> None:
    a, b = d.known(op.get("from", "")), d.known(op.get("to", ""))
    if a == "end" or b == "start":
        raise EditError("wires run from start to end")
    if a == b:
        raise EditError("a step can't follow itself")
    if (a, b) in d.wires():
        return
    if (a, b) == ("start", "end"):
        raise EditError("there is nothing to run between start and end")
    if d.reaches(b, a):
        raise EditError(f"'{b}' already runs before '{a}' — flows can't loop")
    ca, cb = d.chain_of(a), d.chain_of(b)
    b_free = b != "end" and d.kind(b) not in BARS and (
        d.loose(b) or not [x for x in d.preds(b) + d.succs(b) if x not in ("start", "end")])
    if cb:
        raise EditError(f"'{b}' is inside a parallel branch — move '{a}' in front of it instead")
    fork = ca[0] if ca else d.node(a) if d.kind(a) == "fork" else {}
    if fork.get("branches") and not b_free and set(d.succs(fork["id"])) <= {"end"} and (
            b == "end" or d.kind(b) == "join"):
        a, ca = fork["id"], None               # the bar the branches meet at
    elif fork.get("branches"):
        if not b_free:
            raise EditError(f"'{a}' is " + ("inside" if ca else "the start of") + " parallel "
                            "branches — they meet at the join; wire onward from there")
        d.unlink(b)
        if ca:
            ca[1].insert(ca[1].index(a) + 1, b)
        else:
            d.node(a)["branches"].append([b])
        return
    # a real neighbour replaces the placeholder wire to a terminal
    d.edges[:] = [e for e in d.edges if not (e == ["start", b] and a != "start")
                  and not (e == [a, "end"] and b != "end")]
    d.link(a, b)
    if a != "start" and not d.preds(a):
        d.link("start", a)
    if b != "end" and not d.succs(b):
        d.link(b, "end")


def _disconnect(d: Doc, op: dict) -> None:
    e = [op.get("from"), op.get("to")]
    if e not in d.edges:
        raise EditError("that wire belongs to a parallel branch — move or remove a step instead"
                        if tuple(e) in d.wires() else f"'{e[0]}' and '{e[1]}' aren't connected")
    d.edges.remove(e)


def _duplicate(d: Doc, op: dict) -> str:
    src = d.node(op.get("node", ""))
    if src["kind"] in BARS:
        raise EditError("pick a step to duplicate, not a bar")
    base = re.sub(r"-\d+$", "", src["id"])
    n = {**copy.deepcopy(src), "id": d.unique(base)}
    n.pop("x", None), n.pop("y", None)
    d.d["nodes"].append(n)
    _insert(d, n["id"], n["id"], {} if d.loose(src["id"]) else {"after": src["id"]})
    return n["id"]


def _parallel(d: Doc, op: dict) -> None:
    """Switch a fork between one-after-another and all-at-once."""
    fork = d.node(op.get("node", ""))
    if fork["kind"] != "fork":
        raise EditError("only a fork can run branches in parallel")
    if not op.get("on", True):
        fork.pop("parallel", None)
        return
    if not fork.get("branches"):
        fork["branches"], meet = _chains(d, fork["id"])
        for nid in [fork["id"], *(i for c in fork["branches"] for i in c)]:
            d.edges[:] = [e for e in d.edges if e[0] != nid]
        for b in meet:
            d.link(fork["id"], b)
    fork["parallel"] = True


def _chains(d: Doc, fork_id: str) -> tuple[list[list[str]], list[str]]:
    """Read branches off the drawing: straight lines from the fork that all
    arrive at the same place."""
    chains, ends = [], set()
    for head in d.succs(fork_id):
        chain, cur = [], head
        while cur != "end" and d.kind(cur) != "join":
            if d.kind(cur) == "fork" or len(d.preds(cur)) != 1 or len(d.succs(cur)) > 1:
                raise EditError(f"can't run these at the same time: '{cur}' is wired to more "
                                "than its own branch")
            chain.append(cur)
            cur = (d.succs(cur) or ["end"])[0]
        ends.add(cur)
        if chain:
            chains.append(chain)
    if len(chains) < 2:
        raise EditError("a fork needs at least two branches to run at the same time")
    if len(ends) != 1:
        raise EditError("the branches have to meet at one join: they end at "
                        + " and ".join(f"'{e}'" for e in sorted(ends)))
    return chains, sorted(ends)


def put(target: dict, key: str, value: Any) -> None:
    """Set `sandbox.net`-style keys; an empty value removes the key."""
    head, _, sub = key.partition(".")
    if sub:
        if head != "sandbox" or sub not in SANDBOX_KEYS:
            raise EditError(f"unknown setting '{key}' — sandbox has: "
                            + ", ".join(sorted(SANDBOX_KEYS)))
        box = {k: v for k, v in (target.get("sandbox") or {}).items() if k != sub}
        if value not in (None, "", []):
            box[sub] = value
        target["sandbox"] = box
        if not box:
            del target["sandbox"]
    elif value in (None, "", []):
        target.pop(head, None)
    else:
        target[head] = value


def _set(d: Doc, op: dict) -> str:
    n = d.node(op.get("node", ""))
    changes = dict(op.get("set") or {})
    for k in changes:
        if k.partition(".")[0] not in NODE_KEYS:
            raise EditError(f"unknown setting '{k}' — a step has: "
                            + ", ".join(sorted(NODE_KEYS - {"x", "y"})))
    if changes.get("kind", n["kind"]) not in KINDS:
        raise EditError(f"kind is one of: {', '.join(sorted(KINDS))}")
    new = changes.pop("id", None)
    for k, v in changes.items():
        put(n, k, v)
    return _rename(d, {"node": n["id"], "to": new}) if new else n["id"]


OPS = {"add": _add, "remove": _remove, "move": _move, "rename": _rename,
       "connect": _connect, "disconnect": _disconnect, "duplicate": _duplicate,
       "parallel": _parallel, "set": _set}


def apply(doc: dict, op: dict) -> tuple[dict, str | None]:
    """→ (new flow, the step to look at next). Raises EditError."""
    fn = OPS.get(op.get("op", ""))
    if not fn:
        raise EditError(f"unknown edit '{op.get('op')}' — one of: {', '.join(OPS)}")
    d = Doc(doc)
    focus = fn(d, op)
    return d.d, focus


# ---------------------------------------------------------------- text ↔ values

def parse_value(key: str, text: str) -> Any:
    """`key=value` from a shell, typed the way the spec wants it."""
    if text == "":
        return None
    if key in LISTS:
        return [x.strip() for x in text.split(",") if x.strip()]
    if key in BOOLS:
        if text.lower() not in ("true", "false", "yes", "no", "on", "off"):
            raise EditError(f"{key} is on or off")
        return text.lower() in ("true", "yes", "on")
    if key in NUMBERS:
        try:
            return int(text) if re.fullmatch(r"-?\d+", text) else float(text)
        except ValueError:
            raise EditError(f"{key} is a number, not '{text}'") from None
    return text


class _Inline(list):
    pass


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(str, lambda d, s: d.represent_scalar(
    "tag:yaml.org,2002:str", s, style="|" if "\n" in s else None))
_Dumper.add_representer(_Inline, lambda d, v: d.represent_sequence(
    "tag:yaml.org,2002:seq", v, flow_style=True))

_ORDER = ("id", "kind", "description", "agent", "model", "prompt", "run", "channel",
          "message", "url", "parallel", "branches", "workdir", "produces",
          "timeout_min", "on_fail", "sandbox", "note", "x", "y")
_FLOW_ORDER = ("id", "name", "description", "vram_gb", "on_fail", "on_vram",
               "schedule", "triggers", "notify", "nodes", "edges", "layout")


def _ordered(d: dict, order: tuple[str, ...]) -> dict:
    return {**{k: d[k] for k in order if k in d}, **d}


def dumps(doc: dict) -> str:
    """YAML a person would have written: settings at their default are left
    out, scripts stay readable blocks, each edge takes one line."""
    out = _ordered(copy.deepcopy(doc), _FLOW_ORDER)
    policy = out.get("on_fail", "stop")
    nodes = []
    for n in out.get("nodes") or []:
        if not isinstance(n, dict):
            nodes.append(n)
            continue
        if isinstance(n.get("sandbox"), dict):
            n["sandbox"] = {k: _Inline(v) if isinstance(v, list) else v
                            for k, v in n["sandbox"].items()
                            if v not in ("", [], None, False)}
        n = {k: v for k, v in n.items()
             if v not in ("", [], {}, None) and (k, v) != ("parallel", False)
             and not (k == "timeout_min" and v == 0)
             and not (k == "on_fail" and v == policy)}
        if isinstance(n.get("branches"), list):
            n["branches"] = [_Inline(c) if isinstance(c, list) else c for c in n["branches"]]
        if isinstance(n.get("produces"), list):
            n["produces"] = _Inline(n["produces"])
        for k in ("x", "y", "timeout_min"):
            if isinstance(n.get(k), float) and n[k].is_integer():
                n[k] = int(n[k])
        nodes.append(_ordered(n, _ORDER))
    if nodes:
        out["nodes"] = nodes
    if isinstance(out.get("triggers"), list):
        usual = {"enabled": True, "cooldown_s": 0, "pass_artifacts": True}
        out["triggers"] = [{k: v for k, v in t.items() if k not in usual or v != usual[k]}
                           if isinstance(t, dict) else t for t in out["triggers"]]
    if isinstance(out.get("edges"), list):
        out["edges"] = [_Inline(e) if isinstance(e, (list, tuple)) else e for e in out["edges"]]
    return yaml.dump(out, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=10**6)


def read(path: Path) -> dict:
    """A flow file as plain data — for editing, so the spec may be unfinished."""
    doc = yaml.load(path.read_text(), Loader=_UniqueKeyLoader)
    if not isinstance(doc, dict):
        raise EditError(f"{path} is not a flow")
    return doc


def write(path: Path, text: str, *, keep: bool = True) -> Path | None:
    """Replace a flow file in one step. Comments don't survive an edit, so a
    file that has some is kept next to it — returns where."""
    kept = None
    if keep and path.exists():
        old = path.read_text()
        if old != text and _has_comments(old):
            kept = path.with_name(path.name + ".bak")
            kept.write_text(old)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(text)
    tmp.replace(path)
    return kept


def _has_comments(text: str) -> bool:
    """Real YAML comments — a `#` line inside a script block isn't one."""
    inside: set[int] = set()        # lines that belong to a multi-line value
    after: dict[int, int] = {}      # line → column where its last token ends
    try:
        for t in yaml.scan(text):
            a, b = t.start_mark, t.end_mark
            if isinstance(t, yaml.ScalarToken) and b.line > a.line:
                inside.update(range(a.line, b.line))
            after[b.line] = max(after.get(b.line, 0), b.column)
    except yaml.YAMLError:
        return True
    return any("#" in line[after.get(i, 0):] for i, line in enumerate(text.splitlines())
               if i not in inside)

# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What is wrong with a flow, where, and what would fix it.

`spec.loads` decides whether a flow may run. This looks at the same flow the
way a colleague would: it pins every message to a step and adds the mistakes
that are legal but surely not meant — a script that curls inside a sandbox
without network, a step nobody wired up, files read from a step that hasn't
run yet. A `fix` is an edit for `edit.apply`: a button in the UI, a command
line in the CLI.
"""
from __future__ import annotations

import re
import shlex
from typing import Any

import yaml

from .edit import Doc, EditError, apply
from .preflight import _QUOTED, _script_tools
from .spec import SpecResult, loads

Problem = dict[str, Any]   # {level: error|warn, node: id|None, msg, fix?: {label, op}}

_NET_TOOLS = {"curl", "wget", "ssh", "scp", "sftp", "ftp", "lftp", "gh", "ping", "dig"}
_NET_USE = re.compile(
    r"\b(git)\s+(?:-C\s+\S+\s+)?(?:push|pull|fetch|clone)\b"
    r"|\b(npm|pnpm|yarn|pip3?|uv|cargo)\s+(?:pip\s+)?(?:install|add|ci|sync)\b")
_FILES_OF = re.compile(r"\$\{?QFLOW_RUN_DIR\}?\"?/artifacts/([A-Za-z][\w-]*)")
_WHERE = re.compile(r"^(?P<id>[\w-]+)(?:\.(?P<list>\w+)\[(?P<i>\d+)\])?[^:]*: (?P<msg>.*)$", re.S)


def check(text: str, secrets: set[str] | None = None) -> list[Problem]:
    """Problems of a YAML text."""
    r = loads(text)
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        doc = None
    return problems(r, doc if isinstance(doc, dict) else {}, secrets)


def problems(r: SpecResult, doc: dict, secrets: set[str] | None = None) -> list[Problem]:
    """Validation results plus advice, errors first. `secrets` = known names."""
    try:
        d = Doc(doc)
        ids = d.ids()
    except (KeyError, TypeError, ValueError):   # too broken to look at closely
        return [{"level": "error", "node": None, "msg": m} for m in r.errors]
    out = [_place(m, "error", doc, ids) for m in r.errors]
    out += [_place(m, "warn", doc, ids) for m in r.warnings]
    for n in d.d["nodes"]:
        out += [{"level": "warn", "node": n["id"], **p} for p in _advise(d, n, secrets or set())]
    return out


def _place(text: str, level: str, doc: dict, ids: list[str]) -> Problem:
    """'flow.nodes[2]: msg' → msg, pinned to that node."""
    m = _WHERE.match(text)
    if not m:
        return {"level": level, "node": None, "msg": text}
    node = m["id"] if m["id"] in ids else None
    if m["list"] == "nodes":
        raw = (doc.get("nodes") or [])[int(m["i"]):][:1]
        node = raw[0].get("id") if raw and isinstance(raw[0], dict) else None
    elif m["list"]:
        node = None
    return {"level": level, "node": node, "msg": m["msg"]}


def _advise(d: Doc, n: dict, secrets: set[str]) -> list[Problem]:
    nid, kind, out = n["id"], n.get("kind"), []
    box = n.get("sandbox") or {}
    text = str(n.get("run") if kind == "script" else n.get("prompt") or "")

    if len(d.ids()) > 1 and d.loose(nid):
        out.append({"msg": "not connected to anything. It still runs, right at the start",
                    "fix": {"label": "make it the last step", "op": {"op": "move", "node": nid}}})

    if kind == "script" and not box.get("open") and box.get("net") != "full":
        plain = _QUOTED.sub(" ", text)
        use = [t for t in _script_tools(text) if t in _NET_TOOLS]
        use += [next(filter(None, m)) for m in _NET_USE.findall(plain)]
        if use:
            out.append({"msg": f"uses {use[0]}, but steps have no network unless you allow it",
                        "fix": {"label": "allow network", "op": {
                            "op": "set", "node": nid, "set": {"sandbox.net": "full"}}}})

    earlier = d.before(nid)
    for src in dict.fromkeys(_FILES_OF.findall(text)):
        if src not in d.ids():
            out.append({"msg": f"reads files of '{src}', but there is no such step"})
        elif src != nid and src not in earlier:
            p: Problem = {"msg": f"reads files of '{src}', which doesn't run before it"}
            op = {"op": "connect", "from": src, "to": nid}
            try:
                apply(d.d, op)
                p["fix"] = {"label": f"run it after {src}", "op": op}
            except EditError:
                pass                      # would loop, or cross a parallel branch
            out.append(p)

    if kind == "script" and not box.get("open"):
        have = box.get("env") or []
        for s in sorted(secrets - set(have)):
            if re.search(rf"\$\{{?{re.escape(s)}\b", text):
                out.append({"msg": f"uses ${s}, but that secret isn't handed to this step",
                            "fix": {"label": f"pass {s}", "op": {
                                "op": "set", "node": nid, "set": {"sandbox.env": [*have, s]}}}})
    return out


def as_command(flow: str, op: dict) -> str:
    """The shell spelling of a fix."""
    if op["op"] == "move":
        return f"qflow move {flow} {op['node']}"
    if op["op"] == "connect":
        return f"qflow wire {flow} {op['from']} {op['to']}"
    pairs = " ".join(shlex.quote(f"{k}={','.join(v) if isinstance(v, list) else v}")
                     for k, v in op["set"].items())
    return f"qflow set {flow} {op['node']} {pairs}"

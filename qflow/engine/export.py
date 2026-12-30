# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Bash export — compile a flow spec to a standalone script.

Same execution model as the engine: nodes run one at a time; only a fork
with declared `branches:` and `parallel: true` puts chains in the background.
Honors timeouts and on_fail; bwrap sandboxing is inlined when available.
Missing vs the daemon: SSE, run DB, VRAM gate, triggers.

    qflow export <flow> > flow.sh
"""
from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

from ..servers import Registry, Server, opencode
from ..spec import Flow, Node
from . import notify, sandbox
from .vram import served


class _Live(str):
    """Text in which $RUN_DIR stays a variable."""


def _q(a: str) -> str:
    """Quote for emitted bash: $-paths expand at runtime, everything else literal."""
    if isinstance(a, _Live):
        return _dq(a)
    if a.startswith("$"):
        return f'"{a}"'
    return shlex.quote(a)


def _dq(text: str) -> str:
    """Double-quote text literally, except our own $QFLOW_RUN_ID / $RUN_DIR."""
    esc = re.sub(r'([\\"`$])', r"\\\1", text)
    return '"' + re.sub(r"\\(\$(?:QFLOW_RUN_ID|RUN_DIR)\b)", r"\1", esc) + '"'


def _cmd(node: Node, server: Server | None = None) -> list[str]:
    if node.kind == "script":
        return ["bash", "-c", node.run]
    if node.kind == "agent":
        cmd = ["opencode", "run", *(["--standalone"] if server else []), "--auto"]
        if node.agent:
            cmd += ["--agent", node.agent]
        if node.model:
            cmd += ["--model", server.ref if server else node.model]
        prompt = node.prompt or "Run your full cycle according to your instructions."
        cmd += [_Live(re.sub(r"\$\{?QFLOW_ARTIFACTS\b\}?", f"$RUN_DIR/artifacts/{node.id}",
                             re.sub(r"\$\{?QFLOW_RUN_DIR\b\}?", "$RUN_DIR", prompt)))]
        return cmd
    return []


def _node_fn(node: Node, flow: Flow, servers: Registry) -> str:
    """Emit a bash function that runs one node (sandboxed if possible)."""
    nid = node.id
    if node.kind == "notify":
        # daemon dispatches channels itself; in bash we inline the common ones.
        # {flow}/{node}/{run_id} template vars get static values where known
        tctx = {"flow": flow.id, "flow_name": flow.name, "node": nid,
                "run_id": "$QFLOW_RUN_ID", "status": "reached"}
        msg = notify.render(node.message or "{flow} reached {node}", tctx)
        body = {
            "desktop": f"notify-send -a QuantFlow {_dq('QuantFlow · ' + flow.id)} {_dq(msg)}"
                       f" 2>/dev/null || echo {_dq('[notify] ' + msg)}",
            "webhook": "curl -fsS -X POST -H 'content-type: application/json' -d "
                       + _dq(json.dumps({"node": nid, "message": msg}, ensure_ascii=False))
                       + f" {shlex.quote(node.url)}",
            "command": notify.render(node.run, tctx),
        }.get(node.channel, f"echo {_dq('[notify] ' + msg)}")
        return f"""run_{_sh(nid)}() {{
  # {nid} — notify node ({node.channel}) — daemon-side in the engine, inlined here
  {body}
}}"""
    server = servers.find(node.model) if node.kind == "agent" else None
    cmd = _cmd(node, server)
    env = {
        "PATH": "$PATH", "HOME": "$HOME",       # as in the engine; else only /usr/bin is found
        "QFLOW_RUN_ID": "$QFLOW_RUN_ID",
        "QFLOW_RUN_DIR": "$RUN_DIR",
        "QFLOW_ARTIFACTS": f"$RUN_DIR/artifacts/{nid}",
        "QFLOW_NODE_ID": nid,
    }
    for name in node.sandbox.get("env", []) or []:
        env[name] = f"${name}"
    guards = ""
    if server:
        extra = opencode(server, server.model, server.num_ctx)
        if n := server.api_key_env:
            env[n] = f"${n}"
            guards += f'  export {n}="${{{n}:?key for {server.name}}}"\n'
        if node.sandbox.get("open") or not sandbox.available():
            cmd = ["env", *(f"{k}={v}" for k, v in extra.items()), *cmd]
        env |= extra
        guards += ("  need_server " + " ".join(shlex.quote(x) for x in (
            server.base, server.start, server.stop)) + " || return 1\n")
    elif node.kind == "agent" and any(served(n.model) for n in flow.nodes.values()):
        guards += "  drop_server\n"       # it would leave ollama no video memory
    tools = sandbox.tool_names(node)
    tools_dir = f"$RUN_DIR/.tools/{nid}"
    argv, _, sandboxed = sandbox.wrap(cmd, node, Path("$RUN_DIR"), env,
                                      inline_env=True, tools_dir=Path(tools_dir))
    argv_s = " ".join(_q(a) for a in argv)
    timeout_s = int(node.timeout_min * 60)
    for name in node.sandbox.get("env", []) or []:
        guards += f'  export {name}="${{{name}:?required env {name} — see secrets store}}"\n'
    if tools and sandboxed:
        guards += (f'  mkdir -p "{tools_dir}"; for t in {" ".join(map(shlex.quote, tools))}; '
                   f'do p=$(command -v "$t") && ln -sf "$p" "{tools_dir}/$t"; done\n')
    produces = ""
    for rel in node.produces:
        if rel.startswith("$"):
            src = f'"{rel}"'
        elif Path(rel).is_absolute():
            src = shlex.quote(rel)
        else:
            src = shlex.quote(f"{node.workdir}/{rel}" if node.workdir else rel)
        produces += (f"\n  [ -e {src} ] "
                     f"&& cp -r {src} \"$RUN_DIR/artifacts/{nid}/\" || true")
    sandbox_note = "bwrap" if sandboxed else "UNSANDBOXED (bwrap missing or open:true)"
    return f"""run_{_sh(nid)}() {{
  # {nid} — {node.kind} — {sandbox_note} — timeout {node.timeout_min}m
{guards}  mkdir -p "$RUN_DIR/artifacts/{nid}"
  timeout -k 60 {timeout_s} {argv_s} > "$RUN_DIR/logs/{nid}.log" 2>&1 || return $?{produces}
}}"""


def _sh(nid: str) -> str:
    # injective: ids may hold both '-' and '_', function names only '_'
    return nid.replace("_", "__").replace("-", "_")


def _call(nid: str, flow: Flow, stop: str) -> str:
    """Node invocation honoring on_fail — `stop` is what a hard failure does."""
    fn = f"run_{_sh(nid)}"
    if flow.nodes[nid].on_fail == "continue":
        return f'{fn} || echo "# {nid} failed (on_fail=continue)" >&2'
    return f"{fn} || {stop}"


def _fork_bash(flow: Flow, fork: Node) -> str:
    """Declared-branch fork → one subshell per chain. A failing chain aborts
    only itself; the fork then fails as a whole, like in the engine."""
    chains = flow.resolve_branches(fork)
    how = "parallel" if fork.parallel else "sequential"
    out = [f'echo "— {fork.id} (fork, {len(chains)} {how} chains)"; _bad=0']
    for chain in chains:
        calls = "; ".join(_call(c, flow, "exit $?") for c in chain)
        out.append(f"( {calls} ) &" if fork.parallel else f"( {calls} ) || _bad=1")
        if fork.parallel:
            out.append('_pids="${_pids:-} $!"')
    if fork.parallel:
        out.append('for _p in $_pids; do wait "$_p" || _bad=1; done; _pids=')
    out.append(f'[ "$_bad" -eq 0 ] || echo "# {fork.id} failed (on_fail=continue)" >&2'
               if fork.on_fail == "continue" else
               f'[ "$_bad" -eq 0 ] || flow_failed {fork.id}')
    return "\n".join(out)


_SERVER_FN = """
# Model servers: started when a step needs one, stopped when the script ends or
# a step needs something else. One that was already up is used and left alone.
# What we started is kept in a file, because branches run in subshells.
SERVER="$RUN_DIR/.server"
server_up() { curl -fsS -m 3 "$1/health" 2>/dev/null | grep -qv '"loaded": *false'; }
drop_server() {
  [ -f "$SERVER" ] || return 0
  { read -r _; read -r _pid; read -r _stop; } < "$SERVER"; rm -f "$SERVER"
  [ -z "$_stop" ] || bash -c "$_stop" >/dev/null 2>&1
  kill "$_pid" 2>/dev/null || true
}
need_server() {  # url, start command, stop command
  if [ -f "$SERVER" ]; then
    [ "$(head -n 1 "$SERVER")" != "$1 $2" ] || return 0
    drop_server
  elif server_up "$1"; then return 0; fi
  [ -n "$2" ] || { echo "nothing answers at $1" >&2; return 1; }
  if command -v ollama >/dev/null; then ollama ps | awk 'NR > 1 {print $1}' | xargs -r -n 1 ollama stop; fi
  echo "starting: $2"; bash -c "exec $2" >> "$RUN_DIR/logs/server.log" 2>&1 &
  printf '%s\\n' "$1 $2" "$!" "$3" > "$SERVER"
  for _ in $(seq 1 300); do server_up "$1" && return 0; sleep 2; done
  echo "$1 did not come up, see $RUN_DIR/logs/server.log" >&2; return 1
}
trap drop_server EXIT
"""


def to_bash(flow: Flow, servers: Registry | None = None) -> str:
    servers = servers or Registry()
    declared_members = flow.branch_nodes()
    fns = ["# --- node functions "
           "----------------------------------------------------"]
    body = [f"echo {_dq(f'=== flow {flow.id} — {flow.name} ===')}"]

    for n in flow.nodes.values():
        if n.kind not in ("fork", "join"):
            fns.append(_node_fn(n, flow, servers))

    for level in flow.levels():
        for nid in level:
            node = flow.nodes[nid]
            if nid in declared_members:
                continue
            if node.kind == "fork" and node.branches:
                body.append(_fork_bash(flow, node))
            elif node.kind in ("fork", "join"):
                body.append(f'echo "— {nid} ({node.kind})"')
            else:
                body.append(_call(nid, flow, f"flow_failed {nid}"))

    body.append('echo; echo "=== flow completed ==="')

    header = f"""#!/usr/bin/env bash
# QuantFlow export — {" ".join(flow.name.split())} ({flow.id})
# generated by `qflow export` — best-effort standalone; no SSE/DB/scheduler.
# Sandbox: bwrap wrapped when available (same profile as the engine).
set -u
export QFLOW_RUN_ID="export-$$"
RUN_DIR="${{QFLOW_RUN_DIR:-$(pwd)/qflow-run-$(date +%Y%m%d-%H%M%S)}}"
mkdir -p "$RUN_DIR/logs" "$RUN_DIR/artifacts"
flow_failed() {{ echo "=== flow FAILED at $1 — see $RUN_DIR/logs/$1.log ===" >&2; exit 1; }}
"""
    if any(n.kind == "agent" and served(n.model) for n in flow.nodes.values()):
        header += _SERVER_FN
    return header + "\n" + "\n\n".join(fns) + "\n\n" + "\n".join(body) + "\n"

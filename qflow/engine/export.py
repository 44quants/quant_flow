"""Bash export — compile a flow spec to a standalone script.

Best-effort parity with the engine: sequential levels, `&` + `wait` for
parallel nodes/branches, `timeout -k` per node, on_fail semantics, bwrap
sandboxing inlined when available. Missing vs the daemon: SSE, run DB,
VRAM ledger, scheduler.

    qflow export <flow> > flow.sh
"""
from __future__ import annotations

import shlex
from pathlib import Path

from ..spec import Flow, Node
from . import notify, sandbox


def _q(a: str) -> str:
    """Quote for emitted bash: $-paths expand at runtime, everything else literal."""
    if a.startswith("$"):
        return f'"{a}"'
    return shlex.quote(a)


def _cmd(node: Node) -> list[str]:
    if node.kind == "script":
        return ["bash", "-c", node.run]
    if node.kind == "agent":
        cmd = ["opencode", "run", "--auto"]
        if node.agent:
            cmd += ["--agent", node.agent]
        if node.model:
            cmd += ["--model", node.model]
        cmd += [node.prompt or "Run your full cycle according to your instructions."]
        return cmd
    return []


def _node_fn(node: Node, flow: Flow) -> str:
    """Emit a bash function that runs one node (sandboxed if possible)."""
    nid = node.id
    if node.kind == "notify":
        # daemon dispatches channels itself; in bash we inline the common ones.
        # {flow}/{node}/{run_id} template vars get static values where known
        tctx = {"flow": flow.id, "flow_name": flow.name, "node": nid,
                "run_id": "$QFLOW_RUN_ID", "status": "reached"}
        msg = notify.render(node.message or "{flow} reached {node}",
                            tctx).replace("'", "'\\''")
        body = {
            "desktop": f"command -v notify-send >/dev/null && notify-send -a QuantFlow 'QuantFlow · {flow.id}' '{msg}' || echo \"[notify] {msg}\"",
            "webhook": f"curl -fsS -X POST -H 'content-type: application/json' -d '{{\"node\":\"{nid}\",\"message\":\"{msg}\"}}' '{node.url}' || true",
            "command": notify.render(node.run, tctx),
        }.get(node.channel, f"echo '[notify] {msg}'")
        return f"""run_{_sh(nid)}() {{
  # {nid} — notify node ({node.channel}) — daemon-side in the engine, inlined here
  {body}
}}"""
    cmd = _cmd(node)
    env = {
        "QFLOW_RUN_ID": "$QFLOW_RUN_ID",
        "QFLOW_RUN_DIR": "$RUN_DIR",
        "QFLOW_ARTIFACTS": f"$RUN_DIR/artifacts/{nid}",
        "QFLOW_NODE_ID": nid,
    }
    for name in node.sandbox.get("env", []) or []:
        env[name] = f"${name}"
    argv, _, sandboxed = sandbox.wrap(cmd, node, Path("$RUN_DIR"), env)
    argv_s = " ".join(_q(a) for a in argv)
    timeout_s = int(node.timeout_min * 60)
    guards = ""
    for name in node.sandbox.get("env", []) or []:
        guards += f'  export {name}="${{{name}:?required env {name} — see secrets store}}"\n'
    produces = ""
    for rel in node.produces:
        if rel.startswith("$"):
            src = f'"{rel}"'
        elif Path(rel).is_absolute():
            src = shlex.quote(rel)
        else:
            src = shlex.quote(f"{node.workdir}/{rel}" if node.workdir else rel)
        produces += (f"\n  [ -e {src} ] && mkdir -p \"$RUN_DIR/artifacts/{nid}\" "
                     f"&& cp -r {src} \"$RUN_DIR/artifacts/{nid}/\" || true")
    sandbox_note = "bwrap" if sandboxed else "UNSANDBOXED (bwrap missing or open:true)"
    return f"""run_{_sh(nid)}() {{
  # {nid} — {node.kind} — {sandbox_note} — timeout {node.timeout_min}m
{guards}  timeout -k 60 {timeout_s} {argv_s} > "$RUN_DIR/logs/{nid}.log" 2>&1{produces}
}}"""


def _sh(nid: str) -> str:
    return nid.replace("-", "_")


def _call(nid: str, flow: Flow, chain: bool = False) -> str:
    """Inline node invocation honoring on_fail (chain mode = 'return' on stop)."""
    node = flow.nodes[nid]
    fn = f"run_{_sh(nid)}"
    if node.on_fail == "continue":
        return f'{fn} || echo "# {nid} failed (on_fail=continue)" >&2'
    if chain:
        return f"{fn} || return $?"
    return f'{fn} || FLOW_FAILED=1'


def _fork_bash(flow: Flow, fork: Node) -> str:
    """Declared-branch fork → one `&`-spawned function per chain + wait."""
    chains = flow.resolve_branches(fork)
    out = [f'echo "— {fork.id} (fork, {len(chains)} branches)"']
    for i, chain in enumerate(chains):
        calls = "; ".join(_call(c, flow, chain=True) for c in chain)
        out.append(f"_br{i}() {{ {calls}; }}")
        out.append(f"_br{i} & _brpid{i}=$!")
    for i in range(len(chains)):
        out.append(f"wait $_brpid{i}; [ $? -eq 0 ] || FLOW_FAILED=1")
    return "\n".join(out)


def to_bash(flow: Flow) -> str:
    levels = flow.levels()
    declared_members = flow.branch_nodes()
    fns = ["# --- node functions "
           "----------------------------------------------------"]
    body = [f'echo "=== flow {flow.id} — {flow.name} ==="']

    for n in flow.nodes.values():
        if n.kind in ("fork", "join"):
            continue
        fns.append(_node_fn(n, flow))

    for level in levels:
        nids = [n for n in level if n not in declared_members]
        if not nids:
            continue
        for n in nids:
            node = flow.nodes[n]
            if node.kind == "fork":
                if node.branches:
                    body.append(_fork_bash(flow, node))
                else:
                    body.append(f'echo "— {n} (fork)"')
            elif node.kind == "join":
                body.append(f'echo "— {n} (join)"')
        exec_nodes = [n for n in nids if flow.nodes[n].kind not in ("fork", "join")]
        if not exec_nodes:
            continue
        if len(exec_nodes) == 1:
            body.append(_call(exec_nodes[0], flow))
        else:
            for n in exec_nodes:
                body.append(f"run_{_sh(n)} & _pid_{_sh(n)}=$!")
            for n in exec_nodes:
                body.append(f"wait $_pid_{_sh(n)}; [ $? -eq 0 ] || "
                            + ("true" if flow.nodes[n].on_fail == "continue"
                               else "FLOW_FAILED=1"))
        body.append('[ "$FLOW_FAILED" -eq 0 ] || { echo "=== flow FAILED ===" >&2; exit 1; }')

    body.append('echo; echo "=== flow completed ==="')

    header = f"""#!/usr/bin/env bash
# QuantFlow export — {flow.name} ({flow.id})
# generated by `qflow export` — best-effort standalone; no SSE/DB/scheduler.
# Sandbox: bwrap wrapped when available (same profile as the engine).
set -u
export QFLOW_RUN_ID="export-$$"
RUN_DIR="${{QFLOW_RUN_DIR:-$(pwd)/qflow-run-$(date +%Y%m%d-%H%M%S)}}"
mkdir -p "$RUN_DIR/logs" "$RUN_DIR/artifacts"
FLOW_FAILED=0
"""
    return header + "\n" + "\n\n".join(fns) + "\n\n" + "\n".join(body) + "\n"

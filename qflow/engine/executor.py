# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Flow executor.

Model: topological levels, each level's nodes run sequentially. The one
concurrency point: a fork with declared `branches:` AND `parallel: true`
runs its chains in threads — the validator + a runtime free-VRAM gate
bound the combined footprint. Forks without `parallel` serialize their
chains; edge fan-out (fork without `branches:`) stays sequential always.
Joins are barriers — nothing past a join starts until everything before
it finished, by construction.

Per node: subprocess (sandboxed via bubblewrap — see sandbox.py) in its
workdir, output teed to runs/<id>/logs/<node>.log + the caller's emit, own
process group so timeout/abort/kill-switch reaps the tree, declared
`produces` files collected into runs/<id>/artifacts/<node>/.

VRAM: design-time validate_flow before starting (errors abort unless
on_vram=warn); runtime free-space check before every concurrent level.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ..db import DB
from ..energy import Meter
from ..servers import Lane, Registry, Server, ServerError
from ..spec import Flow, Node
from . import inputs, notify, sandbox, vram

Emit = Callable[[dict], None]

_ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM",
             "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "SHELL",
             "SSH_AUTH_SOCK")


class RunHandle:
    """Live-run control handle — the kill-switch."""

    def __init__(self, run_id: str):
        self.run_id = run_id
        self._abort = threading.Event()
        self._procs: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()
        self.meter: Meter | None = None      # set once the run is going

    @property
    def aborted(self) -> bool:
        return self._abort.is_set()

    def register(self, node_id: str, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs[node_id] = proc
        if self.aborted:
            self._kill(proc)

    def unregister(self, node_id: str) -> None:
        with self._lock:
            self._procs.pop(node_id, None)

    def request_stop(self) -> None:
        self._abort.set()
        with self._lock:
            procs = list(self._procs.values())
        for p in procs:
            self._kill(p)

    @staticmethod
    def _kill(proc: subprocess.Popen) -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass


# no shell touches a prompt, so these would reach the model as literal text
_PROMPT_VARS = re.compile(r"\$\{?(QFLOW_RUN_DIR|QFLOW_ARTIFACTS)\b\}?")


def _node_cmd(node: Node, env: dict[str, str] | None = None,
              server: Server | None = None) -> list[str]:
    if node.kind == "script":
        return ["bash", "-c", node.run]
    if node.kind == "agent":
        cmd = ["opencode", "run", "--auto"]
        if server:      # a private opencode: a shared one wouldn't know this provider
            cmd.insert(2, "--standalone")
        if node.agent:
            cmd += ["--agent", node.agent]
        if node.model:
            cmd += ["--model", server.ref if server else node.model]
        prompt = node.prompt or "Run your full cycle according to your instructions."
        return cmd + [_PROMPT_VARS.sub(lambda m: (env or {}).get(m[1], m[0]), prompt)]
    return []  # fork/join markers — not executed


def _node_env(node: Node, ctx: "_Ctx", sec: dict[str, str]) -> dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    env.update({
        "QFLOW_RUN_ID": ctx.run_id,
        "QFLOW_RUN_DIR": str(ctx.run_dir),
        "QFLOW_ARTIFACTS": str(ctx.run_dir / "artifacts" / node.id),
        "QFLOW_NODE_ID": node.id,
    })
    for k, v in ctx.trigger_env.items():
        env[k] = v
    # secrets.toml only — no os.environ fallback: a flow must not be able to
    # name arbitrary vars in the daemon's environment and receive them.
    for name in node.sandbox.get("env", []) or []:
        if name in sec:
            env[name] = sec[name]
        else:
            ctx.emit({"type": "warn", "node": node.id,
                      "msg": f"env '{name}' declared but not found in secrets.toml"})
    return env


def _collect_produces(node: Node, run_dir: Path, emit: Emit) -> None:
    dest = run_dir / "artifacts" / node.id
    for rel in node.produces:
        src = Path(os.path.expandvars(rel)
                   .replace("$QFLOW_RUN_DIR", str(run_dir))
                   .replace("$QFLOW_ARTIFACTS", str(run_dir / "artifacts" / node.id))).expanduser()
        if not src.is_absolute():
            # relative produces: resolve against the node's workdir, else the
            # run dir — the two places a node can actually write
            src = (Path(node.workdir) if node.workdir else run_dir) / rel
        if not src.exists():
            emit({"type": "warn", "node": node.id,
                  "msg": f"produces '{rel}' not found — nothing collected"})
            continue
        dest.mkdir(parents=True, exist_ok=True)
        tgt = dest / src.name
        if src.is_dir():
            shutil.copytree(src, tgt, dirs_exist_ok=True)
        else:
            shutil.copy2(src, tgt)


def _status_json(run_dir: Path, payload: dict) -> None:
    tmp = run_dir / "status.json.tmp"
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False))
    tmp.replace(run_dir / "status.json")


class _Ctx:
    """Per-run shared state — threads coordinate through this."""

    def __init__(self, flow: Flow, db: DB, run_id: str, run_dir: Path,
                 conf_dir: Path, emit: Emit, handle: RunHandle,
                 sizes: dict[str, float], overhead: float,
                 ollama_url: str, lane: Lane, meter: Meter):
        self.flow = flow
        self.db = db
        self.run_id = run_id
        self.run_dir = run_dir
        self.conf_dir = conf_dir
        self.handle = handle
        self.sizes = sizes
        self.overhead = overhead
        self.ollama_url = ollama_url
        self.lane, self.meter = lane, meter
        self.state: dict[str, Any] = {
            "run_id": run_id, "flow_id": flow.id, "status": "running",
            "nodes": {}, "started": time.time(),
        }
        self.secrets = notify.load_secrets(conf_dir)
        self._emit_raw = emit
        self._lock = threading.Lock()
        self.run_failed = False
        self.stop_reason = ""
        self.trigger: dict[str, Any] = {}
        self.trigger_env: dict[str, str] = {}

    def emit(self, ev: dict) -> None:
        with self._lock:
            try:
                self._emit_raw(ev)
            except Exception:
                pass

    def mark(self, nid: str, **kw: Any) -> None:
        with self._lock:
            self.state["nodes"].setdefault(nid, {}).update(kw)
            _status_json(self.run_dir, self.state)


def _exec_notify(node: Node, ctx: _Ctx) -> tuple[str, int]:
    """`kind: notify` — daemon-side dispatch, no subprocess, no sandbox."""
    nid, run_id = node.id, ctx.run_id
    ctx.mark(nid, status="running")
    ctx.db.node_status(run_id, nid, "running")
    ctx.emit({"type": "node_start", "node": nid, "kind": node.kind})
    t0 = time.time()
    ch: dict[str, Any] = {"type": node.channel}
    if node.channel == "webhook":
        ch["url"] = node.url
    elif node.channel == "command":
        ch["run"] = node.run
    nctx = {"flow": ctx.flow.id, "flow_name": ctx.flow.name, "run_id": run_id,
            "run_dir": str(ctx.run_dir), "node": nid, "status": "reached",
            "message": node.message or "{flow_name} reached {node}",
            "trigger": ctx.trigger.get("kind", "manual")}
    ok = notify.dispatch([ch], nctx, ctx.conf_dir, ctx.emit, where=nid)
    status = "done" if ok else "failed"
    ctx.mark(nid, status=status, duration_s=round(time.time() - t0, 1))
    ctx.db.node_status(run_id, nid, status, detail={"channel": node.channel})
    ctx.emit({"type": "node_end", "node": nid, "status": status})
    return status, 0 if ok else 1


def _exec_node(node: Node, ctx: _Ctx) -> tuple[str, int]:
    """Execute one node to completion. Returns (status, exit_code)."""
    if node.kind == "notify":
        return _exec_notify(node, ctx)
    nid, run_id = node.id, ctx.run_id
    # the env var must point at a real dir — scripts write $QFLOW_ARTIFACTS/x
    # directly; produces collection only handles what lands there
    (ctx.run_dir / "artifacts" / nid).mkdir(parents=True, exist_ok=True)
    log_path = ctx.run_dir / "logs" / f"{nid}.log"
    ctx.mark(nid, status="running", log=str(log_path))
    ctx.db.node_status(run_id, nid, "running", log_path=str(log_path))
    ctx.emit({"type": "node_start", "node": nid, "kind": node.kind})

    env = _node_env(node, ctx, ctx.secrets)
    cmd = _node_cmd(node, env)
    cwd = node.workdir or str(ctx.run_dir)
    sandboxed = not node.sandbox.get("open") and sandbox.available()

    t0, code, timed_out, why = time.time(), -1, False, ""
    proc: subprocess.Popen | None = None
    try:
        # inner ones end first: the lane may still have something to log
        with (ctx.meter.step(nid, node.kind == "agent"), open(log_path, "w") as log,
              contextlib.ExitStack() as held):
            # the node's own command, not the bwrap plumbing around it
            log.write(f"$ {' '.join(shlex.quote(c) for c in cmd)}\n")
            log.write(f"# cwd={cwd} timeout={f'{node.timeout_min:g}m' if node.timeout_min else 'none'} sandboxed={sandboxed}\n\n")
            log.flush()

            def say(msg: str) -> None:
                log.write(f"» {msg}\n")
                log.flush()
                ctx.emit({"type": "log", "node": nid, "line": f"» {msg}"})

            if node.kind == "agent" and (got := held.enter_context(ctx.lane.use(node.model, say))):
                server, extra = got
                env |= extra
                cmd = _node_cmd(node, env, server)
            argv, env, sandboxed = sandbox.wrap(cmd, node, ctx.run_dir, env)
            proc = subprocess.Popen(
                argv, cwd=cwd if not sandboxed else None, env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1, start_new_session=True,
                errors="replace",  # binary output must not kill the reader
            )
            ctx.handle.register(nid, proc)
            assert proc.stdout is not None
            # the step's time; loading its model is not on the clock
            deadline = time.time() + node.timeout_min * 60 if node.timeout_min else None
            if deadline is not None:
                # kill the group at the deadline — covers silent procs too
                # (the stdout loop below blocks, so a poll-only check can't)
                def _timeout_watchdog() -> None:
                    nonlocal timed_out
                    try:
                        proc.wait(timeout=node.timeout_min * 60)
                    except subprocess.TimeoutExpired:
                        if not ctx.handle.aborted:
                            timed_out = True
                            RunHandle._kill(proc)
                threading.Thread(target=_timeout_watchdog, daemon=True).start()
            for line in proc.stdout:
                log.write(line)
                log.flush()
                ctx.emit({"type": "log", "node": nid, "line": line.rstrip("\n")})
            while True:
                code = proc.poll()
                if code is not None or ctx.handle.aborted:
                    break
                if deadline is not None and time.time() > deadline:
                    timed_out = True
                    break
                time.sleep(0.1)
            if code is None:
                timed_out = timed_out or not ctx.handle.aborted
                RunHandle._kill(proc)
                proc.wait()
                code = proc.returncode
            proc.stdout.close()
            ctx.handle.unregister(nid)
    except ServerError as e:
        why = str(e)
        with open(log_path, "a") as log:
            log.write(f"\nno model: {why}\n")
    except FileNotFoundError as e:
        code = 127
        with open(log_path, "a") as log:
            log.write(f"\ncommand not found: {e}\n")
    except Exception as e:  # noqa: BLE001
        code = -1
        with open(log_path, "a") as log:
            log.write(f"\nexecutor error: {e}\n")
        if proc is not None and proc.poll() is None:
            RunHandle._kill(proc)   # never leave an orphan holding the GPU
        ctx.handle.unregister(nid)

    dur = time.time() - t0
    if ctx.handle.aborted:
        status = "aborted"
    else:
        status = "done" if (code == 0 and not timed_out) else "failed"
    detail: dict[str, Any] = {"cmd": cmd, "duration_s": round(dur, 1),
                              "sandboxed": sandboxed}
    if timed_out:
        detail["error"] = f"timeout after {node.timeout_min}m"
    elif why and status == "failed":
        detail["error"] = why
        ctx.emit({"type": "warn", "node": nid, "msg": why})
    detail |= ctx.meter.used(nid)
    ctx.db.set_energy(run_id, ctx.meter.used(), ctx.meter.peak_w)
    ctx.mark(nid, status=status, exit_code=code, duration_s=round(dur, 1))
    ctx.db.node_status(run_id, nid, status, exit_code=code,
                       log_path=str(log_path), detail=detail)
    ctx.emit({"type": "node_end", "node": nid, "status": status,
              "exit_code": code, "duration_s": round(dur, 1),
              "timeout": timed_out})
    if status == "done":
        try:
            _collect_produces(node, ctx.run_dir, ctx.emit)
        except Exception as e:  # noqa: BLE001
            ctx.emit({"type": "warn", "node": nid, "msg": f"artifact collection: {e}"})
    return status, code


def _run_level(nids: list[str], ctx: _Ctx) -> None:
    """Run one topo level — nodes sequentially (declared-branch forks may
    thread internally via _run_fork).

    A node failing with on_fail=stop aborts the run (in-flight siblings are
    reaped via the handle). on_fail=continue failures are absorbed.
    """
    results: dict[str, str] = {}

    def worker(nid: str) -> None:
        node = ctx.flow.nodes[nid]
        if node.kind == "fork" and node.branches:
            # declared branches: the fork itself expands into chain threads
            results[nid] = _run_fork(node, ctx)
        elif node.kind in ("fork", "join"):
            # edge-derived fork or join: a barrier/marker — its neighbors
            # are level nodes already; mark done instantly
            ctx.mark(nid, status="done")
            ctx.db.node_status(ctx.run_id, nid, "done")
            ctx.emit({"type": "node_end", "node": nid, "status": "done"})
            results[nid] = "done"
        else:
            status, _ = _exec_node(node, ctx)
            results[nid] = status
            if status == "failed" and node.on_fail == "stop" and not ctx.handle.aborted:
                ctx.run_failed = True
                ctx.handle.request_stop()  # stop = abort the run, reap siblings

    for nid in nids:
        if ctx.handle.aborted:
            ctx.mark(nid, status="skipped")
            ctx.db.node_status(ctx.run_id, nid, "skipped")
            ctx.emit({"type": "node_end", "node": nid, "status": "skipped"})
            results[nid] = "skipped"
            continue
        worker(nid)

    if ctx.handle.aborted:
        ctx.stop_reason = ctx.stop_reason or "aborted"
        return
    for nid, st in results.items():
        if st == "failed" and ctx.flow.nodes[nid].on_fail == "continue":
            ctx.emit({"type": "warn", "node": nid,
                      "msg": "failed but on_fail=continue — flow proceeds"})
        elif st == "failed":
            ctx.run_failed = True


def _run_fork(fork: Node, ctx: _Ctx) -> str:
    """Declared-branch fork. `parallel: true` runs the chains in threads —
    sibling chains share the box, so concurrent VRAM need = Σ branch peaks
    and a stop-failure aborts only its own chain. Otherwise chains run one
    at a time (serialized GPU). The fork fails if any chain aborted."""
    nid = fork.id
    ctx.mark(nid, status="running")
    ctx.db.node_status(ctx.run_id, nid, "running")
    chains = ctx.flow.resolve_branches(fork)
    need = vram.fork_need_gb(ctx.flow, nid, ctx.sizes, ctx.overhead)
    if need > 0:
        ctx.emit({"type": "log", "node": nid,
                  "line": f"fork needs ~{need:.1f} GB across {len(chains)} branches"})
    chain_aborted: dict[int, bool] = {}

    def skip(bid: str) -> None:
        ctx.mark(bid, status="skipped")
        ctx.db.node_status(ctx.run_id, bid, "skipped")
        ctx.emit({"type": "node_end", "node": bid, "status": "skipped"})

    def branch_worker(i: int, chain: list[str]) -> None:
        for bid in chain:
            if ctx.handle.aborted:
                skip(bid)
                continue
            status, _ = _exec_node(ctx.flow.nodes[bid], ctx)
            if status == "failed" and ctx.flow.nodes[bid].on_fail == "stop":
                chain_aborted[i] = True
                for rest in chain[chain.index(bid) + 1:]:
                    skip(rest)
                return
            if status == "aborted":
                chain_aborted[i] = True
                for rest in chain[chain.index(bid) + 1:]:
                    skip(rest)
                return

    if fork.parallel:
        # runtime gate: Σ branch peaks must fit what is actually free NOW —
        # the design-time validate_flow checked against the total budget
        free = vram.free_gb(ctx.ollama_url)
        ctx.emit({"type": "log", "node": nid,
                  "line": f"∥ parallel fork: {len(chains)} chains run concurrently"
                          + (f" (free VRAM ~{free:.1f} GB)" if free is not None
                             else " (free VRAM unknown — ungated)")})
        if free is not None and need > free:
            msg = (f"parallel fork '{nid}' needs ~{need:.1f} GB but only "
                   f"{free:.1f} GB free")
            ctx.emit({"type": "warn", "node": nid, "msg": msg})
            if ctx.flow.on_vram == "fail":
                for ch in chains:
                    for bid in ch:
                        skip(bid)
                ctx.mark(nid, status="failed")
                ctx.db.node_status(ctx.run_id, nid, "failed")
                ctx.emit({"type": "node_end", "node": nid, "status": "failed"})
                return "failed"
        threads = [threading.Thread(target=branch_worker, args=(i, ch),
                                    name=f"qflow-{ctx.run_id}-{nid}-{i}",
                                    daemon=True)
                   for i, ch in enumerate(chains)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    else:
        for i, ch in enumerate(chains):
            if ctx.handle.aborted:
                break
            branch_worker(i, ch)

    failed = any(chain_aborted.values())
    status = "failed" if failed and not ctx.handle.aborted else (
        "aborted" if ctx.handle.aborted else "done")
    ctx.mark(nid, status=status)
    ctx.db.node_status(ctx.run_id, nid, status)
    ctx.emit({"type": "node_end", "node": nid, "status": status})
    return status


STARTED = "started-server.json"    # in runs_dir: a model server some run has up


def spec_snapshot(flow: Flow) -> dict:
    return {
        "id": flow.id, "name": flow.name, "vram_gb": flow.vram_gb,
        "schedule": flow.schedule, "on_fail": flow.on_fail,
        "triggers": flow.triggers, "notify": flow.notify,
        "edges": [list(e) for e in flow.edges],
        "nodes": [
            {k: v for k, v in vars(n).items() if v not in ("", [], {}, None)}
            for n in flow.nodes.values()
        ],
    }


def run_flow(flow: Flow, db: DB, runs_dir: Path, conf_dir: Path,
             emit: Emit = lambda e: None, handle: RunHandle | None = None,
             ollama_url: str = "http://127.0.0.1:11434",
             overhead: float = vram.DEFAULT_OVERHEAD,
             run_id: str | None = None,
             trigger: dict | None = None, payload: dict | None = None,
             enqueued: bool = False, step: str | None = None,
             servers: Registry | None = None) -> dict[str, Any]:
    """Execute a flow to completion. Returns a run summary dict.

    `servers` are the model servers besides ollama that agents may name.

    `step` runs that one step and nothing else, with the files the steps
    before it left behind the last time they finished (see inputs.py).

    `enqueued=True` means the queue already created a pending row — the run
    flips it to running instead of inserting a fresh one.
    `trigger`/`payload` describe what launched the run — recorded in
    status.json, exposed to nodes as QFLOW_TRIGGER_* env + trigger.json.
    """
    run_id = run_id or secrets.token_hex(6)
    handle = handle or RunHandle(run_id)
    handle.run_id = run_id
    run_dir = runs_dir / run_id
    (run_dir / "logs").mkdir(parents=True, exist_ok=True)
    (run_dir / "artifacts").mkdir(parents=True, exist_ok=True)

    whole = flow
    if step:
        if step not in flow.nodes or flow.nodes[step].kind in ("fork", "join"):
            raise ValueError(f"'{step}' is not a step of {flow.id}")
        flow, trigger, payload = flow.only(step), {"kind": "step"}, {"step": step}
    trigger = trigger or {"kind": "manual"}
    if enqueued:
        db.start_run(run_id)
    else:
        db.add_run(run_id, flow.id, flow.name, spec_snapshot(flow),
                   trigger=trigger.get("kind", "manual"),
                   trigger_payload=json.dumps(payload or {}))
    sizes = vram.model_sizes(ollama_url) if any(
        n.kind == "agent" for n in flow.nodes.values()) else {}
    lane = Lane(servers or Registry(),
                [n.model for n in flow.nodes.values() if n.kind == "agent"], ollama_url,
                run_dir / "logs", runs_dir / STARTED, lambda: handle.aborted)
    meter = handle.meter = Meter().start()
    ctx = _Ctx(flow, db, run_id, run_dir, conf_dir, emit, handle, sizes,
               overhead, ollama_url, lane, meter)
    ctx.trigger = {"kind": trigger.get("kind", "manual"), **(payload or {})}
    if trigger.get("kind") != "manual":
        ctx.state["trigger"] = ctx.trigger
    ctx.trigger_env = {
        "QFLOW_TRIGGER_KIND": str(trigger.get("kind", "manual")),
    }
    for src_key, env_name in (("name", "QFLOW_TRIGGER_NAME"),
                              ("flow", "QFLOW_TRIGGER_FLOW"),
                              ("run_dir", "QFLOW_TRIGGER_RUN_DIR"),
                              ("upstream_run", "QFLOW_TRIGGER_RUN"),
                              ("hook", "QFLOW_TRIGGER_NAME")):
        val = (payload or {}).get(src_key) or trigger.get(src_key)
        if val and env_name not in ctx.trigger_env:
            ctx.trigger_env[env_name] = str(val)
    if payload and not step:
        (run_dir / "trigger.json").write_text(
            json.dumps({"trigger": trigger, "payload": payload}, indent=2))
        ctx.trigger_env["QFLOW_TRIGGER_JSON"] = str(run_dir / "trigger.json")
    _status_json(run_dir, ctx.state)
    emit({"type": "run_start", "run_id": run_id, "flow": flow.id, "step": step})

    def put_away() -> None:
        lane.close(lambda msg: emit({"type": "log", "node": "", "line": f"» {msg}"}))
        meter.stop()

    def finish(status: str, error: str | None = None) -> dict[str, Any]:
        put_away()
        ctx.state |= meter.used()
        db.set_energy(run_id, meter.used(), meter.peak_w)
        ctx.state["status"] = status
        if error:
            ctx.state["error"] = error
        ctx.state["finished"] = time.time()
        _status_json(run_dir, ctx.state)
        db.finish_run(run_id, status, error)
        emit({"type": "run_done", "run_id": run_id, "flow": flow.id,
              "status": status, "error": error, "step": step})
        return {"run_id": run_id, "status": status, "run_dir": str(run_dir),
                "error": error,
                "started": ctx.state.get("started"),
                "finished": ctx.state.get("finished")}

    def body() -> dict[str, Any]:
        if step:
            ctx.state["inputs"], missing = inputs.lend(whole, step, db, runs_dir, run_dir)
            ctx.state["missing"] = missing
            for nid in missing:
                emit({"type": "warn", "node": step,
                      "msg": f"no files from '{nid}': it hasn't finished a run yet"})
        try:
            levels = flow.levels()
        except ValueError as e:
            return finish("failed", str(e))

        # design-time VRAM gate
        vram_errors, vram_warns = vram.validate_flow(flow, sizes, overhead)
        for w in vram_warns:
            emit({"type": "warn", "node": "", "msg": w})
        if vram_errors:
            for e in vram_errors:
                emit({"type": "warn", "node": "", "msg": e})
            if flow.on_vram == "fail":
                return finish("failed", "; ".join(vram_errors))

        declared_members = flow.branch_nodes()
        for level in levels:
            if handle.aborted:
                break
            nids = [n for n in level if n not in declared_members]
            if not nids:
                continue
            # runtime free-space check when the level is actually concurrent
            agent_fps = [vram.node_footprint_gb(flow.nodes[n].model, sizes, overhead) or 0.0
                         for n in nids if flow.nodes[n].kind == "agent" and flow.nodes[n].model]
            if len(nids) > 1 and agent_fps:
                free = vram.free_gb(ollama_url)
                need = sum(agent_fps)
                if free is not None and need > free:
                    msg = (f"level {nids} needs ~{need:.1f} GB but only {free:.1f} GB free")
                    emit({"type": "warn", "node": "", "msg": msg})
                    if flow.on_vram == "fail":
                        return finish("failed", msg)
            _run_level(nids, ctx)
            if ctx.run_failed or handle.aborted:
                break

        if ctx.run_failed:
            return finish("failed", "a node failed (on_fail=stop)")
        if handle.aborted:
            return finish("aborted", "stopped by kill-switch")
        return finish("completed")

    try:
        return body()
    finally:
        put_away()          # also when the engine itself broke

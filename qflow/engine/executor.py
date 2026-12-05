"""Flow executor — milestone 1: sequential script/agent nodes.

Walks the flow's topological levels; M1 requires a linear chain (a fork
or a level with >1 node fails loudly — parallel execution lands in M2).

Per node: subprocess in its workdir, output teed to runs/<id>/logs/<node>.log
+ the caller's stream, own process group so timeout/kill reaps the tree,
declared `produces` files collected into runs/<id>/artifacts/<node>/.

No sandboxing yet (M2) — nodes run with the user's privileges and env,
exactly like their bash run.sh scripts do today.
"""
from __future__ import annotations

import json
import os
import secrets
import shlex
import shutil
import signal
import subprocess
import tomllib
import time
from pathlib import Path
from typing import Any, Callable

from ..db import DB
from ..spec import Flow, Node

Emit = Callable[[dict], None]

_ENV_KEEP = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM",
             "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "SHELL",
             "SSH_AUTH_SOCK")


def _load_secrets(conf_dir: Path) -> dict[str, str]:
    f = conf_dir / "secrets.toml"
    if not f.exists():
        return {}
    try:
        raw = tomllib.loads(f.read_text())
    except tomllib.TOMLDecodeError:
        return {}
    return {k: str(v) for k, v in raw.items() if isinstance(v, (str, int, float))}


def _node_cmd(node: Node) -> list[str]:
    if node.kind == "script":
        return ["bash", "-c", node.run]
    if node.kind == "agent":
        cmd = ["opencode", "run", "--auto"]
        if node.agent:
            cmd += ["--agent", node.agent]
        if node.model:
            cmd += ["--model", node.model]
        prompt = node.prompt or "Run your full cycle according to your instructions."
        return cmd + [prompt]
    raise ValueError(f"node kind '{node.kind}' is not executable (M1: script/agent only)")


def _node_env(node: Node, run_dir: Path, run_id: str, sec: dict[str, str]) -> dict[str, str]:
    env = {k: os.environ[k] for k in _ENV_KEEP if k in os.environ}
    env.update({
        "QFLOW_RUN_ID": run_id,
        "QFLOW_RUN_DIR": str(run_dir),
        "QFLOW_ARTIFACTS": str(run_dir / "artifacts" / node.id),
        "QFLOW_NODE_ID": node.id,
    })
    for name in node.sandbox.get("env", []) or []:
        if name in sec:
            env[name] = sec[name]
        elif name in os.environ:
            env[name] = os.environ[name]
    return env


def _collect_produces(node: Node, run_dir: Path, emit: Emit) -> None:
    """Copy declared `produces` paths into the run artifacts dir."""
    dest = run_dir / "artifacts" / node.id
    for rel in node.produces:
        src = Path(os.path.expandvars(rel).replace("$QFLOW_RUN_DIR", str(run_dir))
                   .replace("$QFLOW_ARTIFACTS", str(run_dir / "artifacts" / node.id))).expanduser()
        if not src.is_absolute() and node.workdir:
            src = Path(node.workdir) / rel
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


def run_flow(flow: Flow, db: DB, runs_dir: Path, conf_dir: Path,
             emit: Emit = lambda e: None) -> dict[str, Any]:
    """Execute a flow to completion. Returns a run summary dict."""
    run_id = secrets.token_hex(6)
    run_dir = runs_dir / run_id
    (run_dir / "logs").mkdir(parents=True, exist_ok=True)
    (run_dir / "artifacts").mkdir(parents=True, exist_ok=True)

    spec_json = json.loads(json.dumps(_spec_snapshot(flow), default=str))
    db.add_run(run_id, flow.id, flow.name, spec_json)
    state: dict[str, Any] = {
        "run_id": run_id, "flow_id": flow.id, "status": "running",
        "nodes": {}, "started": time.time(),
    }
    _status_json(run_dir, state)
    emit({"type": "run_start", "run_id": run_id, "flow": flow.id})

    # M1 gate: linear chains only
    try:
        levels = flow.levels()
    except ValueError as e:
        db.finish_run(run_id, "failed", str(e))
        emit({"type": "run_done", "run_id": run_id, "status": "failed", "error": str(e)})
        return {"run_id": run_id, "status": "failed", "error": str(e)}
    forks = [n.id for n in flow.nodes.values() if n.kind in ("fork", "join")]
    wide = [lv for lv in levels if len(lv) > 1]
    if forks or wide:
        err = ("flow has parallel structure (fork/join or multi-node levels) — "
               "milestone 1 executes linear chains only; parallel lands in M2")
        state["status"] = "failed"
        state["error"] = err
        _status_json(run_dir, state)
        db.finish_run(run_id, "failed", err)
        emit({"type": "run_done", "run_id": run_id, "status": "failed", "error": err})
        return {"run_id": run_id, "status": "failed", "error": err}

    order = [n for lv in levels for n in lv]
    sec = _load_secrets(conf_dir)
    failed = False

    for nid in order:
        node = flow.nodes[nid]
        log_path = run_dir / "logs" / f"{nid}.log"
        state["nodes"][nid] = {"status": "running", "log": str(log_path)}
        _status_json(run_dir, state)
        db.node_status(run_id, nid, "running", log_path=str(log_path))
        emit({"type": "node_start", "node": nid, "kind": node.kind})

        cmd = _node_cmd(node)
        cwd = node.workdir or os.getcwd()
        env = _node_env(node, run_dir, run_id, sec)
        t0 = time.time()
        code = -1
        timed_out = False
        try:
            with open(log_path, "w") as log:
                log.write(f"$ {' '.join(shlex.quote(c) for c in cmd)}\n")
                log.write(f"# cwd={cwd} timeout={node.timeout_min}m\n\n")
                log.flush()
                proc = subprocess.Popen(
                    cmd, cwd=cwd, env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1, start_new_session=True,
                )
                assert proc.stdout is not None
                deadline = t0 + node.timeout_min * 60
                for line in proc.stdout:
                    log.write(line)
                    log.flush()
                    emit({"type": "log", "node": nid, "line": line.rstrip("\n")})
                # poll for exit with deadline
                while True:
                    code = proc.poll()
                    if code is not None or time.time() > deadline:
                        break
                    time.sleep(0.1)
                if code is None:
                    timed_out = True
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                        proc.wait(timeout=10)
                    except Exception:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
                    code = proc.returncode
        except FileNotFoundError as e:
            code = 127
            with open(log_path, "a") as log:
                log.write(f"\ncommand not found: {e}\n")
        except Exception as e:  # noqa: BLE001 — record and mark failed
            code = -1
            with open(log_path, "a") as log:
                log.write(f"\nexecutor error: {e}\n")

        dur = time.time() - t0
        ok = code == 0 and not timed_out
        status = "done" if ok else "failed"
        detail: dict[str, Any] = {"cmd": cmd, "duration_s": round(dur, 1)}
        if timed_out:
            detail["error"] = f"timeout after {node.timeout_min}m"
        state["nodes"][nid].update(status=status, exit_code=code,
                                   duration_s=round(dur, 1))
        _status_json(run_dir, state)
        db.node_status(run_id, nid, status, exit_code=code,
                       log_path=str(log_path), detail=detail)
        emit({"type": "node_end", "node": nid, "status": status,
              "exit_code": code, "duration_s": round(dur, 1),
              "timeout": timed_out})

        if ok:
            try:
                _collect_produces(node, run_dir, emit)
            except Exception as e:  # noqa: BLE001
                emit({"type": "warn", "node": nid, "msg": f"artifact collection: {e}"})
        else:
            if node.on_fail == "continue":
                emit({"type": "warn", "node": nid,
                      "msg": "failed but on_fail=continue — flow proceeds"})
            else:
                failed = True
                for rest in order[order.index(nid) + 1:]:
                    state["nodes"].setdefault(rest, {})["status"] = "skipped"
                    db.node_status(run_id, rest, "skipped")
                    emit({"type": "node_end", "node": rest, "status": "skipped"})
                break

    final = "failed" if failed else "completed"
    state["status"] = final
    state["finished"] = time.time()
    _status_json(run_dir, state)
    db.finish_run(run_id, final)
    emit({"type": "run_done", "run_id": run_id, "status": final})
    return {"run_id": run_id, "status": final, "run_dir": str(run_dir)}


def _spec_snapshot(flow: Flow) -> dict:
    return {
        "id": flow.id,
        "name": flow.name,
        "vram_gb": flow.vram_gb,
        "schedule": flow.schedule,
        "on_fail": flow.on_fail,
        "edges": [list(e) for e in flow.edges],
        "nodes": [
            {k: v for k, v in vars(n).items() if v not in ("", [], {}, None)}
            for n in flow.nodes.values()
        ],
    }

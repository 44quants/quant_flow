"""QuantFlow server — REST + SSE + static canvas UI.

qflow serve → http://127.0.0.1:8400

Endpoints cover: flows CRUD + validate + run, run history/logs/stop,
SSE event stream, ollama models + pull, VRAM state, schedules, and a
machine-readable /api/agent manifest (QuantSieve pattern).
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__, spec
from .config import Config
from .db import DB
from .engine.executor import RunHandle, run_flow
from .engine import vram
from .engine.scheduler import Scheduler
from . import sysmon
from .engine.sandbox import available as sandbox_available

WEB = Path(__file__).parent / "web"


class FlowBody(BaseModel):
    yaml: str | None = None
    flow: dict | None = None  # canvas posts the spec object; we serialize to YAML


class PullBody(BaseModel):
    name: str


class Bus:
    """SSE fan-out — executor threads publish, async subscribers consume."""

    def __init__(self) -> None:
        self._subs: list[asyncio.Queue] = []
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def publish(self, ev: dict) -> None:
        if self._loop:
            for q in list(self._subs):
                self._loop.call_soon_threadsafe(q.put_nowait, ev)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._subs.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._subs:
            self._subs.remove(q)


class RunManager:
    """Runs flow executions in daemon threads; tracks handles for stop."""

    def __init__(self, cfg: Config, db: DB, bus: Bus):
        self.cfg, self.db, self.bus = cfg, db, bus
        self.handles: dict[str, RunHandle] = {}
        self._flow_of: dict[str, str] = {}  # run_id -> flow_id (for overlap checks)

    def launch(self, flow: spec.Flow) -> str | None:
        if self.any_running(flow.id):
            return None  # same-flow runs serialize — engine-level lock
        run_id = secrets.token_hex(6)
        handle = RunHandle(run_id)
        self.handles[run_id] = handle
        self._flow_of[run_id] = flow.id

        def worker() -> None:
            try:
                run_flow(flow, self.db, self.cfg.runs_dir, self.cfg.conf_dir,
                         emit=self.bus.publish, handle=handle,
                         ollama_url=self.cfg.ollama_url,
                         overhead=self.cfg.vram_overhead,
                         run_id=run_id)
            finally:
                self.handles.pop(run_id, None)
                self._flow_of.pop(run_id, None)

        threading.Thread(target=worker, daemon=True).start()
        return run_id

    def any_running(self, flow_id: str) -> bool:
        return flow_id in self._flow_of.values()

    def stop(self, run_id: str) -> bool:
        h = self.handles.get(run_id)
        if not h:
            return False
        h.request_stop()
        return True

    def active(self) -> list[str]:
        return list(self.handles)


def _flow_summary(path: Path) -> dict[str, Any]:
    r = spec.load(path)
    if not r.flow:
        return {"file": path.name, "errors": r.errors}
    f = r.flow
    return {
        "id": f.id, "name": f.name, "file": path.name,
        "n_nodes": len(f.nodes), "schedule": f.schedule or None,
        "vram_gb": f.vram_gb, "errors": r.errors, "warnings": r.warnings,
        "kinds": sorted({n.kind for n in f.nodes.values()}),
    }


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="QuantFlow", version=__version__)
    db = DB(cfg.db_path)
    bus = Bus()
    mgr = RunManager(cfg, db, bus)
    sched = Scheduler(cfg.flows_dir, mgr.launch, bus.publish, mgr.any_running)
    state = {"scheduler": sched}

    @app.on_event("startup")
    async def _start() -> None:
        bus.bind(asyncio.get_running_loop())
        sched.start()

    @app.on_event("shutdown")
    async def _stop() -> None:
        sched.stop()
        # reap in-flight runs — otherwise SIGTERM leaves executor threads
        # (and their bwrap/opencode children) as zombies burning GPU
        for handle in list(mgr.handles.values()):
            handle.request_stop()

    # ------------------------------------------------------------ flows

    def _all_flows() -> list[dict]:
        return [_flow_summary(f)
                for f in sorted(cfg.flows_dir.glob("*.y*ml"))] \
            if cfg.flows_dir.is_dir() else []

    def _find_flow(fid: str) -> Path | None:
        return spec.find_flow(fid, cfg.flows_dir)

    _MAX_SPEC = 512 * 1024  # flow specs are small; refuse blobs (memory bomb guard)

    def _http_flow_ok(fid: str) -> bool:
        # HTTP ids are pure slugs — find_flow also accepts fs paths (CLI use),
        # which must not be reachable through the API.
        return bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", fid))

    @app.get("/api/flows")
    def flows() -> dict:
        return {"flows": _all_flows()}

    @app.get("/api/flows/{fid}")
    def flow_detail(fid: str):
        if not _http_flow_ok(fid):
            return JSONResponse({"error": "invalid flow id"}, 400)
        p = _find_flow(fid)
        if not p:
            return JSONResponse({"error": "flow not found"}, 404)
        r = spec.load(p)
        out = {"file": p.name, "yaml": p.read_text(),
               "errors": r.errors, "warnings": r.warnings}
        if r.flow:
            f = r.flow
            out["flow"] = {
                "id": f.id, "name": f.name, "vram_gb": f.vram_gb,
                "schedule": f.schedule, "on_fail": f.on_fail, "on_vram": f.on_vram,
                "description": f.description,
                "layout": f.layout or None,
                "edges": [list(e) for e in f.edges],
                "nodes": [
                    {k: v for k, v in vars(n).items() if v not in ("", [], {}, None)}
                    for n in f.nodes.values()],
            }
        return out

    @app.put("/api/flows/{fid}")
    def flow_save(fid: str, body: FlowBody):
        import yaml as _yaml
        if not _http_flow_ok(fid):
            return JSONResponse({"error": "invalid flow id"}, 400)
        if body.flow is not None:
            text = _yaml.safe_dump(body.flow, sort_keys=False, allow_unicode=True)
        elif body.yaml:
            text = body.yaml
        else:
            return JSONResponse({"error": "send {yaml} or {flow}"}, 400)
        if len(text) > _MAX_SPEC:
            return JSONResponse({"error": "spec too large"}, 413)
        tmp = cfg.flows_dir / f".{fid}.tmp.yaml"
        cfg.flows_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text)
        r = spec.load(tmp)
        if not r.ok:
            tmp.unlink(missing_ok=True)
            return JSONResponse({"ok": False, "errors": r.errors,
                                 "warnings": r.warnings}, 422)
        assert r.flow
        target = cfg.flows_dir / f"{r.flow.id}.yaml"
        tmp.replace(target)
        return {"ok": True, "flow": r.flow.id, "warnings": r.warnings}

    @app.delete("/api/flows/{fid}")
    def flow_delete(fid: str):
        if not _http_flow_ok(fid):
            return JSONResponse({"error": "invalid flow id"}, 400)
        for f in cfg.flows_dir.glob("*.y*ml"):
            r = spec.load(f)
            if r.flow and r.flow.id == fid:
                f.unlink()
                return {"ok": True}
        return JSONResponse({"error": "flow not found"}, 404)

    @app.post("/api/flows/validate")
    def flow_validate(body: FlowBody):
        import yaml as _yaml
        text = (_yaml.safe_dump(body.flow, sort_keys=False, allow_unicode=True)
                if body.flow is not None else (body.yaml or ""))
        if len(text) > _MAX_SPEC:
            return JSONResponse({"error": "spec too large"}, 413)
        tmp = cfg.flows_dir / ".validate-tmp.yaml"
        cfg.flows_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text)
        r = spec.load(tmp)
        tmp.unlink(missing_ok=True)
        return {"ok": r.ok, "errors": r.errors, "warnings": r.warnings}

    @app.post("/api/flows/{fid}/run")
    def flow_run(fid: str):
        if not _http_flow_ok(fid):
            return JSONResponse({"error": "invalid flow id"}, 400)
        p = _find_flow(fid)
        if not p:
            return JSONResponse({"error": "flow not found"}, 404)
        r = spec.load(p)
        if not r.ok or not r.flow:
            return JSONResponse({"ok": False, "errors": r.errors}, 422)
        rid = mgr.launch(r.flow)
        if rid is None:
            return JSONResponse({"error": "flow already running"}, 409)
        return {"ok": True, "run_id": rid}

    # ------------------------------------------------------------ runs

    @app.get("/api/runs")
    def runs(limit: int = 50) -> dict:
        limit = max(1, min(limit, 500))
        return {"runs": db.list_runs(limit), "active": mgr.active()}

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str):
        run = db.get_run(run_id)
        if not run:
            return JSONResponse({"error": "run not found"}, 404)
        out = {"run": run, "nodes": db.run_nodes(run_id),
               "active": run_id in mgr.handles}
        sj = cfg.runs_dir / run_id / "status.json"
        if sj.exists():
            out["status"] = json.loads(sj.read_text())
        return out

    @app.post("/api/runs/{run_id}/stop")
    def run_stop(run_id: str):
        return {"ok": mgr.stop(run_id)}

    @app.get("/api/runs/{run_id}/logs/{node_id}")
    def run_log(run_id: str, node_id: str, offset: int = 0):
        if not (re.fullmatch(r"[a-zA-Z0-9_-]+", run_id)
                and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", node_id)):
            return JSONResponse({"error": "invalid run/node id"}, 400)
        offset = max(0, offset)
        p = cfg.runs_dir / run_id / "logs" / f"{node_id}.log"
        if not p.exists():
            return JSONResponse({"error": "no such log"}, 404)
        text = p.read_text()
        lines = text.splitlines()
        out = {"lines": lines[offset:], "total": len(lines)}
        if not offset:
            out["log"] = text  # full-text form for one-shot fetches
        return out

    # ------------------------------------------------------------ SSE

    @app.get("/api/events")
    async def events(request: Request):
        q = bus.subscribe()

        async def gen():
            try:
                while True:
                    ev = await q.get()
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
            except asyncio.CancelledError:
                pass
            finally:
                bus.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream")

    # ------------------------------------------------------------ models / vram

    @app.get("/api/models")
    def models() -> dict:
        try:
            r = httpx.get(f"{cfg.ollama_url}/api/tags", timeout=10)
            r.raise_for_status()
            ms = r.json().get("models", [])
        except Exception as e:
            return JSONResponse({"error": f"ollama unreachable: {e}"}, 502)
        return {"models": [
            {"name": m["name"], "size_gb": round(m["size"] / 1024**3, 1),
             "footprint_gb": round(m["size"] / 1024**3 * cfg.vram_overhead, 1),
             "family": (m.get("details") or {}).get("family", ""),
             "parameter_size": (m.get("details") or {}).get("parameter_size", ""),
             "quant": (m.get("details") or {}).get("quantization_level", "")}
            for m in ms]}

    pulls: dict[str, dict] = {}
    _pull_lock = threading.Lock()

    @app.get("/api/models/pulls")
    def model_pulls():
        with _pull_lock:
            return {"pulls": {k: dict(v) for k, v in pulls.items()}}

    @app.post("/api/models/pull")
    def model_pull(body: PullBody):
        name = body.name.strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*", name):
            return JSONResponse({"error": "invalid model name"}, 400)
        with _pull_lock:
            if name in pulls and pulls[name].get("active"):
                return {"ok": True, "pulling": name, "already": True}
            pulls[name] = {"active": True, "status": "starting", "pct": 0.0}

        def worker() -> None:
            try:
                with httpx.stream("POST", f"{cfg.ollama_url}/api/pull",
                                  json={"name": name}, timeout=None) as r:
                    if r.status_code != 200:
                        raise RuntimeError(f"ollama: HTTP {r.status_code}")
                    for line in r.iter_lines():
                        if not line:
                            continue
                        try:
                            d = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        status = d.get("status", "")
                        tot, comp = d.get("total") or 0, d.get("completed") or 0
                        pct = round(100 * comp / tot, 1) if tot else 0.0
                        with _pull_lock:
                            pulls[name].update(status=status, pct=pct)
                        bus.publish({"type": "pull", "model": name,
                                     "status": status, "pct": pct})
                        if "error" in d:
                            raise RuntimeError(str(d["error"]))
                        if status == "success":
                            break
            except Exception as e:
                with _pull_lock:
                    pulls[name].update(status=f"error: {e}", active=False)
                bus.publish({"type": "pull", "model": name,
                             "status": f"error: {e}"})
                return
            with _pull_lock:
                pulls[name].update(status="success", pct=100.0, active=False)
            bus.publish({"type": "pull", "model": name,
                         "status": "success", "pct": 100.0})
        threading.Thread(target=worker, daemon=True).start()
        return {"ok": True, "pulling": name}

    # ollama.com registry — scraped + cached, powers pull-box autocomplete
    _reg_models: list[str] | None = None
    _reg_models_at = 0.0
    _reg_tags: dict[str, tuple[float, list[str]]] = {}
    _reg_lock = threading.Lock()
    REG_TTL = 3600.0

    @app.get("/api/registry/models")
    def registry_models() -> dict:
        nonlocal _reg_models, _reg_models_at
        with _reg_lock:
            if _reg_models is None or time.time() - _reg_models_at > REG_TTL:
                try:
                    r = httpx.get("https://ollama.com/library", timeout=15)
                    r.raise_for_status()
                    _reg_models = sorted(set(re.findall(
                        r'href="/library/([a-z0-9][a-z0-9._-]*)"', r.text)))
                    _reg_models_at = time.time()
                except Exception as e:
                    if _reg_models is None:
                        return JSONResponse({"error": f"registry unreachable: {e}"}, 502)
        return {"models": _reg_models}

    @app.get("/api/registry/tags/{model}")
    def registry_tags(model: str) -> dict:
        with _reg_lock:
            hit = _reg_tags.get(model)
            if hit and time.time() - hit[0] < REG_TTL:
                return {"tags": hit[1]}
        try:
            r = httpx.get(f"https://ollama.com/library/{model}/tags", timeout=15)
            r.raise_for_status()
            tags = list(dict.fromkeys(re.findall(
                rf'/library/{re.escape(model)}:([a-zA-Z0-9][a-zA-Z0-9._-]*)', r.text)))
        except Exception as e:
            return JSONResponse({"error": f"registry unreachable: {e}"}, 502)
        with _reg_lock:
            _reg_tags[model] = (time.time(), tags)
        return {"tags": tags}

    @app.get("/api/sys")
    def sys_state():
        return sysmon.sample(cfg.ollama_url)

    @app.get("/api/vram")
    def vram_state() -> dict:
        total = vram.detect_total_gb()
        free = vram.free_gb(cfg.ollama_url)
        return {"total_gb": total, "free_gb": free,
                "used_real_gb": vram.detect_used_gb(),
                "overhead": cfg.vram_overhead,
                "sandbox": sandbox_available()}

    # ------------------------------------------------------------ schedules

    @app.get("/api/schedules")
    def schedules() -> dict:
        return {"schedules": sched.table()}

    # ------------------------------------------------------------ agent manifest

    @app.get("/api/agent")
    def agent_manifest() -> dict:
        return {
            "name": "QuantFlow", "version": __version__,
            "concept": "flows = UML activity diagrams in YAML; nodes = agent (opencode) | script | fork | join; runs are parallel-capable, sandboxed, VRAM-checked",
            "endpoints": [
                "GET /api/flows · GET/PUT/DELETE /api/flows/<id> · POST /api/flows/validate {yaml}",
                "POST /api/flows/<id>/run — background; events stream on GET /api/events (SSE)",
                "GET /api/runs · GET /api/runs/<id> · POST /api/runs/<id>/stop",
                "GET /api/runs/<id>/logs/<node>",
                "GET /api/models · POST /api/models/pull {name} · GET /api/vram",
                "GET /api/schedules — cron flows + next_fire",
            ],
            "spec": "see flows/*.yaml — nodes: {id, kind: script|agent|fork|join, run, workdir, agent, model, prompt, produces, timeout_min, on_fail, sandbox{net,write,tools,env,open}}; fork needs branches:[[ids]…] or edges fanning out; edges: [[from,to]]; virtual: start, end",
            "conventions": [
                "workspace: $QFLOW_RUN_DIR, $QFLOW_ARTIFACTS, QFLOW_NODE_ID env",
                "sandbox default: ro fs (workdir+run dir rw), net none (agents: full), clean env",
                "VRAM: flow vram_gb vs nvidia-smi total; forks need Σbranch peaks <= budget",
                "on_fail: stop aborts run; continue absorbs; kill-switch POST /api/runs/<id>/stop",
            ],
            "cli_equivalents": "qflow validate/run/list/runs/serve/export/doctor",
        }

    # ------------------------------------------------------------ static UI

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html")

    if WEB.is_dir():
        app.mount("/static", StaticFiles(directory=WEB), name="static")

    return app


def serve(cfg: Config) -> None:
    cfg.flows_dir.mkdir(parents=True, exist_ok=True)
    cfg.runs_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(cfg)
    print(f"QuantFlow → http://127.0.0.1:{cfg.port}")
    # open SSE connections hold the shutdown otherwise → zombie daemon
    uvicorn.run(app, host="127.0.0.1", port=cfg.port, log_level="warning",
                timeout_graceful_shutdown=3)

"""QuantFlow server — REST + SSE + static canvas UI.

qflow serve → http://127.0.0.1:8400

The daemon owns everything: the run queue (single lane — runs serialize),
the trigger engine (cron/file/flow-event/webhook), notifications, secrets
and the API+UI. Every endpoint needs the auth token (Bearer or qflow_token
cookie) except the login page, /api/health, /api/login, static assets and
/api/hooks (per-hook keys instead). `qflow token` prints it.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import queue
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import (
    FileResponse, JSONResponse, RedirectResponse, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__, spec
from .config import Config, ensure_token
from .db import DB
from .engine.executor import RunHandle, run_flow, spec_snapshot
from .engine import notify, triggers as trigmod, vram
from . import sysmon
from .engine.sandbox import available as sandbox_available

WEB = Path(__file__).parent / "web"

MAX_PENDING = 64  # queued-run backstop — a runaway trigger can't fill memory


class FlowBody(BaseModel):
    yaml: str | None = None
    flow: dict | None = None  # canvas posts the spec object; we serialize to YAML


class PullBody(BaseModel):
    name: str


class OrderBody(BaseModel):
    order: list[str]


class LoginBody(BaseModel):
    token: str


class SecretBody(BaseModel):
    name: str
    value: str


class FireBody(BaseModel):
    flow: str
    idx: int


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

    SHUTDOWN: dict = {"type": "__shutdown__"}

    def close(self) -> None:
        """Wake SSE subscribers so their request tasks end on shutdown."""
        for q in list(self._subs):
            try:
                q.put_nowait(self.SHUTDOWN)
            except asyncio.QueueFull:
                pass


class RunQueue:
    """Single-lane FIFO run queue — the GPU is serial, so runs are serial.

    Every launch path (UI, API, cron, file-watch, flow-event, webhook) calls
    enqueue() and gets a run_id immediately; the row is created as `pending`
    and one dispatcher thread runs them one at a time. Non-manual triggers
    dedup: if the flow is already pending/running, the fire merges instead
    of stacking another run.
    """

    def __init__(self, cfg: Config, db: DB, bus: Bus):
        self.cfg, self.db, self.bus = cfg, db, bus
        self.on_event = lambda ev: None   # wired to the trigger engine later
        self._q: queue.Queue[str] = queue.Queue()
        self._pending: dict[str, tuple[spec.Flow, dict, dict]] = {}
        self._order: list[str] = []       # FIFO — pending run_ids
        self.handles: dict[str, RunHandle] = {}   # running only
        self._flow_of: dict[str, str] = {}
        self._lock = threading.Lock()
        threading.Thread(target=self._dispatch, daemon=True).start()

    # ------------------------------------------------------------ state

    def _busy(self, flow_id: str) -> bool:
        return (flow_id in self._flow_of.values()
                or any(fl.id == flow_id for fl, _, _ in self._pending.values()))

    def is_busy(self, flow_id: str) -> bool:
        with self._lock:
            return self._busy(flow_id)

    def active(self) -> list[str]:
        return list(self.handles)

    def pending(self) -> list[dict]:
        with self._lock:
            out = []
            for i, rid in enumerate(self._order):
                fl, trig, _ = self._pending[rid]
                out.append({"run_id": rid, "flow_id": fl.id, "position": i + 1,
                            "trigger": trig.get("kind", "manual")})
            return out

    def _queue_ev(self) -> None:
        self.bus.publish({"type": "queue",
                          "pending": [p["run_id"] for p in self.pending()]})

    # ------------------------------------------------------------ enqueue

    def enqueue(self, flow: spec.Flow, trigger: dict | None = None,
                payload: dict | None = None) -> dict:
        trigger = trigger or {"kind": "manual"}
        kind = trigger.get("kind", "manual")
        with self._lock:
            if kind != "manual" and self._busy(flow.id):
                return {"deduped": True}
            if len(self._pending) >= MAX_PENDING:
                return {"error": f"queue full ({MAX_PENDING} pending)"}
            run_id = secrets.token_hex(6)
            self.db.add_run(run_id, flow.id, flow.name, spec_snapshot(flow),
                            status="pending", trigger=kind,
                            trigger_payload=json.dumps(payload or {}))
            self._pending[run_id] = (flow, trigger, payload or {})
            self._order.append(run_id)
            pos = len(self._order)
        self._q.put(run_id)
        self._queue_ev()
        return {"run_id": run_id, "position": pos}

    def restore(self) -> None:
        """Re-queue pending rows after a daemon restart."""
        for row in self.db.list_pending():
            p = spec.find_flow(row["flow_id"], self.cfg.flows_dir)
            r = spec.load(p) if p else None
            if not (r and r.flow):
                self.db.finish_run(row["id"], "cancelled",
                                   "flow missing/invalid on daemon restart")
                continue
            try:
                payload = json.loads(row.get("trigger_payload") or "{}")
            except json.JSONDecodeError:
                payload = {}
            with self._lock:
                self._pending[row["id"]] = (
                    r.flow, {"kind": row.get("trigger") or "manual"}, payload)
                self._order.append(row["id"])
            self._q.put(row["id"])
        self._queue_ev()

    # ------------------------------------------------------------ dispatch

    def _dispatch(self) -> None:
        while True:
            run_id = self._q.get()
            with self._lock:
                item = self._pending.pop(run_id, None)
                if run_id in self._order:
                    self._order.remove(run_id)
            if item is None:
                continue  # cancelled while queued
            flow, trigger, payload = item
            handle = RunHandle(run_id)
            with self._lock:
                self.handles[run_id] = handle
                self._flow_of[run_id] = flow.id

            def emit(ev: dict) -> None:
                # tag every run-scoped event — run views filter on run_id,
                # without it a pending run's view absorbs other runs' node
                # events (states, log focus, "watching" header)
                self.bus.publish({"run_id": run_id, **ev})
                try:
                    self.on_event(ev)
                except Exception:
                    pass

            try:
                res = run_flow(flow, self.db, self.cfg.runs_dir, self.cfg.conf_dir,
                               emit=emit, handle=handle,
                               ollama_url=self.cfg.ollama_url,
                               overhead=self.cfg.vram_overhead,
                               run_id=run_id, trigger=trigger, payload=payload,
                               enqueued=True)
                notify.run_done(flow, res, self.cfg.conf_dir, emit)
            finally:
                with self._lock:
                    self.handles.pop(run_id, None)
                    self._flow_of.pop(run_id, None)
                self._queue_ev()

    # ------------------------------------------------------------ control

    def stop(self, run_id: str) -> bool:
        h = self.handles.get(run_id)
        if not h:
            return False
        h.request_stop()
        return True

    def cancel(self, run_id: str) -> bool:
        """Remove a still-pending run from the queue."""
        with self._lock:
            if run_id not in self._pending:
                return False
            self._pending.pop(run_id, None)
            if run_id in self._order:
                self._order.remove(run_id)
            self.db.finish_run(run_id, "cancelled", "cancelled while queued")
        self._queue_ev()
        return True


def _safety_flags(f: spec.Flow) -> list[str]:
    """Risk badges for the UI: a flow that can both touch secrets and reach
    the network is an exfiltration vector — make it visible, not hidden."""
    has_net = has_env = has_open = has_par = False
    for n in f.nodes.values():
        sb = n.sandbox or {}
        if sb.get("net") == "full" or (n.kind == "agent" and "net" not in sb):
            has_net = True
        if sb.get("env"):
            has_env = True
        if sb.get("open"):
            has_open = True
        if n.kind == "fork" and n.parallel:
            has_par = True
    out = []
    if has_par:
        out.append("∥ parallel")
    if has_open:
        out.append("open")
    if has_env and has_net:
        out.append("secrets+net")
    else:
        if has_net:
            out.append("net")
        if has_env:
            out.append("env")
    return out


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
        "triggers": [{"kind": t["kind"], "summary": trigmod.summarize(t),
                      "enabled": t.get("enabled", True)}
                     for t in f.triggers],
        "notify": bool(f.notify.get("channels")),
        "safety": _safety_flags(f),
    }


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="QuantFlow", version=__version__)
    db = DB(cfg.db_path)
    bus = Bus()
    app.state.bus = bus
    q = RunQueue(cfg, db, bus)
    engine = trigmod.TriggerEngine(cfg.flows_dir, q.enqueue, bus.publish,
                                   cfg.conf_dir, cfg.runs_dir)
    q.on_event = engine.on_event
    token_file = cfg.conf_dir / "token"
    _token_cache = {"val": ensure_token(cfg.conf_dir), "mtime": -1}

    def current_token() -> str:
        # Re-read only when the file changed — `qflow token --rotate`
        # applies to a running daemon on the next request.
        try:
            mtime = token_file.stat().st_mtime_ns
        except FileNotFoundError:
            mtime = -1
        if mtime != _token_cache["mtime"]:
            _token_cache.update(val=ensure_token(cfg.conf_dir), mtime=mtime)
        return _token_cache["val"]

    # ------------------------------------------------------------ auth
    # Token auth + host/origin guards. Localhost-only doesn't stop drive-by
    # browser POSTs to 127.0.0.1 — the token does; the Host/Origin checks
    # stop DNS-rebinding and cross-site form posts before that.
    OPEN_PATHS = {"/login", "/api/health", "/api/login", "/favicon.ico"}
    LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

    @app.middleware("http")
    async def auth(req: Request, call_next):
        path = req.url.path
        host = (req.headers.get("host") or "").rsplit(":", 1)[0].strip("[]")
        if host not in LOCAL_HOSTS:
            return JSONResponse({"detail": "forbidden host"}, 403)
        if req.method in ("POST", "PUT", "DELETE", "PATCH"):
            origin = req.headers.get("origin")
            if origin is not None:
                oh = (origin.split("://", 1)[-1]
                      .rsplit(":", 1)[0].strip("[]"))
                if oh not in LOCAL_HOSTS:
                    return JSONResponse({"detail": "forbidden origin"}, 403)
        if (path in OPEN_PATHS or path.startswith("/static/")
                or path.startswith("/api/hooks/")):
            return await call_next(req)
        tok = ((req.headers.get("authorization") or "")
               .removeprefix("Bearer ").strip()
               or req.cookies.get("qflow_token")
               or req.query_params.get("token"))
        if not tok or not hmac.compare_digest(tok, current_token()):
            if path.startswith("/api/") or req.method != "GET":
                return JSONResponse({"detail": "unauthorized — run "
                                            "`qflow token` for the API token"}, 401)
            # keep ?token= through the redirect — login.html trades it
            return RedirectResponse(
                "/login" + (f"?{req.url.query}" if req.url.query else ""))
        return await call_next(req)

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True, "version": __version__}

    @app.post("/api/login")
    def login(body: LoginBody):
        if not hmac.compare_digest(body.token.strip(), current_token()):
            return JSONResponse({"ok": False}, 401)
        r = JSONResponse({"ok": True})
        r.set_cookie("qflow_token", current_token(), httponly=True, samesite="strict")
        return r

    @app.get("/login", include_in_schema=False)
    def login_page():
        return FileResponse(WEB / "login.html")

    @app.get("/api/me")
    def me() -> dict:
        return {"ok": True, "version": __version__}

    @app.on_event("startup")
    async def _start() -> None:
        bus.bind(asyncio.get_running_loop())
        swept = db.sweep_stale()
        if swept:
            bus.publish({"type": "warn", "node": "",
                         "msg": f"{swept} in-flight run(s) marked aborted — daemon restarted"})
        q.restore()
        engine.start()

    @app.on_event("shutdown")
    async def _stop() -> None:
        engine.stop()
        # reap in-flight runs — otherwise SIGTERM leaves executor threads
        # (and their bwrap/opencode children) as zombies burning GPU
        for handle in list(q.handles.values()):
            handle.request_stop()

    # ------------------------------------------------------------ flows

    def _read_order() -> list[str]:
        try:
            raw = json.loads((cfg.home / "flow-order.json").read_text())
            return [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []
        except Exception:
            return []

    def _all_flows() -> list[dict]:
        if not cfg.flows_dir.is_dir():
            return []
        # flows the user hasn't arranged keep "newest first" on top;
        # the saved arrangement follows
        saved = {fid: i for i, fid in enumerate(_read_order())}
        items = [(f.stat().st_mtime, _flow_summary(f))
                 for f in cfg.flows_dir.glob("*.y*ml")]
        items.sort(key=lambda it: (1, saved[it[1]["id"]], "")
                   if it[1].get("id") in saved else (0, -it[0], it[1]["file"]))
        return [s for _, s in items]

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

    # declared before /api/flows/{fid} so "order" isn't captured as a flow id
    @app.put("/api/flows/order")
    def flows_order(body: OrderBody):
        if len(body.order) > 1000 or not all(
                re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", x) for x in body.order):
            return JSONResponse({"error": "order must be a list of flow ids"}, 400)
        cfg.home.mkdir(parents=True, exist_ok=True)
        (cfg.home / "flow-order.json").write_text(json.dumps(body.order))
        return {"ok": True}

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
                "triggers": f.triggers, "notify": f.notify,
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
        res = q.enqueue(r.flow, {"kind": "manual"})
        if res.get("error"):
            return JSONResponse({"error": res["error"]}, 503)
        return {"ok": True, "run_id": res["run_id"], "position": res["position"]}

    # ------------------------------------------------------------ runs

    @app.get("/api/runs")
    def runs(limit: int = 50, before: str = "", sort: str = "created",
             dir: str = "desc") -> dict:
        limit = max(1, min(limit, 500))
        b = before.split("|", 1)
        cur = (b[0], b[1]) if len(b) == 2 and b[0] and b[1] else None
        rows = db.list_runs(limit + 1, cur, sort, dir)
        pos = {p["run_id"]: p["position"] for p in q.pending()}
        for r in rows:
            if r["id"] in pos:
                r["queue_pos"] = pos[r["id"]]
        return {"runs": rows[:limit], "has_more": len(rows) > limit,
                "active": q.active(), "queue": q.pending()}

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str):
        run = db.get_run(run_id)
        if not run:
            return JSONResponse({"error": "run not found"}, 404)
        out = {"run": run, "nodes": db.run_nodes(run_id),
               "active": run_id in q.handles,
               "queued": any(p["run_id"] == run_id for p in q.pending())}
        sj = cfg.runs_dir / run_id / "status.json"
        if sj.exists():
            out["status"] = json.loads(sj.read_text())
        return out

    @app.post("/api/runs/{run_id}/stop")
    def run_stop(run_id: str):
        return {"ok": q.stop(run_id)}

    @app.post("/api/runs/{run_id}/cancel")
    def run_cancel(run_id: str):
        if q.cancel(run_id):
            return {"ok": True}
        return JSONResponse({"error": "run is not pending"}, 409)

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
                    if ev is Bus.SHUTDOWN:
                        break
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

    # ------------------------------------------------------------ triggers

    @app.get("/api/triggers")
    def triggers_table() -> dict:
        return {"triggers": engine.table()}

    @app.post("/api/triggers/fire")
    def trigger_fire(body: FireBody):
        if not _http_flow_ok(body.flow):
            return JSONResponse({"error": "invalid flow id"}, 400)
        p = _find_flow(body.flow)
        r = spec.load(p) if p else None
        if not (r and r.flow):
            return JSONResponse({"error": "flow not found"}, 404)
        res = engine.fire_now(r.flow, body.idx)
        if res.get("error"):
            return JSONResponse(res, 404)
        return {"ok": True, **res}

    @app.post("/api/hooks/{fid}/{name}")
    async def hook(fid: str, name: str, request: Request):
        # auth: per-hook key in ?key= (hooks.json) — external systems can't
        # do Bearer headers; treat the URL itself as the credential.
        if not (_http_flow_ok(fid) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", name)):
            return JSONResponse({"error": "invalid hook"}, 400)
        raw = await request.body()
        if len(raw) > trigmod.MAX_HOOK_PAYLOAD:
            return JSONResponse({"error": "payload too large"}, 413)
        try:
            payload = json.loads(raw) if raw else {}
            if not isinstance(payload, dict):
                payload = {"data": payload}
        except json.JSONDecodeError:
            payload = {"raw": raw.decode(errors="replace")[:4096]}
        status, body = engine.webhook(fid, name,
                                      request.query_params.get("key", ""),
                                      payload)
        return JSONResponse(body, status)

    @app.get("/api/cron/preview")
    def cron_preview(expr: str = "", n: int = 3) -> dict:
        return {"next": trigmod.cron_preview(expr, max(1, min(n, 10)))}

    @app.get("/api/files/preview")
    def files_preview(glob: str = "") -> dict:
        """Expand a file-watch glob so the editor can show 'this will watch…'."""
        import glob as globmod
        raw = os.path.expandvars((glob or "").strip())
        if not raw:
            return {"count": 0, "matches": []}
        pat = Path(raw).expanduser()
        matches = globmod.glob(str(pat))
        matches.sort(key=lambda p: -(Path(p).stat().st_mtime
                                     if Path(p).exists() else 0))
        return {"count": len(matches), "matches": matches[:10]}

    @app.get("/api/schedules")  # back-compat: cron view over the trigger table
    def schedules() -> dict:
        rows = [t for t in engine.table() if t["kind"] == "cron"]
        return {"schedules": [{"flow": t["flow"], "name": t["name"],
                               "schedule": t["trigger"].get("expr", ""),
                               "next_fire": t.get("next_fire")} for t in rows]}

    # ------------------------------------------------------------ secrets
    # Names only, never values — write-once. Stored in
    # ~/.config/quantflow/secrets.toml (chmod 600), masked inside sandboxes.

    def _secrets_path() -> Path:
        return cfg.conf_dir / "secrets.toml"

    @app.get("/api/secrets")
    def secrets_list() -> dict:
        return {"secrets": sorted(notify.load_secrets(cfg.conf_dir))}

    @app.put("/api/secrets")
    def secrets_put(body: SecretBody):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", body.name):
            return JSONResponse({"error": "name must be [A-Za-z_][A-Za-z0-9_]*"}, 400)
        f = _secrets_path()
        existing = notify.load_secrets(cfg.conf_dir)
        existing[body.name] = body.value
        cfg.conf_dir.mkdir(parents=True, exist_ok=True)
        esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')
        f.write_text("".join(f'{k} = "{esc(v)}"\n'
                             for k, v in sorted(existing.items())))
        f.chmod(0o600)
        return {"ok": True, "name": body.name}

    # ------------------------------------------------------------ agent manifest

    @app.get("/api/agent")
    def agent_manifest() -> dict:
        return {
            "name": "QuantFlow", "version": __version__,
            "concept": "flows = UML activity diagrams in YAML; nodes = agent (opencode) | script | notify | fork | join; runs are queued (single lane), sandboxed, VRAM-checked; triggers launch runs, notify reports them",
            "auth": "all endpoints need Authorization: Bearer <token> — `qflow token` prints it (except /api/hooks which uses per-hook ?key=)",
            "endpoints": [
                "GET /api/flows · GET/PUT/DELETE /api/flows/<id> · POST /api/flows/validate {yaml}",
                "POST /api/flows/<id>/run — enqueues (pending → running); events stream on GET /api/events (SSE)",
                "GET /api/runs · GET /api/runs/<id> · POST /api/runs/<id>/stop · POST /api/runs/<id>/cancel (pending only)",
                "GET /api/runs/<id>/logs/<node>",
                "GET /api/triggers — every flow trigger + next/last fire · POST /api/triggers/fire {flow, idx}",
                "POST /api/hooks/<flow>/<name>?key=<hook_key> — webhook trigger entry point",
                "GET /api/cron/preview?expr=… — next fire times",
                "GET /api/models · POST /api/models/pull {name} · GET /api/vram",
                "GET /api/secrets — names only · PUT /api/secrets {name, value} — write-once",
                "GET /api/schedules — cron triggers + next_fire",
            ],
            "spec": "see flows/*.yaml — nodes: {id, kind: script|agent|notify|fork|join, run, workdir, agent, model, prompt, message, channel, url, produces, timeout_min, on_fail, sandbox{net,write,read,tools,env,show,open}}; fork needs branches:[[ids]…] or edges fanning out — parallel:true + declared branches: runs chains concurrently; edges: [[from,to]]; virtual: start, end",
            "triggers": "flow-level `triggers:` list — kinds: cron{expr}, file{globs,debounce_s}, flow{flow,status,pass_artifacts}, webhook{name}; common: enabled, cooldown_s; `schedule:` is a legacy alias for a cron trigger",
            "notify": "flow-level `notify: {on:[completed,failed,aborted], channels:[…]}` for run lifecycle; `kind: notify` node for mid-flow; channels: desktop|webhook{url}|smtp{to,host,port,user,password_secret}|command{run}",
            "conventions": [
                "workspace: $QFLOW_RUN_DIR, $QFLOW_ARTIFACTS, QFLOW_NODE_ID, QFLOW_TRIGGER_* env",
                "sandbox default: ro fs (workdir+run dir rw), net none (agents: full), clean env, credential hide-list masked",
                "sandbox.env resolves from secrets.toml ONLY — no daemon-env fallback",
                "VRAM: flow vram_gb vs nvidia-smi total; forks need Σbranch peaks <= budget",
                "on_fail: stop aborts run; continue absorbs; kill-switch POST /api/runs/<id>/stop",
                "runs are FIFO-queued — POST run returns immediately with position; cancel pending via /cancel",
            ],
            "cli_equivalents": "qflow validate/run/list/runs/cancel/triggers/schedules/serve/export/doctor/token",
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
    tok = ensure_token(cfg.conf_dir)
    print(f"QuantFlow → http://127.0.0.1:{cfg.port}")
    print(f"login → http://127.0.0.1:{cfg.port}/?token={tok}")
    # open SSE connections hold the shutdown otherwise → zombie daemon;
    # closing the bus lets their tasks end before the graceful timeout
    class _Server(uvicorn.Server):
        async def shutdown(self, sockets=None) -> None:
            app.state.bus.close()
            await super().shutdown(sockets)

    _Server(uvicorn.Config(app, host="127.0.0.1", port=cfg.port,
                           log_level="warning",
                           timeout_graceful_shutdown=3)).run()

# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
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
import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import (
    FileResponse, JSONResponse, RedirectResponse, StreamingResponse)
from pydantic import BaseModel

from .webui import WEB, Assets, page
from . import __version__, advice, edit, energy, spec
from .config import Config, ensure_token, write_private
from .db import DB
from .engine.executor import STARTED, RunHandle, run_flow, spec_snapshot
from .engine import inputs, notify, triggers as trigmod, vram
from . import sysmon
from .engine.sandbox import available as sandbox_available
from .servers import Registry, sweep


MAX_PENDING = 64  # queued-run backstop — a runaway trigger can't fill memory


class FlowBody(BaseModel):
    yaml: str | None = None
    flow: dict | None = None  # canvas posts the spec object; we serialize to YAML
    rev: str | None = None    # what it was based on; refused if the file moved on


def _rev(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class EditBody(BaseModel):
    flow: dict
    op: dict


class RunBody(BaseModel):
    step: str | None = None    # only this one


class PullBody(BaseModel):
    name: str


class OrderBody(BaseModel):
    order: list[str]


class LoginBody(BaseModel):
    token: str


class SecretBody(BaseModel):
    name: str
    value: str


class EnergyBody(BaseModel):
    price_kwh: float | None = None
    currency: str | None = None
    rest_w: float | None = None
    psu_pct: float | None = None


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
        if self._loop and self._subs:
            with contextlib.suppress(RuntimeError):   # loop closed mid-shutdown
                self._loop.call_soon_threadsafe(self._deliver, ev)

    def _deliver(self, ev: dict) -> None:
        for q in list(self._subs):
            if q.full():        # a stalled tab loses its oldest events, never
                q.get_nowait()  # memory and never the newest state
            q.put_nowait(ev)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self._subs.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        if q in self._subs:
            self._subs.remove(q)

    SHUTDOWN: dict = {"type": "__shutdown__"}

    def close(self) -> None:
        """Wake SSE subscribers so their request tasks end on shutdown."""
        for q in list(self._subs):
            if q.full():
                q.get_nowait()
            q.put_nowait(self.SHUTDOWN)


class RunQueue:
    """Single-lane FIFO run queue — the GPU is serial, so runs are serial.

    Every launch path (UI, API, cron, file-watch, flow-event, webhook) calls
    enqueue() and gets a run_id immediately; the row is created as `pending`
    and one dispatcher thread runs them one at a time. Non-manual triggers
    dedup: if the flow is already pending/running, the fire merges instead
    of stacking another run.
    """

    def __init__(self, cfg: Config, db: DB, bus: Bus, servers: Registry | None = None):
        self.cfg, self.db, self.bus, self.servers = cfg, db, bus, servers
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
        # trying a step doesn't count: the 07:00 run must not be merged into it
        return (flow_id in self._flow_of.values()
                or any(fl.id == flow_id and trig.get("kind") != "step"
                       for fl, trig, _ in self._pending.values()))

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
        step = (payload or {}).get("step") if kind == "step" else None
        with self._lock:
            if kind not in ("manual", "step") and self._busy(flow.id):
                return {"deduped": True}
            if len(self._pending) >= MAX_PENDING:
                return {"error": f"queue full ({MAX_PENDING} pending)"}
            run_id = secrets.token_hex(6)
            self.db.add_run(run_id, flow.id, flow.name,
                            spec_snapshot(flow.only(step) if step else flow),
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
            p = spec.find_flow(row["flow_id"], self.cfg.flows_dir, paths=False)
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
            step = payload.get("step") if trigger.get("kind") == "step" else None
            handle = RunHandle(run_id)
            with self._lock:
                self.handles[run_id] = handle
                if not step:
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
                               enqueued=True, step=step, servers=self.servers)
                if not step:
                    notify.run_done(flow, res, self.cfg.conf_dir, emit)
            except Exception as e:  # noqa: BLE001
                # this thread is the only lane — if it dies, every later run
                # queues forever. Fail the run, keep the lane.
                err = f"engine error: {type(e).__name__}: {e}"
                with contextlib.suppress(Exception):
                    self.db.finish_run(run_id, "failed", err)
                emit({"type": "run_done", "run_id": run_id, "flow": flow.id,
                      "status": "failed", "error": err, "step": step})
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


def _thumb(f: spec.Flow) -> dict[str, Any]:
    """Geometry for the card's mini-map: nodes + edges by index."""
    ids = list(f.nodes)
    pos = {nid: i for i, nid in enumerate(ids)}
    return {"nodes": [[f.nodes[i].kind, f.nodes[i].x, f.nodes[i].y] for i in ids],
            "edges": [[pos[a], pos[b]] for a, b in f.wires() if a in pos and b in pos]}


def _flow_summary(path: Path) -> dict[str, Any]:
    r = spec.load(path)
    if not r.flow:
        return {"id": path.stem, "name": path.stem, "file": path.name,
                "errors": r.errors}
    f = r.flow
    return {
        "id": f.id, "name": f.name, "file": path.name,
        "description": f.description, "thumb": _thumb(f),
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
    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        await _start()
        yield
        # off the loop: reaping waits on the children
        await asyncio.to_thread(_stop)

    app = FastAPI(title="QuantFlow", version=__version__, lifespan=lifespan)
    db = DB(cfg.db_path)
    bus = Bus()
    app.state.bus = bus
    registry = Registry(cfg.conf_dir / "config.toml", cfg.servers_from,
                        secrets=lambda: notify.load_secrets(cfg.conf_dir))
    q = RunQueue(cfg, db, bus, registry)
    engine = trigmod.TriggerEngine(cfg.flows_dir, q.enqueue, bus.publish,
                                   cfg.conf_dir, cfg.runs_dir)
    q.on_event = engine.on_event
    token_file = cfg.conf_dir / "token"
    _token_cache = {"val": ensure_token(cfg.conf_dir), "mtime": -1}

    def token_ok(tok: str) -> bool:
        # bytes: compare_digest raises on non-ASCII str
        return hmac.compare_digest(tok.encode(), current_token().encode())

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
        if not tok or not token_ok(tok):
            if path.startswith("/api/") or req.method != "GET":
                return JSONResponse({"detail": "unauthorized — run "
                                            "`qflow token` for the API token"}, 401)
            # keep ?token= through the redirect — login.html trades it
            return RedirectResponse(
                "/login" + (f"?{req.url.query}" if req.url.query else ""))
        return await call_next(req)

    @app.middleware("http")
    async def headers(req: Request, call_next):
        resp = await call_next(req)
        h = resp.headers
        h["X-Content-Type-Options"] = "nosniff"
        h["X-Frame-Options"] = "DENY"            # no clickjacking a ▶ run button
        h["Referrer-Policy"] = "no-referrer"     # ?token= must not travel
        # always revalidate (cheap 304s) — an upgraded daemon must never be
        # driven by last week's cached JS
        h.setdefault("Cache-Control", "no-cache")
        return resp

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True, "version": __version__}

    @app.post("/api/login")
    def login(body: LoginBody):
        if not token_ok(body.token.strip()):
            return JSONResponse({"ok": False}, 401)
        r = JSONResponse({"ok": True})
        r.set_cookie("qflow_token", current_token(), httponly=True,
                     samesite="strict", max_age=365 * 86400)
        return r

    @app.get("/login", include_in_schema=False)
    def login_page():
        return page("login.html")

    @app.get("/api/me")
    def me() -> dict:
        return {"ok": True, "version": __version__}

    async def _start() -> None:
        bus.bind(asyncio.get_running_loop())
        swept = db.sweep_stale()
        if swept:
            bus.publish({"type": "warn", "node": "",
                         "msg": f"{swept} in-flight run(s) marked aborted — daemon restarted"})
        # a model server left over from them would keep the GPUs for itself
        await asyncio.to_thread(sweep, cfg.runs_dir / STARTED)
        q.restore()
        engine.start()

    def _stop() -> None:
        engine.stop()
        # reap in-flight runs — otherwise SIGTERM leaves executor threads
        # (and their bwrap/opencode children) as zombies burning GPU
        for handle in list(q.handles.values()):
            handle.request_stop()
        # a run that started a model server stops it on its way out
        end = time.monotonic() + 80
        while q.handles and (cfg.runs_dir / STARTED).exists() and time.monotonic() < end:
            time.sleep(0.2)

    # ------------------------------------------------------------ flows

    def _read_order() -> list[str]:
        try:
            raw = json.loads((cfg.home / "flow-order.json").read_text())
            return [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []
        except Exception:
            return []

    def _all_flows() -> list[dict]:
        recent = db.recent_by_flow()
        # flows the user hasn't arranged keep "newest first" on top;
        # the saved arrangement follows
        saved = {fid: i for i, fid in enumerate(_read_order())}
        items = [(f.stat().st_mtime, s | {"recent": recent.get(s["id"], [])})
                 for f in spec.flow_files(cfg.flows_dir)
                 if (s := _flow_summary(f))]
        items.sort(key=lambda it: (1, saved[it[1]["id"]], "")
                   if it[1].get("id") in saved else (0, -it[0], it[1]["file"]))
        return [s for _, s in items]

    def _find_flow(fid: str) -> Path | None:
        return spec.find_flow(fid, cfg.flows_dir, paths=False)

    _MAX_SPEC = 512 * 1024  # flow specs are small; refuse blobs (memory bomb guard)

    def _http_flow_ok(fid: str) -> bool:
        # HTTP ids are pure slugs — find_flow also accepts fs paths (CLI use),
        # which must not be reachable through the API.
        return bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", fid))

    @app.get("/api/flows")
    def flows() -> dict:
        return {"flows": _all_flows()}

    @app.get("/api/templates")
    def templates() -> dict:
        """Starter flows — full specs, ready to PUT under a new id."""
        out = []
        for f in spec.flow_files(spec.TEMPLATES):
            s = _flow_summary(f)
            out.append({"id": s["id"], "name": s["name"], "thumb": s.get("thumb"),
                        "description": s.get("description", ""), "yaml": f.read_text()})
        return {"templates": out}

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
        text = p.read_text()
        out = {"file": p.name, "yaml": text, "rev": _rev(text),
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
            # a spec may leave start/end out; the canvas draws them wired
            out["flow"]["edges"] = edit.Doc(out["flow"]).edges
        return out

    @app.put("/api/flows/{fid}")
    def flow_save(fid: str, body: FlowBody):
        if not _http_flow_ok(fid):
            return JSONResponse({"error": "invalid flow id"}, 400)
        if body.flow is not None:
            text = edit.dumps(body.flow)
        elif body.yaml:
            text = body.yaml
        else:
            return JSONResponse({"error": "send {yaml} or {flow}"}, 400)
        if len(text) > _MAX_SPEC:
            return JSONResponse({"error": "spec too large"}, 413)
        r = spec.loads(text, f"{fid}.yaml")
        if not r.ok or not r.flow:
            return JSONResponse({"ok": False, "errors": r.errors,
                                 "warnings": r.warnings}, 422)
        # keep the file a flow already lives in (foo.yml, hand-named specs)
        target = _find_flow(r.flow.id)
        if target and r.flow.id != fid:
            return JSONResponse({"ok": False, "errors": [
                f"spec says id '{r.flow.id}', which is another existing flow"]}, 409)
        target = target or cfg.flows_dir / f"{r.flow.id}.yaml"
        if body.rev and target.is_file() and _rev(target.read_text()) != body.rev:
            return JSONResponse({"ok": False, "changed": True, "error":
                                 "the flow was changed somewhere else since it was opened"}, 409)
        cfg.flows_dir.mkdir(parents=True, exist_ok=True)
        kept = edit.write(target, text, keep=body.flow is not None)
        return {"ok": True, "flow": r.flow.id, "warnings": r.warnings,
                "rev": _rev(target.read_text()),
                "kept": str(kept) if kept else None}

    @app.delete("/api/flows/{fid}")
    def flow_delete(fid: str):
        if not _http_flow_ok(fid):
            return JSONResponse({"error": "invalid flow id"}, 400)
        p = _find_flow(fid)     # broken specs too — by file name
        if not p:
            return JSONResponse({"error": "flow not found"}, 404)
        p.unlink()
        return {"ok": True}

    @app.post("/api/flows/validate")
    def flow_validate(body: FlowBody):
        """`problems` = errors + warnings + advice, pinned to steps, with fixes."""
        text = edit.dumps(body.flow) if body.flow is not None else (body.yaml or "")
        if len(text) > _MAX_SPEC:
            return JSONResponse({"error": "spec too large"}, 413)
        r = spec.loads(text)
        return {"ok": r.ok, "errors": r.errors, "warnings": r.warnings,
                "problems": advice.check(text, set(notify.load_secrets(cfg.conf_dir)))}

    @app.post("/api/flows/edit")
    def flow_edit(body: EditBody):
        """One edit on a flow object → the new object. Stores nothing."""
        try:
            flow, focus = edit.apply(body.flow, body.op)
        except edit.EditError as e:
            return JSONResponse({"error": str(e)}, 422)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            return JSONResponse({"error": f"malformed edit: {e}"}, 400)
        return {"ok": True, "flow": flow, "focus": focus}

    @app.get("/api/steps")
    def steps() -> dict:
        """Ready-made steps for edits of the kind {op: add, step: <id>}."""
        return {"steps": [{k: s[k] for k in ("id", "name", "hint")}
                          | {"kind": s["node"]["kind"] if "node" in s else "fork"}
                          for s in edit.step_library()]}

    @app.get("/api/flows/{fid}/files")
    def flow_files(fid: str):
        """What each step left behind the last time it worked."""
        p = _find_flow(fid) if _http_flow_ok(fid) else None
        r = spec.load(p) if p else None
        return {"steps": inputs.last_files(r.flow, db, cfg.runs_dir) if r and r.flow else {}}

    @app.post("/api/flows/{fid}/run")
    def flow_run(fid: str, body: RunBody | None = None):
        if not _http_flow_ok(fid):
            return JSONResponse({"error": "invalid flow id"}, 400)
        p = _find_flow(fid)
        if not p:
            return JSONResponse({"error": "flow not found"}, 404)
        r = spec.load(p)
        if not r.ok or not r.flow:
            return JSONResponse({"ok": False, "errors": r.errors}, 422)
        step = body.step if body else None
        if step:
            if step not in r.flow.nodes or r.flow.nodes[step].kind in ("fork", "join"):
                return JSONResponse({"error": f"'{step}' is not a step of this flow"}, 404)
            res = q.enqueue(r.flow, {"kind": "step"}, {"step": step})
        else:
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
        conf = energy.settings(cfg.home)
        for r in rows:
            if r["id"] in pos:
                r["queue_pos"] = pos[r["id"]]
            r["energy"] = _bill(r, conf)
        return {"runs": rows[:limit], "has_more": len(rows) > limit,
                "active": q.active(), "queue": q.pending(), "energy": conf}

    def _bill(run: dict, conf: dict) -> dict | None:
        """What a run used so far, or in the end."""
        h = q.handles.get(run["id"])
        live = h.meter if h else None
        return energy.bill(live.used() if live else run,
                           _seconds(run["started_at"] or run["created_at"], run["finished_at"]), conf)

    # ------------------------------------------------------------ energy

    @app.get("/api/energy")
    def energy_totals(days: int = 30) -> dict:
        """Measured runs of the last `days`, added up; per flow, biggest first."""
        conf = energy.settings(cfg.home)
        since = (datetime.now(timezone.utc) - timedelta(days=max(1, min(days, 36500)))).isoformat()
        flows = [{"flow_id": r["flow_id"], "flow_name": r["flow_name"], "runs": r["runs"],
                  **energy.bill(r, r["seconds"], conf)} for r in db.energy_by_flow(since)]
        costs = [f["cost"] for f in flows if f["cost"] is not None]
        return {"days": days, "settings": conf, "flows": flows,
                "cpu": energy.CpuCounter().readable,
                "runs": sum(f["runs"] for f in flows), "wh": sum(f["wh"] for f in flows),
                "cost": sum(costs) if costs else None}

    @app.put("/api/energy")
    def energy_set(body: EnergyBody):
        conf, bad = energy.clean(body.model_dump(exclude_unset=True), energy.settings(cfg.home))
        if bad:
            return JSONResponse({"error": bad}, 422)
        energy.save(cfg.home, conf)
        return {"ok": True, "settings": conf}

    @app.get("/api/runs/{run_id}")
    def run_detail(run_id: str):
        run = db.get_run(run_id)
        if not run:
            return JSONResponse({"error": "run not found"}, 404)
        run["energy"] = _bill(run, energy.settings(cfg.home))
        out = {"run": run, "nodes": db.run_nodes(run_id),
               "active": run_id in q.handles,
               "queued": any(p["run_id"] == run_id for p in q.pending())}
        with contextlib.suppress(OSError, json.JSONDecodeError):
            out["status"] = json.loads(
                (cfg.runs_dir / run_id / "status.json").read_text())
        return out

    @app.get("/api/runs/{run_id}/artifacts")
    def run_artifacts(run_id: str):
        """What the run's nodes left behind — [{path, size}]."""
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", run_id):
            return JSONResponse({"error": "invalid run id"}, 400)
        root = cfg.runs_dir / run_id / "artifacts"
        files = sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink())
        return {"files": [{"path": str(p.relative_to(root)), "size": p.stat().st_size}
                          for p in files[:500]], "total": len(files)}

    @app.get("/api/runs/{run_id}/artifacts/{path:path}")
    def run_artifact(run_id: str, path: str):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", run_id):
            return JSONResponse({"error": "invalid run id"}, 400)
        root = (cfg.runs_dir / run_id / "artifacts").resolve()
        p = (root / path).resolve()     # follows links, then must still be inside
        if not p.is_relative_to(root) or not p.is_file():
            return JSONResponse({"error": "no such artifact"}, 404)
        # node output is untrusted: always text or a download, never a page
        # that could script against this origin
        text = p.stat().st_size <= 2 * 2**20 and b"\0" not in p.read_bytes()[:4096]
        return FileResponse(p, filename=p.name,
                            media_type="text/plain; charset=utf-8" if text
                            else "application/octet-stream",
                            content_disposition_type="inline" if text else "attachment")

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
        # split on \n only: splitlines() also breaks on \r and form feeds, so
        # progress bars would shift every later offset
        lines = p.read_text(errors="replace").split("\n")
        if lines and not lines[-1]:
            lines.pop()
        return {"lines": lines[offset:], "total": len(lines)}

    # ------------------------------------------------------------ SSE

    @app.get("/api/events")
    async def events(request: Request):
        q = bus.subscribe()

        async def gen():
            try:
                yield ": hi\n\n"          # headers out now — onopen fires
                while True:
                    try:
                        ev = await asyncio.wait_for(q.get(), 20)
                    except TimeoutError:
                        yield ": ping\n\n"   # finds dead peers, keeps proxies open
                        continue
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
        """What an agent can run on: ollama's models, then the model servers.
        `ref` is what goes into a step's `model`."""
        notes = []
        try:
            r = httpx.get(f"{cfg.ollama_url}/api/tags", timeout=10)
            r.raise_for_status()
            ms = r.json().get("models", [])
        except Exception as e:
            ms = []
            notes.append(f"ollama unreachable: {e}")
        served = registry.rows()
        return {"notes": notes + registry.problems, "models": [
            {"name": m["name"], "ref": f"ollama/{m['name']}", "runtime": "ollama",
             "state": "ready", "size_gb": round(m["size"] / 1024**3, 1),
             "footprint_gb": round(m["size"] / 1024**3 * cfg.vram_overhead, 1),
             "family": (m.get("details") or {}).get("family", ""),
             "parameter_size": (m.get("details") or {}).get("parameter_size", ""),
             "quant": (m.get("details") or {}).get("quantization_level", "")}
            for m in ms] + served}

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
        """Machine + models in memory; `runs`: what the running ones used so far."""
        conf = energy.settings(cfg.home)
        live = {}
        for rid, h in list(q.handles.items()):
            if h.meter and (run := db.get_run(rid)):
                live[rid] = {"watts": h.meter.watts, "energy": _bill(run, conf)}
        return sysmon.sample(cfg.ollama_url, registry) | {"runs": live, "energy": conf}

    @app.get("/api/vram")
    def vram_state() -> dict:
        total, used = vram.detect_gb() or (None, None)
        return {"total_gb": total, "used_real_gb": used,
                "free_gb": None if total is None else total - used,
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
        if f.exists() and not existing and f.read_text().strip():
            # unreadable TOML — rewriting it would wipe every other secret
            return JSONResponse({"error": "secrets.toml doesn't parse — fix it by "
                                          "hand first"}, 409)
        existing[body.name] = body.value
        # a JSON string is a valid TOML basic string (DEL aside)
        write_private(f, "".join(
            f"{k} = {json.dumps(v, ensure_ascii=False)}\n".replace("\x7f", "\\u007f")
            for k, v in sorted(existing.items())))
        return {"ok": True, "name": body.name}

    # ------------------------------------------------------------ agent manifest

    @app.get("/api/agent")
    def agent_manifest() -> dict:
        return {
            "name": "QuantFlow", "version": __version__,
            "concept": "flows = UML activity diagrams in YAML; nodes = agent (opencode) | script | notify | fork | join; runs are queued (single lane), sandboxed, VRAM-checked; triggers launch runs, notify reports them",
            "auth": "all endpoints need Authorization: Bearer <token> — `qflow token` prints it (except /api/hooks which uses per-hook ?key=)",
            "endpoints": [
                "GET /api/flows · GET/PUT/DELETE /api/flows/<id> · POST /api/flows/validate {yaml|flow} → {ok, errors, warnings, problems[{level, node, msg, fix}]}",
                "POST /api/flows/edit {flow, op} → {flow, focus} — pure, saves nothing; op: {op: add, step, name?, set?, at: {after|before|beside|from: id} | {between: [a, b]}} · remove · move · rename · connect · disconnect · duplicate · parallel · set",
                "GET /api/steps — ready-made steps for op=add · GET /api/flows/<id>/files — files each step left last time",
                "POST /api/flows/<id>/run {step?} — enqueues (pending → running); step = run only that one, on the files earlier steps left; events stream on GET /api/events (SSE)",
                "GET /api/runs · GET /api/runs/<id> · POST /api/runs/<id>/stop · POST /api/runs/<id>/cancel (pending only)",
                "GET /api/runs/<id>/logs/<node>?offset=N → {lines, total} · GET /api/runs/<id>/artifacts[/<path>]",
                "GET /api/triggers — every flow trigger + next/last fire · POST /api/triggers/fire {flow, idx}",
                "POST /api/hooks/<flow>/<name>?key=<hook_key> — webhook trigger entry point",
                "GET /api/cron/preview?expr=… — next fire times",
                "GET /api/models — ollama's and those of model servers (Basalt, llama.cpp, …); `ref` goes into a node's model · POST /api/models/pull {name} · GET /api/vram",
                "GET /api/sys — GPUs, CPU, `loaded` = models in memory with their live tok/s, `runs` = energy of running ones",
                "GET /api/energy?days=30 — Wh and cost per flow · PUT /api/energy {price_kwh, currency, rest_w, psu_pct}; every run carries `energy`",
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
                "agent model: ollama/<tag> | basalt/<name> | llama.cpp/<name> … — servers come from [[servers]] in config.toml, start when a step needs them and stop after",
                "VRAM: flow vram_gb vs nvidia-smi total; forks need Σbranch peaks <= budget",
                "on_fail: stop aborts run; continue absorbs; kill-switch POST /api/runs/<id>/stop",
                "runs are FIFO-queued — POST run returns immediately with position; cancel pending via /cancel",
            ],
            "cli_equivalents": "qflow validate/run/list/runs/cancel/triggers/schedules/serve/export/doctor/token",
        }

    # ------------------------------------------------------------ static UI

    @app.get("/")
    def index():
        return page("index.html")

    if WEB.is_dir():
        app.mount("/static", Assets(), name="static")

    return app


def _seconds(start: str, end: str | None) -> float:
    t1 = datetime.fromisoformat(end) if end else datetime.now(timezone.utc)
    return (t1 - datetime.fromisoformat(start)).total_seconds()


def claim(db_path: Path):
    """One daemon per database. A second one would take the first one's live
    runs for leftovers of a crash and mark them aborted. Returns the open lock
    (keep it; the kernel frees it when the process dies) or None if taken."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    f = open(db_path.with_suffix(".lock"), "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    f.seek(0)
    f.truncate()
    f.write(f"{os.getpid()}\n")
    f.flush()
    return f


def port_busy(port: int) -> bool:
    import socket
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def serve(cfg: Config, open_browser: bool = False) -> None:
    cfg.flows_dir.mkdir(parents=True, exist_ok=True)
    cfg.runs_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(cfg)
    login = f"http://127.0.0.1:{cfg.port}/?token={ensure_token(cfg.conf_dir)}"
    print(f"QuantFlow → http://127.0.0.1:{cfg.port}")
    print(f"login → {login}", flush=True)
    if open_browser:
        import webbrowser
        threading.Timer(0.8, webbrowser.open, (login,)).start()

    # open SSE connections hold the shutdown otherwise → zombie daemon;
    # closing the bus lets their tasks end before the graceful timeout
    class _Server(uvicorn.Server):
        async def shutdown(self, sockets=None) -> None:
            app.state.bus.close()
            await super().shutdown(sockets)

    _Server(uvicorn.Config(app, host="127.0.0.1", port=cfg.port,
                           log_level="warning",
                           timeout_graceful_shutdown=3)).run()

# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Trigger engine — event sources that launch runs, inside qflow serve.

Replaces the old cron-only Scheduler. One poll thread handles cron +
file-watch triggers; flow-event triggers are driven by run_done events
(via on_event, wired to the executor emit path); webhooks come in through
POST /api/hooks/<flow>/<name>?key=… (per-hook key in hooks.json).

Every trigger fires through the same `enqueue(flow, trigger, payload)`
callback — the run queue decides pending/dedup. Missed fires while the
daemon was down are just missed (cron: next_fire computes from now;
file: baseline arms on first sight).
"""
from __future__ import annotations

import glob as _glob
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from croniter import croniter

from ..config import write_private
from ..spec import find_flow, flow_files, load

Enqueue = Callable  # (flow, trigger, payload) -> dict
Emit = Callable[[dict], None]

MAX_HOOK_PAYLOAD = 64 * 1024


def local_now() -> datetime:
    """Naive local wall-clock time — the clock cron expressions are read in.

    "0 7 * * *" means seven in the morning where the machine lives, exactly
    like crontab. Naive on purpose: a fixed UTC offset would drift by an hour
    for every fire on the far side of a DST change.
    """
    return datetime.now()


def cron_preview(expr: str, n: int = 3) -> list[str]:
    """Next n fire times as ISO timestamps with the local UTC offset."""
    try:
        it = croniter(expr, local_now())
        return [it.get_next(datetime).astimezone().isoformat() for _ in range(n)]
    except Exception:
        return []


def next_fire(expr: str) -> str | None:
    return (cron_preview(expr, 1) or [None])[0]


def summarize(trig: dict) -> str:
    """One-line human description for tables/cards/chips."""
    k = trig.get("kind")
    if k == "cron":
        return f"cron {trig.get('expr', '')}"
    if k == "file":
        return "watch " + ", ".join(trig.get("globs") or [])
    if k == "flow":
        return f"on {trig.get('flow')} → {trig.get('status', 'completed')}"
    if k == "webhook":
        return f"hook {trig.get('name', '')}"
    return k or "?"


class TriggerEngine:
    def __init__(self, flows_dir: Path, enqueue: Enqueue, emit: Emit,
                 conf_dir: Path, runs_dir: Path, interval: float = 15.0):
        self.flows_dir = flows_dir
        self.conf_dir = conf_dir
        self.runs_dir = runs_dir
        self.enqueue = enqueue
        self.emit = emit
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        # keyed by (flow_id, trigger_index):
        self._cron_arm: dict[tuple, datetime] = {}
        self._file_sig: dict[tuple, tuple] = {}
        self._file_pending: dict[tuple, tuple] = {}  # (sig, first_seen_ts)
        self._cool_until: dict[tuple, float] = {}
        self._last_fired: dict[tuple, str] = {}
        self._hook_keys: dict[str, dict[str, str]] = self._load_hooks()

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self._tick()
            except Exception as e:
                self.emit({"type": "warn", "node": "", "msg": f"trigger tick: {e}"})

    # ------------------------------------------------------------ hook keys

    def _load_hooks(self) -> dict[str, dict[str, str]]:
        f = self.conf_dir / "hooks.json"
        try:
            raw = json.loads(f.read_text())
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def _save_hooks(self) -> None:
        write_private(self.conf_dir / "hooks.json",
                      json.dumps(self._hook_keys, indent=2))

    def hook_key(self, flow_id: str, name: str) -> str:
        """Stable per-(flow,hook) key — generated on demand, lives in hooks.json."""
        with self._lock:
            keys = self._hook_keys.setdefault(flow_id, {})
            if name not in keys:
                keys[name] = secrets.token_hex(16)
                self._save_hooks()
            return keys[name]

    # ------------------------------------------------------------ firing

    def _ready(self, key: tuple, trig: dict) -> bool:
        if not trig.get("enabled", True):
            return False
        return time.time() >= self._cool_until.get(key, 0.0)

    def _fire(self, flow, idx: int, trig: dict, payload: dict | None = None) -> dict:
        key = (flow.id, idx)
        res = self.enqueue(flow, trig, payload or {})
        now = time.time()
        if trig.get("cooldown_s"):
            self._cool_until[key] = now + float(trig["cooldown_s"])
        if res.get("run_id"):
            self._last_fired[key] = datetime.now(timezone.utc).isoformat()
            self.emit({"type": "trigger_fire", "flow": flow.id, "kind": trig["kind"],
                       "run_id": res["run_id"], "summary": summarize(trig)})
        elif res.get("deduped"):
            self.emit({"type": "trigger_merge", "flow": flow.id, "kind": trig["kind"],
                       "summary": summarize(trig)})
        return res

    def fire_now(self, flow, idx: int) -> dict:
        """Manual fire from UI/API — bypasses enabled + cooldown."""
        if not (0 <= idx < len(flow.triggers)):
            return {"error": "no such trigger"}
        trig = dict(flow.triggers[idx])
        return self._fire(flow, idx, trig, {"fired_by": "manual"})

    # ------------------------------------------------------------ poll loop

    def _tick(self) -> None:
        now = local_now()
        now_ts = time.time()
        for f in flow_files(self.flows_dir):
            r = load(f)
            if not r.flow or not r.flow.triggers:
                continue
            fl = r.flow
            for i, trig in enumerate(fl.triggers):
                key = (fl.id, i)
                if not self._ready(key, trig):
                    # keep the clock moving: a cron coming back from disabled
                    # or cooldown must not fire for what it slept through
                    self._cron_arm[key] = now
                    if not trig.get("enabled", True):
                        self._file_sig.pop(key, None)
                        self._file_pending.pop(key, None)
                    continue
                if trig["kind"] == "cron":
                    self._tick_cron(fl, i, trig, now)
                elif trig["kind"] == "file":
                    self._tick_file(fl, i, trig, now_ts)

    def _tick_cron(self, fl, idx: int, trig: dict, now: datetime) -> None:
        key = (fl.id, idx)
        expr = trig.get("expr", "")
        last = self._cron_arm.get(key)
        if last is None:
            self._cron_arm[key] = now  # arm baseline; fire next boundary
            return
        try:
            due = croniter(expr, last).get_next(datetime)
        except Exception:
            return
        if due <= now:
            self._fire(fl, idx, trig, {"expr": expr})
        # advance baseline every tick — a skipped/merged fire is skipped, not
        # queued. Never backwards: the repeated hour in autumn fires once.
        self._cron_arm[key] = max(last, now)

    def _tick_file(self, fl, idx: int, trig: dict, now_ts: float) -> None:
        key = (fl.id, idx)
        matched: list[tuple[str, float]] = []
        for pat in trig.get("globs") or []:
            for p in _glob.glob(str(Path(pat).expanduser())):
                try:
                    matched.append((p, Path(p).stat().st_mtime))
                except OSError:
                    continue
        sig = tuple(sorted(matched))
        if key not in self._file_sig:
            self._file_sig[key] = sig   # arm baseline — no fire on first sight
            return
        if sig == self._file_sig[key]:
            self._file_pending.pop(key, None)
            return
        if sig == self._file_pending.get(key, (None,))[0]:
            # signature stable — fire once it's been quiet for debounce_s
            if now_ts - self._file_pending[key][1] >= float(trig.get("debounce_s", 5)):
                before = set(self._file_sig[key])
                self._file_sig[key] = sig
                self._file_pending.pop(key, None)
                # what is new or touched, newest first — not every match
                changed = [p for p, _ in sorted(set(sig) - before,
                                                key=lambda m: -m[1])][:20]
                self._fire(fl, idx, trig, {"files": changed})
        else:
            self._file_pending[key] = (sig, now_ts)

    # ------------------------------------------------------------ events

    def on_event(self, ev: dict) -> None:
        """Feed daemon events in — flow-event triggers react to run_done."""
        if ev.get("type") != "run_done" or ev.get("step"):   # trying a step isn't a run
            return
        src_flow, status = ev.get("flow"), ev.get("status")
        for f in flow_files(self.flows_dir):
            r = load(f)
            if not r.flow or not r.flow.triggers:
                continue
            fl = r.flow
            if fl.id == src_flow:
                continue  # a flow may not trigger itself (loop guard)
            for i, trig in enumerate(fl.triggers):
                if trig["kind"] != "flow" or not self._ready((fl.id, i), trig):
                    continue
                if trig.get("flow") != src_flow:
                    continue
                want = trig.get("status", "completed")
                if want != "*" and want != status:
                    continue
                payload = {"upstream_run": ev.get("run_id"),
                           "upstream_flow": src_flow,
                           "upstream_status": status}
                if trig.get("pass_artifacts", True) and ev.get("run_id"):
                    payload["run_dir"] = str(self.runs_dir / ev["run_id"])
                self._fire(fl, i, trig, payload)

    def webhook(self, flow_id: str, name: str, key: str,
                payload: dict) -> tuple[int, dict]:
        """POST /api/hooks/<flow>/<name>?key=… → (http_status, body)."""
        p = find_flow(flow_id, self.flows_dir, paths=False)
        if not p:
            return 404, {"error": "flow not found"}
        r = load(p)
        if not r.flow:
            return 422, {"error": "flow invalid", "errors": r.errors}
        fl = r.flow
        for i, trig in enumerate(fl.triggers):
            if trig["kind"] == "webhook" and trig.get("name") == name:
                if not secrets.compare_digest((key or "").encode(),
                                              self.hook_key(flow_id, name).encode()):
                    return 403, {"error": "bad hook key"}
                if not trig.get("enabled", True):
                    return 409, {"error": "trigger disabled"}
                res = self._fire(fl, i, trig,
                                 {"hook": name, "body": payload})
                if res.get("run_id"):
                    return 202, {"ok": True, "run_id": res["run_id"]}
                if res.get("deduped"):
                    return 200, {"ok": True, "deduped": True}
                return 503, res
        return 404, {"error": "no such webhook trigger"}

    # ------------------------------------------------------------ UI table

    def table(self) -> list[dict]:
        """[{flow, idx, kind, summary, enabled, next/last fire, hook_url…}]."""
        out = []
        for f in flow_files(self.flows_dir):
            r = load(f)
            if not r.flow:
                continue
            fl = r.flow
            for i, trig in enumerate(fl.triggers):
                row = {"flow": fl.id, "name": fl.name, "idx": i,
                       "kind": trig["kind"], "summary": summarize(trig),
                       "enabled": trig.get("enabled", True),
                       "cooldown_s": trig.get("cooldown_s", 0),
                       "last_fired": self._last_fired.get((fl.id, i)),
                       "trigger": trig}
                if trig["kind"] == "cron":
                    row["next_fire"] = next_fire(trig.get("expr", ""))
                if trig["kind"] == "webhook":
                    row["hook_url"] = (f"/api/hooks/{fl.id}/{trig['name']}"
                                       f"?key={self.hook_key(fl.id, trig['name'])}")
                out.append(row)
        return out

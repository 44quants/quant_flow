"""Scheduler — cron firing inside the qflow serve daemon.

One thread; every 30s checks each stored flow's schedule. Overlap policy
per flow is `skip` by default (a still-running flow is not re-fired).
Missed fires while the daemon was down are just missed — next_fire is
always computed from now.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from typing import Callable

from ..spec import load


def next_fire(schedule: str) -> str | None:
    try:
        from croniter import croniter
        return croniter(schedule, datetime.now(timezone.utc)).get_next(datetime).isoformat()
    except Exception:
        return None


class Scheduler:
    def __init__(self, flows_dir, launch: Callable[[object], None],
                 emit: Callable[[dict], None], interval: float = 30.0):
        self.flows_dir = flows_dir
        self.launch = launch
        self.emit = emit
        self.interval = interval
        self._stop = threading.Event()
        self._last_fire: dict[str, datetime] = {}
        self._thread: threading.Thread | None = None
        self.running_flows: set[str] = set()  # overlap=skip bookkeeping

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self._tick()

    def _tick(self) -> None:
        try:
            from croniter import croniter
        except ImportError:
            return
        if not self.flows_dir.is_dir():
            return
        now = datetime.now(timezone.utc)
        for f in sorted(self.flows_dir.glob("*.y*ml")):
            r = load(f)
            if not r.flow or not r.flow.schedule:
                continue
            fl = r.flow
            if fl.id in self.running_flows:
                continue
            last = self._last_fire.get(fl.id) or now
            try:
                due = croniter(fl.schedule, last).get_next(datetime)
            except Exception:
                continue
            if due <= now:
                self._last_fire[fl.id] = now
                self.running_flows.add(fl.id)
                self.emit({"type": "schedule_fire", "flow": fl.id, "at": now.isoformat()})
                try:
                    self.launch(fl)
                finally:
                    self.running_flows.discard(fl.id)

    def table(self) -> list[dict]:
        """[{flow, schedule, next_fire}] for the UI."""
        out = []
        if not self.flows_dir.is_dir():
            return out
        for f in sorted(self.flows_dir.glob("*.y*ml")):
            r = load(f)
            if r.flow and r.flow.schedule:
                out.append({"flow": r.flow.id, "name": r.flow.name,
                            "schedule": r.flow.schedule,
                            "next_fire": next_fire(r.flow.schedule)})
        return out

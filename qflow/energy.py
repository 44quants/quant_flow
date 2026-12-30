# Copyright (C) 2026 Krzysztof Suchcicki
# SPDX-License-Identifier: AGPL-3.0-or-later
"""What a run cost: watt-hours of the graphics cards and the processor, and money.

nvidia-smi says what the cards draw; sampled while a run goes on, that adds up
to energy. The processor counts its own (RAPL); the kernel shows that to root
only, until deploy/60-cpu-power.rules opens it to `wheel`. Both are all they
used in that time, the desktop's share included.

Nothing in a PC measures the rest, so those are numbers the user can give:
`rest_w`, the watts of board, memory, drives and fans, and `psu_pct`, how much
of what the power supply takes from the socket comes out of it.
"""
from __future__ import annotations

import contextlib
import json
import math
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

DEFAULTS: dict[str, Any] = {"price_kwh": 0.0, "currency": "", "rest_w": 0.0, "psu_pct": 0.0}
RAPL = Path("/sys/class/powercap")


def gpu_watts() -> float | None:
    """What all cards draw right now; None when nothing can tell."""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=power.draw",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    got = []
    for line in out.stdout.splitlines() if out.returncode == 0 else []:
        with contextlib.suppress(ValueError):       # "[N/A]" on some cards
            got.append(float(line))
    return sum(got) if got else None


class CpuCounter:
    """Joules the processor used since the last look; None if we may not know."""

    def __init__(self, root: Path = RAPL):
        # one zone per socket; its parts and the same counter seen over mmio stay out
        self._zones = [(z / "energy_uj", int((z / "max_energy_range_uj").read_text()))
                       for z in sorted(root.glob("intel-rapl:*"))
                       if z.name.count(":") == 1 and (z / "name").read_text().startswith("package")] \
            if root.is_dir() else []
        self._was = self._look()

    def _look(self) -> list[int] | None:
        try:
            return [int(f.read_text()) for f, _ in self._zones] or None
        except (OSError, ValueError):
            return None

    @property
    def readable(self) -> bool:
        return self._was is not None

    def __call__(self) -> float | None:
        was, now = self._was, self._look()
        self._was = now
        if was is None or now is None:
            return None
        # the counter starts over every half an hour or so at full load
        return sum(b - a if b >= a else b - a + top
                   for a, b, (_, top) in zip(was, now, self._zones)) / 1e6


class Meter:
    """Adds up what cards and processor use during one run, in total and per step."""

    def __init__(self, read: Callable[[], float | None] | None = None, every_s: float = 2.0,
                 clock: Callable[[], float] = time.monotonic,
                 cpu: Callable[[], float | None] | None = None):
        self._read, self._every, self._clock = read or gpu_watts, every_s, clock
        self._cpu = cpu or CpuCounter()
        self._lock = threading.Lock()
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None
        self._last: tuple[float, float] | None = None       # (when, watts)
        self._joule = [0.0, 0.0]                            # cards, processor
        self._steps: dict[str, list[float]] = {}
        self._cpu_seen = False
        self._cpu_w = 0.0
        self._cpu_since = (self._clock(), 0.0)              # (when, joules then)
        self._now: dict[str, bool] = {}                     # running step → is it an agent
        self.peak_w = 0.0

    def start(self) -> "Meter":
        self._thread = threading.Thread(target=self._loop, daemon=True, name="energy")
        self._thread.start()
        return self

    def _loop(self) -> None:
        # a missed reading is bridged; no reading ever means there is no meter
        while (self.sample() or self._last) and not self._halt.wait(self._every):
            pass

    def sample(self) -> bool:
        w = self._read()
        with self._lock:
            if w is not None:
                self._advance(w)
                self.peak_w = max(self.peak_w, w)
        return w is not None

    def _advance(self, watts: float | None = None) -> None:
        """Book the time since the last look; without a new reading at the old power."""
        now, cpu = self._clock(), self._cpu()
        if self._last:
            then, was = self._last
            # side by side, the agents use the cards and scripts mostly don't
            agents = [s for s, agent in self._now.items() if agent]
            self._book(0, (now - then) * (was if watts is None else (was + watts) / 2),
                       agents or list(self._now))
            if cpu is not None:
                self._cpu_seen = True
                self._book(1, cpu, list(self._now))
                t0, j0 = self._cpu_since
                if now - t0 >= 1:
                    self._cpu_w = (self._joule[1] - j0) / (now - t0)
                    self._cpu_since = (now, self._joule[1])
        elif watts is None:
            return
        self._last = (now, self._last[1] if watts is None else watts)

    def _book(self, what: int, joule: float, who: list[str]) -> None:
        self._joule[what] += joule
        for s in who:
            self._steps.setdefault(s, [0.0, 0.0])[what] += joule / len(who)

    @contextlib.contextmanager
    def step(self, name: str, agent: bool = False) -> Iterator[None]:
        with self._lock:
            self._advance()
            self._now[name] = agent
        try:
            yield
        finally:
            with self._lock:
                self._advance()
                self._now.pop(name, None)

    def stop(self) -> None:
        if self._thread and not self._halt.is_set():
            self._halt.set()
            self._thread.join(6)
            if self._last:
                self.sample()

    def used(self, step: str = "") -> dict[str, float]:
        """{gpu_wh, cpu_wh} up to this moment, of the run or one step. Without
        what can't be measured, so empty while nothing was."""
        with self._lock:
            if not self._last:
                return {}
            if not self._halt.is_set():
                self._advance()
            gpu, cpu = self._steps.get(step, (0.0, 0.0)) if step else self._joule
            return {"gpu_wh": round(gpu / 3600, 4)} | (
                {"cpu_wh": round(cpu / 3600, 4)} if self._cpu_seen else {})

    @property
    def watts(self) -> float | None:
        return self._last[1] + self._cpu_w if self._last else None


# ---------------------------------------------------------------- money

def settings(home: Path) -> dict[str, Any]:
    try:
        raw = json.loads((home / "energy.json").read_text())
    except (OSError, ValueError):
        raw = {}
    return clean(raw if isinstance(raw, dict) else {})[0]


def clean(raw: dict, base: dict | None = None) -> tuple[dict[str, Any], str]:
    """(settings, complaint) from user input on top of `base`."""
    out, bad = dict(base or DEFAULTS), ""
    for k, low, top in (("price_kwh", 0, 1e6), ("rest_w", 0, 1e5), ("psu_pct", 50, 100)):
        if k in raw:
            try:
                v = float(raw[k] or 0)
            except (TypeError, ValueError):
                v = -1.0
            if math.isfinite(v) and (v == 0 or low <= v <= top):
                out[k] = v
            else:
                bad = f"{k} must be a number, " + (f"{low} to {top}, or 0" if low else "0 or more")
    if "currency" in raw:
        out["currency"] = str(raw["currency"] or "").strip()[:8]
    return out, bad


def save(home: Path, conf: dict[str, Any]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    tmp = home / "energy.json.tmp"
    tmp.write_text(json.dumps(conf, ensure_ascii=False))
    tmp.replace(home / "energy.json")


def bill(used: dict[str, Any], seconds: float, conf: dict[str, Any]) -> dict[str, float | None] | None:
    """What was measured (a run's row or Meter.used()), what the settings add to
    it, and the cost of both: {wh, gpu_wh, cpu_wh, rest_wh, loss_wh, cost}.
    None if never measured; cpu_wh None if only the cards were."""
    gpu, cpu = used.get("gpu_wh"), used.get("cpu_wh")
    if gpu is None:
        return None
    rest = conf["rest_w"] * max(0.0, seconds) / 3600
    inside = gpu + (cpu or 0.0) + rest
    wh = inside / (conf["psu_pct"] / 100) if conf["psu_pct"] else inside
    return {"wh": wh, "gpu_wh": gpu, "cpu_wh": cpu, "rest_wh": rest, "loss_wh": wh - inside,
            "cost": wh / 1000 * conf["price_kwh"] if conf["price_kwh"] else None}


def counted(conf: dict[str, Any], cpu: bool) -> str:
    """In words, what the numbers contain."""
    return " + ".join(filter(None, (
        "graphics cards", "processor" if cpu else "",
        f"{conf['rest_w']:g} W for the rest of the PC" if conf["rest_w"] else "",
        f"power supply losses at {conf['psu_pct']:g} %" if conf["psu_pct"] else "")))


def fmt_wh(wh: float) -> str:
    return (f"{wh / 1000:.2f} kWh" if wh >= 1000 else f"{wh:.0f} Wh" if wh >= 10
            else f"{wh:.1f} Wh" if wh >= 0.1 else "<0.1 Wh")


def fmt_cost(cost: float | None, conf: dict[str, Any]) -> str:
    if cost is None:
        return ""
    return f"{'<0.01' if 0 < cost < 0.01 else f'{cost:.2f}'} {conf['currency']}".strip()

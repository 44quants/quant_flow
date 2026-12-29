"""What a run cost: watt-hours of the graphics cards, and money.

nvidia-smi says what the cards draw; sampled while a run goes on, that adds up
to energy. It is all they drew in that time, the desktop's share included. The
rest of the machine has no meter a normal user may read (the CPU's is for root
only), so it is a number the user can give: `rest_w`.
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

DEFAULTS: dict[str, Any] = {"price_kwh": 0.0, "currency": "", "rest_w": 0.0}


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


class Meter:
    """Adds up the cards' power during one run, in total and per step."""

    def __init__(self, read: Callable[[], float | None] | None = None, every_s: float = 2.0,
                 clock: Callable[[], float] = time.monotonic):
        self._read, self._every, self._clock = read or gpu_watts, every_s, clock
        self._lock = threading.Lock()
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None
        self._last: tuple[float, float] | None = None       # (when, watts)
        self._joule = 0.0
        self._steps: dict[str, float] = {}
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
        now = self._clock()
        if self._last:
            then, was = self._last
            j = (now - then) * (was if watts is None else (was + watts) / 2)
            self._joule += j
            # side by side, the agents use the cards and scripts mostly don't
            who = [s for s, agent in self._now.items() if agent] or list(self._now)
            for s in who:
                self._steps[s] = self._steps.get(s, 0.0) + j / len(who)
        elif watts is None:
            return
        self._last = (now, self._last[1] if watts is None else watts)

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

    @property
    def wh(self) -> float | None:
        """Up to this moment; None while nothing was measured."""
        with self._lock:
            if not self._last:
                return None
            if not self._halt.is_set():
                self._advance()
            return self._joule / 3600

    @property
    def watts(self) -> float | None:
        return self._last[1] if self._last else None

    def step_wh(self, name: str) -> float | None:
        with self._lock:
            return self._steps.get(name, 0.0) / 3600 if self._last else None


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
    for k, top in (("price_kwh", 1e6), ("rest_w", 1e5)):
        if k in raw:
            try:
                v = float(raw[k] or 0)
            except (TypeError, ValueError):
                v = -1.0
            if math.isfinite(v) and 0 <= v <= top:
                out[k] = v
            else:
                bad = f"{k} must be a number, 0 or more"
    if "currency" in raw:
        out["currency"] = str(raw["currency"] or "").strip()[:8]
    return out, bad


def save(home: Path, conf: dict[str, Any]) -> None:
    home.mkdir(parents=True, exist_ok=True)
    tmp = home / "energy.json.tmp"
    tmp.write_text(json.dumps(conf, ensure_ascii=False))
    tmp.replace(home / "energy.json")


def bill(gpu_wh: float | None, seconds: float, conf: dict[str, Any]) -> dict[str, float | None] | None:
    """{wh, gpu_wh, rest_wh, cost} at today's price; None if never measured."""
    if gpu_wh is None:
        return None
    rest = conf["rest_w"] * max(0.0, seconds) / 3600
    return {"wh": gpu_wh + rest, "gpu_wh": gpu_wh, "rest_wh": rest,
            "cost": (gpu_wh + rest) / 1000 * conf["price_kwh"] if conf["price_kwh"] else None}


def fmt_wh(wh: float) -> str:
    return (f"{wh / 1000:.2f} kWh" if wh >= 1000 else f"{wh:.0f} Wh" if wh >= 10
            else f"{wh:.1f} Wh" if wh >= 0.1 else "<0.1 Wh")


def fmt_cost(cost: float | None, conf: dict[str, Any]) -> str:
    if cost is None:
        return ""
    return f"{'<0.01' if 0 < cost < 0.01 else f'{cost:.2f}'} {conf['currency']}".strip()
